"""The channel cover of new downloads.

yt-dlp downloads a thumbnail for every video, once, and a failed download
(e.g. a connection reset) is only a warning: the file is then saved without a
cover. The channel cover is the same image for every video of a channel (and
of its sub channels), so it is downloaded by ViDL instead, once per run:

- CoverCache keeps the covers by URL. A cover that is wanted by several slots
  at the same time is downloaded once, the others wait for it. A failed
  download is retried with growing pauses, and a cover that could not be
  downloaded is not kept, so the next video tries again.
- ChannelCoverPP writes the cover to a new download with mutagen, as the last
  post-processor. The video stage (vidl/metadata.py) has removed the
  thumbnails of the video then, so yt-dlp neither downloads nor embeds one.
  The thumbnail of the video is never used instead: when the cover cannot be
  downloaded, the file has none and a warning says so.
"""

import os
import shutil
import subprocess
import tempfile
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from contextlib import suppress
from threading import Lock
from typing import Any, ClassVar, Protocol, cast

from mutagen.mp4 import MP4, MP4Cover
from yt_dlp.postprocessor.common import PostProcessor
from yt_dlp.postprocessor.ffmpeg import (  # pyright: ignore[reportMissingTypeStubs]
    FFmpegPostProcessor as UntypedFFmpegPostProcessor,
)
from yt_dlp.YoutubeDL import YoutubeDL

FFmpegPostProcessor = cast(type[PostProcessor], UntypedFFmpegPostProcessor)

InfoDict = dict[str, Any]  # pyright: ignore[reportExplicitAny]

# The info field with the URL of the channel cover, set by the video stage
COVER_FIELD = "vidl_channel_cover"

# The image formats of an mp4 cover (mutagen has no types)
JPEG = cast(int, MP4Cover.FORMAT_JPEG)
PNG = cast(int, MP4Cover.FORMAT_PNG)

# The extensions that have mp4 atoms, see vidl/metadata.py
COVER_EXTENSIONS: tuple[str, ...] = ("mp4", "m4a", "m4v", "mov")


class _Response(Protocol):
    def read(self) -> bytes: ...

    def close(self) -> None: ...


class CoverError(Exception):
    """The cover could not be downloaded or read as an image."""


def image_format(data: bytes) -> int | None:
    """The MP4Cover format of JPEG and PNG data, None for anything else."""
    if data.startswith(b"\xff\xd8\xff"):
        return JPEG
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return PNG
    return None


def to_png(data: bytes, ffmpeg: str = "ffmpeg") -> bytes:
    """Another image format (e.g. WebP) as PNG, converted by ffmpeg, as mp4
    covers can only be JPEG or PNG."""
    try:
        result = subprocess.run(
            [ffmpeg, "-v", "error", "-i", "pipe:0", "-frames:v", "1"]
            + ["-c:v", "png", "-f", "image2pipe", "pipe:1"],
            input=data,
            capture_output=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise CoverError(f"the image could not be converted ({e})") from e
    if result.returncode != 0 or image_format(result.stdout) != PNG:
        raise CoverError("the image could not be converted to PNG")
    return result.stdout


class CoverCache:
    """The covers by URL, downloaded once, see the module text."""

    # The pauses before the second and later attempts, so a cover is
    # downloaded up to len(PAUSES) + 1 times
    PAUSES: ClassVar[tuple[float, ...]] = (2.0, 5.0, 15.0, 30.0, 60.0)
    # Channel avatars are a few hundred kilobytes
    MAX_ENTRIES: ClassVar[int] = 64

    def __init__(self, pause: Callable[[float], None] = time.sleep) -> None:
        self.__pause = pause
        self.__lock = Lock()
        self.__covers: OrderedDict[str, MP4Cover] = OrderedDict()
        self.__downloads: dict[str, Lock] = {}  # one lock per URL

    def get(
        self,
        url: str,
        fetch: Callable[[str], bytes],
        convert: Callable[[bytes], bytes] = to_png,
        report: Callable[[str], None] | None = None,
    ) -> MP4Cover:
        """The cover at url, downloaded with fetch unless it is kept already.
        Raises CoverError when every attempt has failed."""
        with self.__lock:
            download = self.__downloads.setdefault(url, Lock())
        with download:  # another slot may be downloading it right now
            with self.__lock:
                if (cover := self.__covers.get(url)) is not None:
                    self.__covers.move_to_end(url)
                    return cover
            cover = self.__download(url, fetch, convert, report)
            with self.__lock:
                self.__covers[url] = cover
                while len(self.__covers) > self.MAX_ENTRIES:
                    _ = self.__covers.popitem(last=False)
            return cover

    def __len__(self) -> int:
        with self.__lock:
            return len(self.__covers)

    def clear(self) -> None:
        with self.__lock:
            self.__covers.clear()

    def __download(
        self,
        url: str,
        fetch: Callable[[str], bytes],
        convert: Callable[[bytes], bytes],
        report: Callable[[str], None] | None,
    ) -> MP4Cover:
        attempts = len(self.PAUSES) + 1
        problem = ""
        for attempt in range(1, attempts + 1):
            if attempt > 1:
                pause = self.PAUSES[attempt - 2]
                if report is not None:
                    report(
                        f"The channel cover could not be downloaded ({problem}), "
                        + f"trying again in {pause:g} s ({attempt}/{attempts})"
                    )
                self.__pause(pause)
            try:
                data = fetch(url)
            except Exception as e:  # noqa: BLE001 - any failure is retried
                problem = f"{type(e).__name__}: {e}"
                continue
            if not data:
                problem = "it was empty"
                continue
            kind = image_format(data)
            if kind is None:
                data = convert(data)  # CoverError when it is no image
                kind = PNG
            return MP4Cover(data, imageformat=kind)
        raise CoverError(f"{attempts} attempts failed, the last: {problem}")


# Shared by all slots and downloaders of the run
COVERS = CoverCache()


class ChannelCoverPP(PostProcessor):
    """Writes the channel cover (from COVERS) to the downloaded file with
    mutagen. As AtomPostProcessor it writes to a copy that replaces the file,
    and it never raises: a failure only reports a warning."""

    KEY: ClassVar[str] = "ChannelCover"

    def __init__(
        self, downloader: YoutubeDL | None = None, cache: CoverCache | None = None
    ) -> None:
        self.__cache = cache if cache is not None else COVERS
        super().__init__(downloader)

    @classmethod
    def pp_key(cls) -> str:  # pyright: ignore[reportImplicitOverride]
        return cls.KEY

    # Constructed with the downloader and then added to it, the hooks would be
    # added twice (see _SingleHooks in vidl/metadata.py)
    def add_progress_hook(self, ph: Callable[[str], object]) -> None:  # pyright: ignore[reportImplicitOverride]
        hooks = cast(list[object], getattr(self, "_progress_hooks", []))
        if ph not in hooks:
            super().add_progress_hook(ph)

    def run(self, info: InfoDict) -> tuple[list[str], InfoDict]:  # pyright: ignore[reportImplicitOverride, reportIncompatibleMethodOverride]
        try:
            self.__apply(info)
        except Exception as e:  # noqa: BLE001 - must never break a download
            self.__warn(f"The channel cover was not written, {type(e).__name__}: {e}")
        return [], info

    def __apply(self, info: Mapping[str, object]) -> None:
        url = info.get(COVER_FIELD)
        if not isinstance(url, str) or not url:
            return
        filepath = info.get("filepath")
        if not isinstance(filepath, str) or not os.path.isfile(filepath):
            return self.__say("Skipping the channel cover, the file is missing")
        suffix = os.path.splitext(filepath)[1].lstrip(".").lower()
        if suffix not in COVER_EXTENSIONS:
            return self.__say(f"Skipping the channel cover, {suffix} has no atoms")
        cover = self.__cache.get(url, self.__fetch, self.__convert, self.__warn)
        self.__say(f'Writing the channel cover to "{filepath}"')
        directory = os.path.dirname(filepath) or "."
        handle, temporary = tempfile.mkstemp(
            prefix=".vidl-cover-", suffix=".tmp", dir=directory
        )
        os.close(handle)
        try:
            _ = shutil.copy2(filepath, temporary)
            mp4 = MP4(temporary)
            if mp4.tags is None:
                mp4.add_tags()
            tags = mp4.tags
            assert tags is not None
            tags["covr"] = [cover]
            mp4.save()  # pyright: ignore[reportUnknownMemberType]
            os.replace(temporary, filepath)
        finally:
            with suppress(OSError):
                os.remove(temporary)

    def __fetch(self, url: str) -> bytes:
        downloader = cast(object, getattr(self, "_downloader", None))
        urlopen = cast(object, getattr(downloader, "urlopen", None))
        if not callable(urlopen):
            raise CoverError("there is no downloader")
        # The downloader's network settings (proxy, cookies, certificates)
        response = cast(_Response, urlopen(url))
        try:
            return response.read()
        finally:
            with suppress(Exception):
                response.close()

    def __convert(self, data: bytes) -> bytes:
        executable: object = None
        downloader = cast(object, getattr(self, "_downloader", None))
        if downloader is not None:
            ffmpeg = cast(Callable[[object], object], FFmpegPostProcessor)
            with suppress(Exception):
                executable = cast(
                    object, getattr(ffmpeg(downloader), "executable", None)
                )
        return to_png(data, executable if isinstance(executable, str) else "ffmpeg")

    def __say(self, message: str) -> None:
        try:
            _ = cast(Callable[[str], object], self.to_screen)(message)
        except Exception:  # noqa: BLE001, S110
            pass

    def __warn(self, message: str) -> None:
        # A failing logger must not break a download either
        try:
            self.report_warning(f"[{self.pp_key()}] {message}")
        except Exception:  # noqa: BLE001, S110
            pass
