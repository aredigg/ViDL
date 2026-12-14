# pyright: standard
import io
import os
import subprocess
from threading import Event, Thread
from typing import Any, cast
from unittest import mock

from mutagen.mp4 import MP4, MP4Cover
from yt_dlp import YoutubeDL
from yt_dlp.networking.exceptions import TransportError

from tests.helpers import IsolatedTestCase, wait_until
from tests.test_metadata import (
    FFMPEG,
    RecordingLogger,
    needs_ffmpeg,
    tags_of,
    tiny_mp4,
    youtube_dl,
)
from vidl.cover import (
    COVER_FIELD,
    COVERS,
    JPEG,
    PNG,
    ChannelCoverPP,
    CoverCache,
    CoverError,
    image_format,
    to_png,
)
from vidl.hook import Hook
from vidl.metadata import new_file_channel_cover_pp

URL = "https://yt3.googleusercontent.com/ytc/avatar=s0"
OTHER_URL = "https://yt3.googleusercontent.com/ytc/other=s0"
JPEG_DATA = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 32
PNG_DATA = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def reset() -> TransportError:
    """What yt-dlp's urlopen raises for a connection reset."""
    return TransportError(cause=ConnectionResetError(54, "Connection reset by peer"))


class Fetcher:
    """Answers in turn: bytes are returned, exceptions raised, the last stays."""

    def __init__(self, *answers: bytes | BaseException) -> None:
        self.answers = list(answers)
        self.urls: list[str] = []

    def __call__(self, url: str) -> bytes:
        self.urls.append(url)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer


class TestImageFormat(IsolatedTestCase):
    def test_jpeg_and_png(self):
        self.assertEqual(image_format(JPEG_DATA), JPEG)
        self.assertEqual(image_format(PNG_DATA), PNG)
        self.assertEqual(JPEG, MP4Cover.FORMAT_JPEG)
        self.assertEqual(PNG, MP4Cover.FORMAT_PNG)

    def test_others(self):
        for data in (b"", b"RIFF\x00\x00\x00\x00WEBPVP8 ", b"<html>", b"\xff\xd8"):
            with self.subTest(data=data):
                self.assertIsNone(image_format(data))

    @needs_ffmpeg
    def test_another_format_becomes_png(self):
        # BMP, as this ffmpeg may have no WebP encoder; any decodable image works
        directory = self.temp_dir()
        other = os.path.join(directory, "a.bmp")
        _ = subprocess.run(
            [cast(str, FFMPEG), "-v", "error", "-f", "lavfi", "-i"]
            + ["color=red:size=16x16", "-frames:v", "1", other],
            check=True,
            capture_output=True,
        )
        with open(other, "rb") as f:
            data = f.read()
        self.assertIsNone(image_format(data))
        self.assertEqual(image_format(to_png(data, cast(str, FFMPEG))), PNG)

    def test_no_image_cannot_be_converted(self):
        with self.assertRaises(CoverError):
            _ = to_png(b"<html>not an image</html>", FFMPEG or "ffmpeg")
        with self.assertRaises(CoverError):
            _ = to_png(JPEG_DATA, "/no/such/ffmpeg")


class TestCoverCache(IsolatedTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.pauses: list[float] = []
        self.cache = CoverCache(pause=self.pauses.append)

    def test_downloaded_once_per_url(self):
        fetch = Fetcher(JPEG_DATA)
        first = self.cache.get(URL, fetch)
        second = self.cache.get(URL, fetch)
        self.assertEqual(fetch.urls, [URL])
        self.assertIs(first, second)
        self.assertEqual(bytes(first), JPEG_DATA)
        self.assertEqual(first.imageformat, JPEG)
        _ = self.cache.get(OTHER_URL, Fetcher(PNG_DATA))
        self.assertEqual(len(self.cache), 2)
        self.assertEqual(self.pauses, [])

    def test_a_failed_download_is_retried_with_growing_pauses(self):
        fetch = Fetcher(reset(), reset(), JPEG_DATA)
        reports: list[str] = []
        cover = self.cache.get(URL, fetch, report=reports.append)
        self.assertEqual(bytes(cover), JPEG_DATA)
        self.assertEqual(fetch.urls, [URL] * 3)
        self.assertEqual(self.pauses, list(CoverCache.PAUSES[:2]))
        self.assertEqual(len(reports), 2)
        self.assertIn("Connection reset by peer", reports[0])
        self.assertIn("2/6", reports[0])

    def test_the_pauses_grow(self):
        pauses = list(CoverCache.PAUSES)
        self.assertEqual(pauses, sorted(pauses))
        self.assertGreaterEqual(len(pauses), 3)

    def test_every_attempt_failing_raises_and_is_not_kept(self):
        fetch = Fetcher(reset())
        with self.assertRaises(CoverError) as caught:
            _ = self.cache.get(URL, fetch)
        attempts = len(CoverCache.PAUSES) + 1
        self.assertEqual(len(fetch.urls), attempts)
        self.assertIn(f"{attempts} attempts", str(caught.exception))
        self.assertEqual(len(self.cache), 0)
        # The next video tries again
        cover = self.cache.get(URL, Fetcher(JPEG_DATA))
        self.assertEqual(bytes(cover), JPEG_DATA)

    def test_an_empty_answer_is_retried(self):
        fetch = Fetcher(b"", JPEG_DATA)
        _ = self.cache.get(URL, fetch)
        self.assertEqual(len(fetch.urls), 2)

    def test_another_format_is_converted(self):
        converted: list[bytes] = []

        def convert(data: bytes) -> bytes:
            converted.append(data)
            return PNG_DATA

        cover = self.cache.get(URL, Fetcher(b"RIFF....WEBP"), convert)
        self.assertEqual(converted, [b"RIFF....WEBP"])
        self.assertEqual(bytes(cover), PNG_DATA)
        self.assertEqual(cover.imageformat, PNG)

    def test_no_image_is_an_error_without_retries(self):
        def convert(_data: bytes) -> bytes:
            raise CoverError("not an image")

        fetch = Fetcher(b"<html>")
        with self.assertRaises(CoverError):
            _ = self.cache.get(URL, fetch, convert)
        self.assertEqual(len(fetch.urls), 1)

    def test_the_oldest_are_dropped(self):
        for n in range(CoverCache.MAX_ENTRIES + 5):
            _ = self.cache.get(f"{URL}{n}", Fetcher(JPEG_DATA))
        self.assertEqual(len(self.cache), CoverCache.MAX_ENTRIES)
        fetch = Fetcher(JPEG_DATA)
        _ = self.cache.get(f"{URL}0", fetch)  # dropped, downloaded again
        _ = self.cache.get(f"{URL}{CoverCache.MAX_ENTRIES + 4}", fetch)  # kept
        self.assertEqual(fetch.urls, [f"{URL}0"])

    def test_slots_wanting_the_same_cover_download_it_once(self):
        started = Event()
        release = Event()
        urls: list[str] = []

        def slow(url: str) -> bytes:
            urls.append(url)
            started.set()
            _ = release.wait(5)
            return JPEG_DATA

        results: list[MP4Cover] = []
        threads = [
            Thread(target=lambda: results.append(self.cache.get(URL, slow)))
            for _ in range(3)
        ]
        for thread in threads:
            thread.start()
        self.assertTrue(started.wait(5))
        release.set()
        for thread in threads:
            thread.join(5)
        self.assertEqual(urls, [URL])
        self.assertEqual(len(results), 3)
        self.assertTrue(all(r is results[0] for r in results))

    def test_other_covers_are_not_held_up(self):
        release = Event()

        def slow(_url: str) -> bytes:
            _ = release.wait(5)
            return JPEG_DATA

        thread = Thread(target=lambda: self.cache.get(URL, slow))
        thread.start()
        try:
            cover = self.cache.get(OTHER_URL, Fetcher(PNG_DATA))
            self.assertEqual(bytes(cover), PNG_DATA)
        finally:
            release.set()
            thread.join(5)
        self.assertTrue(wait_until(lambda: len(self.cache) == 2))


@needs_ffmpeg
class TestChannelCoverPP(IsolatedTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.folder = self.temp_dir()
        self.logger = RecordingLogger()
        self.pauses: list[float] = []
        self.cache = CoverCache(pause=self.pauses.append)
        self.asked: list[str] = []
        self.answers: list[bytes | BaseException] = [JPEG_DATA]

    def downloader(self) -> YoutubeDL:
        ydl = youtube_dl({"quiet": True, "logger": self.logger})
        self.addCleanup(ydl.close)
        return ydl

    def urlopen(self, _ydl: YoutubeDL, request: Any) -> io.BytesIO:
        url = request if isinstance(request, str) else request.url
        self.asked.append(url)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return io.BytesIO(answer)

    def run_pp(self, info: dict[str, Any], new: bool = False) -> dict[str, Any]:
        ydl = self.downloader()
        if new:
            pp = new_file_channel_cover_pp(ydl)
            # The shared cache, emptied for the test
            COVERS.clear()
            self.addCleanup(COVERS.clear)
        else:
            pp = ChannelCoverPP(ydl, cache=self.cache)
        with mock.patch.object(
            YoutubeDL, "urlopen", lambda ydl, request: self.urlopen(ydl, request)
        ):
            files, result = cast(Any, pp).run(info)
        self.assertEqual(files, [])
        return result

    def video(self, name: str = "abc.mp4") -> str:
        return tiny_mp4(os.path.join(self.folder, name))

    def test_the_cover_is_written(self):
        path = self.video()
        _ = self.run_pp({"filepath": path, COVER_FIELD: URL})
        (cover,) = tags_of(path)["covr"]
        self.assertEqual(bytes(cover), JPEG_DATA)
        self.assertEqual(cover.imageformat, JPEG)
        self.assertEqual(self.asked, [URL])
        self.assertEqual(self.logger.warnings, [])
        leftovers = [n for n in os.listdir(self.folder) if n.startswith(".vidl-cover")]
        self.assertEqual(leftovers, [])
        self.assertAlmostEqual(MP4(path).info.length, 2.0, delta=0.2)

    def test_the_cover_is_downloaded_once_for_a_channel(self):
        paths = [self.video(f"{n}.mp4") for n in range(3)]
        for path in paths:
            _ = self.run_pp({"filepath": path, COVER_FIELD: URL})
        self.assertEqual(self.asked, [URL])
        for path in paths:
            self.assertEqual(bytes(tags_of(path)["covr"][0]), JPEG_DATA)

    def test_a_connection_reset_is_retried(self):
        self.answers = [reset(), reset(), JPEG_DATA]
        path = self.video()
        _ = self.run_pp({"filepath": path, COVER_FIELD: URL})
        self.assertEqual(self.asked, [URL] * 3)
        self.assertEqual(bytes(tags_of(path)["covr"][0]), JPEG_DATA)
        self.assertEqual(len(self.pauses), 2)

    def test_without_a_cover_there_is_a_warning_and_no_other_image(self):
        self.answers = [reset()]
        path = self.video()
        before = tags_of(path)
        _ = self.run_pp({"filepath": path, COVER_FIELD: URL})
        self.assertNotIn("covr", tags_of(path))
        self.assertEqual(tags_of(path), before)
        self.assertEqual(len(self.asked), len(CoverCache.PAUSES) + 1)
        self.assertTrue(
            any("channel cover was not written" in w for w in self.logger.warnings)
        )

    def test_nothing_without_a_cover_url(self):
        path = self.video()
        _ = self.run_pp({"filepath": path})
        self.assertNotIn("covr", tags_of(path))
        self.assertEqual(self.asked, [])

    def test_a_missing_file_or_another_container(self):
        _ = self.run_pp(
            {"filepath": os.path.join(self.folder, "x.mp4"), COVER_FIELD: URL}
        )
        webm = os.path.join(self.folder, "x.webm")
        with open(webm, "wb") as f:
            _ = f.write(b"webm")
        _ = self.run_pp({"filepath": webm, COVER_FIELD: URL})
        self.assertEqual(self.asked, [])
        self.assertEqual(self.logger.warnings, [])

    def test_only_new_downloads_get_the_cover(self):
        path = self.video()
        before = os.stat(path).st_mtime_ns
        _ = self.run_pp(
            {"filepath": path, COVER_FIELD: URL, "__real_download": False}, new=True
        )
        self.assertNotIn("covr", tags_of(path))
        self.assertEqual(os.stat(path).st_mtime_ns, before)
        self.assertEqual(self.asked, [])
        _ = self.run_pp(
            {"filepath": path, COVER_FIELD: URL, "__real_download": True}, new=True
        )
        self.assertEqual(bytes(tags_of(path)["covr"][0]), JPEG_DATA)

    def test_the_view_names_the_step(self):
        self.assertEqual(ChannelCoverPP.pp_key(), Hook.State.COVER.value)
        self.assertEqual(Hook.State.process(ChannelCoverPP.pp_key()), "Cover")
