"""Rewrites the tags of existing mp4/m4v files of YouTube videos to the format
of new downloads, see vidl/metadata.py.

    python -m vidl.retag FOLDER [--dry-run] [...]

For each file the video id is taken from the "tven" atom, or from the file name
when that is no id (older versions of ViDL wrote the title there, and the file
name is the id), the video is looked up on YouTube, and the tags are written
with the same rules as for a new download (metadata_updates, atom_values).

Speed and safety:

- By default the tags are written to the file itself with mutagen: no copy,
  so it is as fast as it can be and needs no free space. The audio and video
  streams are not touched, but mutagen moves the data after the tags when they
  need more room, so a write that is interrupted (a crash, a full disk, an
  unplugged drive) can damage the file. Ctrl-C is held back until the write is
  done. The file is read back and checked afterwards, and the modification
  time is restored. A failed check is reported as "the file may be damaged".
- With --safe the tags are written with mutagen to a copy that is checked and
  then replaces the file, so a failure leaves the file as it was. The copy
  keeps the modification time and permissions, and on macOS the extended
  attributes (Finder tags), as "cp -p" does. Its creation date is new.
- A file is only changed when YouTube's answer is for the same video, that is
  its id matches. A duration that differs from that of the file (beyond a
  tolerance) is only a warning, as videos are shortened or edited later; when
  tven and the file name hold different ids, the one with the duration of the
  file is preferred.
- The new file (the copy before it replaces the file) is read back: every tag
  must be as planned, all other tags (such as an existing cover) unchanged,
  and the audio and video streams, checked with ffprobe, the same. The file must also not have changed
  meanwhile.
- Only the tags of new downloads are written. The episode number is that of the
  video in the uploads of its channel (the first video is 1, see
  vidl/episodes.py), counted from the list of the channel, which is fetched
  once for each channel (again, a few times, when YouTube stops it early). The season is 1 unless YouTube gives the video one,
  as for a download, so the one in the file is replaced. The grouping cannot
  be derived from a single video, so the one in the file is kept, as is the
  resolution class (hdvd) if the height cannot be read. Tags are only removed when new
  downloads do not have them either: the comment, the encoder, and the
  explicit rating of a video that is not.
- A file without a cover gets the channel cover, as new downloads do: the
  avatar of the channel (the thumbnail of the video only when the channel has
  none), downloaded once per run and retried when it fails (vidl/cover.py).
  A cover that is there is kept. When the cover cannot be downloaded, the
  rest is tagged with a warning, and the file is not current without one, so
  the next run adds it.
- Files that are already in the new format are left alone (without a request),
  so an interrupted run can be repeated. --force checks them anyway, and
  --force-small-episodes those whose episode number is below 256 or missing,
  the ones ffmpeg may have cut to one byte.
- YouTube is asked slowly, and the run never stops by itself. When YouTube
  restricts the requests (bot check, rate limit) or the network is down, the
  same request is asked again after a longer pause (1 minute, doubled each
  time, at most 10 minutes); once an answer comes the pause is the regular one
  again. A video that cannot be played (age restricted, members only ...)
  is tagged with the metadata YouTube shows of it; only a video without any
  (often removed, or its channel taken down) is skipped, and the next file
  is done.
"""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from collections import Counter
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from enum import Enum
from typing import ClassVar, Protocol, TypeVar, cast

from mutagen import MutagenError
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm
from yt_dlp import YoutubeDL

from .config import Config
from .cover import CoverCache, CoverError
from .episodes import (
    PLAYLIST,
    UPLOADS,
    EpisodeIndex,
    IncompleteList,
    complete_ids,
    uploads_url,
)
from .error import Error
from .metadata import (
    ATOMS_REMOVED,
    FREEFORM_PREFIX,
    MetadataContext,
    atom_values,
    channel_thumbnail,
    metadata_updates,
)

YOUTUBE_ID = re.compile(r"[A-Za-z0-9_-]{11}", re.ASCII)
EXTENSIONS: tuple[str, ...] = (".mp4", ".m4v")
WATCH_URL = "https://www.youtube.com/watch?v="

# ffmpeg metadata key -> (atom, numeric), what ffmpeg's mp4 muxer writes
ATOMS: dict[str, tuple[str, bool]] = {
    "title": ("©nam", False),
    "artist": ("©ART", False),
    "album_artist": ("aART", False),
    "album": ("©alb", False),
    "show": ("tvsh", False),
    "media_type": ("stik", True),
    "hd_video": ("hdvd", True),
    "date": ("©day", False),
    "genre": ("©gen", False),
    "episode_sort": ("tves", True),
    "episode_id": ("tven", False),
    "season_number": ("tvsn", True),
    "network": ("tvnn", False),
    "description": ("desc", False),
    "synopsis": ("ldes", False),
    "keywords": ("keyw", False),
    "comment": ("©cmt", False),
    "grouping": ("©grp", False),
}
# An empty value removes these, as it does in ffmpeg. For the others it means
# there is nothing to write, which does not remove what the file has
REMOVED_WHEN_EMPTY: frozenset[str] = frozenset({"©cmt"})
# The largest value of an atom of this width
INTEGER_LIMITS: dict[str, int] = {
    "stik": 255,
    "hdvd": 255,
    "tves": 2**31,
    "tvsn": 2**31,
}
# The order tags are shown in
ORDER: tuple[str, ...] = (
    "©nam",
    "©ART",
    "aART",
    "©alb",
    "tvsh",
    "stik",
    "hdvd",
    "©day",
    "©gen",
    "tves",
    "tven",
    "tvsn",
    "tvnn",
    "desc",
    "ldes",
    "sdes",
    "keyw",
    "rtng",
    "©grp",
    "©cmt",
    "©too",
    "©enc",
)

# How yt-dlp's FFmpegMetadataPP fills the metadata from the info of a video
# (_get_metadata_opts): the first of the keys that is set, joined by ", "
TAG_SOURCES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("title",), ("track", "title")),
    (("date",), ("upload_date",)),
    (("description", "synopsis"), ("description",)),
    (("comment",), ("webpage_url",)),
    (
        ("artist",),
        ("artist", "artists", "creator", "creators", "uploader", "uploader_id"),
    ),
    (("genre",), ("genre", "genres", "categories", "tags")),
    (("album",), ("album", "series")),
    (("album_artist",), ("album_artist", "album_artists")),
    (("show",), ("series",)),
    (("season_number",), ("season_number",)),
    (("episode_id",), ("episode", "episode_id")),
    (("episode_sort",), ("episode_number",)),
)
META_KEY = re.compile(r"meta(?P<index>\d+)?_(?P<key>.+)", re.DOTALL)


def _variadic(value: object) -> tuple[object, ...]:
    if isinstance(value, (str, bytes, Mapping)):
        return (cast(object, value),)
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(cast("Sequence[object]", value))
    return (value,)


def ffmpeg_tags(info: Mapping[str, object]) -> dict[str, str]:
    """The metadata yt-dlp's FFmpegMetadataPP gives ffmpeg for the info of a
    video (only the keys of ATOMS are of use): its own mapping of the info
    fields, overridden by the meta_* fields. An empty text removes the tag."""
    tags: dict[str, str] = {}
    for keys, sources in TAG_SOURCES:
        value = next((info[key] for key in sources if info.get(key) is not None), None)
        if value is None or (isinstance(value, str) and value == ""):
            continue
        text = ", ".join(map(str, _variadic(value))).replace("\0", "")
        if text == "" and not isinstance(value, (list, tuple)):
            continue
        tags.update(dict.fromkeys(keys, text))
    for name, value in info.items():
        found = META_KEY.fullmatch(name)
        # Without an index they are for the file, otherwise for a stream
        if found and found.group("index") is None and isinstance(value, str):
            tags[found.group("key")] = value.replace("\0", "")
    return tags


@dataclass(frozen=True)
class Target:
    """The tags of a file as they are to be: the atoms to set, with the values
    as mutagen takes them, and the atoms to remove."""

    values: dict[str, list[object]]
    remove: frozenset[str]


def target_atoms(info: Mapping[str, object]) -> Target:
    """The tags new downloads get for the info of a video, which has the
    fields of metadata_updates: FFmpegMetadataPP's (ffmpeg_tags) and then those
    of AtomPostProcessor (atom_values)."""
    tags = ffmpeg_tags(info)
    values: dict[str, list[object]] = {}
    remove: set[str] = set(ATOMS_REMOVED)
    for key, text in tags.items():
        if key not in ATOMS:
            continue
        atom, numeric = ATOMS[key]
        if text == "":
            if atom in REMOVED_WHEN_EMPTY:
                remove.add(atom)
        elif not numeric:
            values[atom] = [text]
        elif (number := _integer(text)) is not None and number < INTEGER_LIMITS[atom]:
            values[atom] = [number]
    atoms = atom_values(info)
    values.update(atoms)
    if "rtng" not in atoms:
        remove.add("rtng")
    return Target(values, frozenset(remove))


def _integer(text: str) -> int | None:
    try:
        number = int(text)
    except ValueError:
        return None
    return number if number >= 0 else None


def normal(values: object) -> tuple[str, ...]:
    """The values of an atom as texts, to compare them: freeform data decoded,
    numbers as text, a cover as a marker."""
    if values is None:
        return ()
    items = cast("list[object]", values) if isinstance(values, list) else [values]
    result: list[str] = []
    for item in items:
        if isinstance(item, MP4FreeForm):
            result.append(bytes(item).decode("utf-8", "replace"))
        elif isinstance(item, MP4Cover):
            result.append(f"<cover {len(bytes(item))} bytes>")
        elif isinstance(item, (bytes, bytearray)):
            result.append(bytes(item).decode("utf-8", "replace"))
        else:
            result.append(str(item))
    return tuple(result)


@dataclass(frozen=True)
class Change:
    """A tag that is different, as texts. new is None when it is removed, old
    is None when it is new."""

    atom: str
    old: str | None
    new: str | None

    def __str__(self) -> str:  # pyright: ignore[reportImplicitOverride]
        name = self.atom.removeprefix(FREEFORM_PREFIX)
        return f"{name}: {_shown(self.old)} -> {_shown(self.new)}"


def _shown(text: str | None, limit: int = 60) -> str:
    if text is None:
        return "(none)"
    text = " ".join(text.split())
    return repr(text if len(text) <= limit else text[: limit - 1] + "…")


def plan_changes(tags: Mapping[str, object], target: Target) -> list[Change]:
    """The tags that have to change to give the file the target."""
    changes: list[Change] = []
    for atom, values in target.values.items():
        old = normal(tags.get(atom))
        new = normal(values)
        if old != new:
            changes.append(
                Change(atom, ", ".join(old) if old else None, ", ".join(new))
            )
    for atom in target.remove:
        if atom in tags:
            changes.append(Change(atom, ", ".join(normal(tags[atom])), None))
    position = {atom: index for index, atom in enumerate(ORDER)}
    return sorted(changes, key=lambda c: (position.get(c.atom, len(ORDER)), c.atom))


def text_of(values: object) -> str | None:
    """The first value of an atom as text, if it is one."""
    texts = normal(values)
    return texts[0].strip() or None if texts else None


def candidate_ids(tags: Mapping[str, object], path: str) -> list[str]:
    """The video ids the file may have: the "tven" atom, then the file name,
    each only if it looks like a YouTube id (11 letters, digits, "-" and "_")."""
    stem = os.path.splitext(os.path.basename(path))[0]
    ids: list[str] = []
    for text in (text_of(tags.get("tven")), stem):
        if text and YOUTUBE_ID.fullmatch(text) and text not in ids:
            ids.append(text)
    return ids


# ffmpeg wrote the episode number as one byte, so 256 became 0 (the atom is
# left out) and 268 became 12: only a number above this is certainly right
SMALL_EPISODE = 256


def has_small_episode(tags: Mapping[str, object]) -> bool:
    """Whether the episode number of the file may have been cut to one byte
    (see SMALL_EPISODE): it is below 256, or there is none."""
    number = _number(tags.get("tves"), positive=True)
    return number is None or number < SMALL_EPISODE


def has_cover(tags: Mapping[str, object]) -> bool:
    covers = tags.get("covr")
    return isinstance(covers, list) and any(
        isinstance(c, MP4Cover) and len(bytes(c)) > 0
        for c in cast("list[object]", covers)
    )


def is_current(tags: Mapping[str, object]) -> bool:
    """Whether the file has the tags of a new download: a video id in "tven",
    the type TV show, the freeform tags (also EPISODE_ORDER, which says that
    the episode number is counted as it is now), season 1 (the season of
    older files was kept, which may be wrong; a video with a season of its own
    is checked again, which is harmless), a cover, and no encoder or
    comment. A file without a cover is asked again, so a run that could not
    download the cover is completed by the next one."""
    video = text_of(tags.get("tven"))
    if not video or not YOUTUBE_ID.fullmatch(video):
        return False
    if normal(tags.get("stik")) != ("10",):
        return False
    if normal(tags.get("tvsn")) != ("1",):
        return False
    for name in ("VIDEO_URL", "CHANNEL_ID", "UPLOAD_TIMESTAMP", "EPISODE_ORDER"):
        if FREEFORM_PREFIX + name not in tags:
            return False
    if not has_cover(tags):
        return False
    return not any(atom in tags for atom in (*ATOMS_REMOVED, "©cmt"))


@dataclass(frozen=True)
class Probe:
    """What ffprobe says of a file: the height of the video (not the cover)
    and a signature of the streams."""

    height: int | None
    streams: tuple[tuple[str, str, int, float | None], ...]


def probe_file(path: str) -> Probe | None:
    """Reads the streams of a file with ffprobe, None when that is not
    possible."""
    try:
        done = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_streams",
                os.path.abspath(path),
            ],
            capture_output=True,
            check=False,
            timeout=120,
        )
        if done.returncode != 0:
            return None
        data = cast("dict[str, object]", json.loads(done.stdout))
        streams: list[tuple[str, str, int, float | None]] = []
        height: int | None = None
        for item in cast("list[object]", data.get("streams", [])):
            stream = cast("dict[str, object]", item)
            kind = str(stream.get("codec_type", ""))
            disposition = cast("dict[str, object]", stream.get("disposition") or {})
            cover = int(str(disposition.get("attached_pic", 0)))
            duration = _seconds(stream.get("duration"))
            streams.append((kind, str(stream.get("codec_name", "")), cover, duration))
            found = stream.get("height")
            if (
                kind == "video"
                and not cover
                and height is None
                and isinstance(found, int)
                and found > 0
            ):
                height = found
        return Probe(height, tuple(streams))
    except (OSError, ValueError, subprocess.SubprocessError, TypeError, AttributeError):
        return None


def _seconds(value: object) -> float | None:
    try:
        return round(float(cast(str, value)), 1)
    except (TypeError, ValueError):
        return None


def clone(source: str, target: str) -> None:
    """Copies a file with its modification time, permissions and, with cp,
    its extended attributes and flags. On APFS a clone is made, which takes
    no space until the copy is changed."""
    commands: list[list[str]] = []
    if sys.platform == "darwin":
        commands.append(["cp", "-pc", "--", source, target])
    commands.append(["cp", "-p", "--", source, target])
    for command in commands:
        try:
            done = subprocess.run(command, capture_output=True, check=False)
        except OSError:
            continue
        if done.returncode == 0:
            return
        with suppress(OSError):
            os.remove(target)
    import shutil

    _ = shutil.copy2(source, target)


@dataclass(frozen=True)
class ChannelInfo:
    """What the page of a channel gives: its description and the URL of its
    cover (the avatar, as for new downloads, see channel_thumbnail)."""

    description: str | None = None
    cover_url: str | None = None


class SourceError(Exception):
    """YouTube had no usable answer, error says why. `incomplete` when the
    answer stopped short (a list with fewer videos than YouTube says it has),
    which YouTube does when it throttles: it is asked again, a few times."""

    def __init__(self, error: Error, incomplete: bool = False) -> None:
        super().__init__(error.summary)
        self.error: Error = error
        self.incomplete: bool = incomplete


class Source(Protocol):
    """Where the information of the videos comes from."""

    def video(self, video_id: str) -> Mapping[str, object]: ...

    def channel(self, info: Mapping[str, object]) -> "ChannelInfo":
        """The description and the cover of the channel of a video."""
        ...

    def image(self, url: str) -> bytes:
        """The data of an image, e.g. the channel cover."""
        ...

    def episodes(self, info: Mapping[str, object]) -> EpisodeIndex | None:
        """The numbering of the videos of the channel of a video, None when
        there is none (a loader of it may raise SourceError)."""
        ...


class _Quiet:
    """yt-dlp's output is not shown. The errors are returned as exceptions,
    the warnings are kept: a video that cannot be played (age restricted,
    members only, unavailable ...) is only a warning, see YoutubeSource."""

    def __init__(self) -> None:
        self.warnings: list[str] = []

    def debug(self, _message: str) -> None: ...

    def info(self, _message: str) -> None: ...

    def warning(self, message: str) -> None:
        self.warnings.append(message)

    def error(self, message: str) -> None:
        self.warnings.append(message)


class YoutubeSource:
    """The information of YouTube videos from yt-dlp, as ViDL gets it before
    a download (extracted without processing the formats).

    Only the tags are wanted, not the video, so a video that cannot be played
    (age restricted, members only, private ...) gives what YouTube shows of
    it: yt-dlp's "no formats" error is a warning then. The video is only an
    error when there is no metadata (no title, e.g. it was removed), or when
    the warning is a bot check or rate limit, which is retried later."""

    def __init__(
        self,
        cookie_browser: str | None = None,
        factory: Callable[[dict[str, object]], object] | None = None,
    ) -> None:
        self.__log = _Quiet()
        settings: dict[str, object] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "color": "no_color",
            "skip_download": True,
            "ignoreerrors": False,
            "logger": self.__log,
            "ignore_no_formats_error": True,
            "retries": 3,
            # No sleep_interval_requests: yt-dlp would pause after each of the
            # several HTTP requests of one video (about 4 s), on top of the
            # pause of the Retagger, which is the interval between videos
        }
        if cookie_browser:
            settings["cookiesfrombrowser"] = (cookie_browser, None, None, None)
        make = factory or cast("Callable[[dict[str, object]], object]", YoutubeDL)
        self.__ydl = make(settings)

    def close(self) -> None:
        with suppress(Exception):
            _ = cast("Callable[[], object]", getattr(self.__ydl, "close"))()  # noqa: B009

    def video(self, video_id: str) -> Mapping[str, object]:
        self.__log.warnings.clear()
        info = self.__extract(WATCH_URL + video_id, [video_id])
        problems = [Error(w, [video_id]) for w in self.__log.warnings]
        for problem in problems:
            if backs_off(problem):
                raise SourceError(problem)
        title = info.get("title")
        if not isinstance(title, str) or not title.strip():
            # The reason YouTube gave, rather than a warning about formats
            known = [p for p in problems if p.category is not Error.Category.UNKNOWN]
            reasons = known or problems or [Error("No metadata was returned")]
            raise SourceError(reasons[-1])
        return info

    def channel(self, info: Mapping[str, object]) -> ChannelInfo:
        url = info.get("channel_url")
        if not isinstance(url, str) or not url.startswith("https://"):
            return ChannelInfo()
        page = self.__extract(url, [])
        description = page.get("description")
        if isinstance(description, str):
            description = description.strip() or None
        else:
            description = None
        return ChannelInfo(description, channel_thumbnail(page))

    def image(self, url: str) -> bytes:
        urlopen = cast("Callable[[str], object]", getattr(self.__ydl, "urlopen"))  # noqa: B009
        response = urlopen(url)
        try:
            return cast("Callable[[], bytes]", getattr(response, "read"))()  # noqa: B009
        finally:
            with suppress(Exception):
                _ = cast("Callable[[], object]", getattr(response, "close"))()  # noqa: B009

    def episodes(self, info: Mapping[str, object]) -> EpisodeIndex | None:
        channel = info.get("channel_id")
        url = uploads_url(channel) if isinstance(channel, str) else None
        if url is None:
            return None
        return EpisodeIndex(lambda: self.__uploads(url), True, UPLOADS)

    # The ids of the uploads, newest first. The entries are loaded page by
    # page while they are read; when YouTube sends an empty page, yt-dlp only
    # warns ("Incomplete data received") and the list ends early
    def __uploads(self, url: str) -> list[str]:
        self.__log.warnings.clear()
        info = self.__extract(url, [])
        try:
            return complete_ids(info)
        except IncompleteList as e:
            warnings = [w for w in self.__log.warnings if w.strip()]
            text = f"{e}, {warnings[-1]}" if warnings else str(e)
            raise SourceError(Error(text), incomplete=True) from e
        except Exception as e:
            raise SourceError(Error.from_exception(e)) from e

    def __extract(self, url: str, known: list[str]) -> Mapping[str, object]:
        extract = cast("Callable[..., object]", getattr(self.__ydl, "extract_info"))  # noqa: B009
        try:
            info = extract(url, download=False, process=False)
        except Exception as e:
            raise SourceError(Error.from_exception(e, known)) from e
        if not isinstance(info, dict):
            raise SourceError(Error("No information was returned"))
        return cast("dict[str, object]", info)


class Status(Enum):
    UPDATED = "updated"
    WOULD_UPDATE = "would update"
    UNCHANGED = "unchanged"
    CURRENT = "current"
    SKIPPED = "skipped"
    FAILED = "failed"


@dataclass(frozen=True)
class Outcome:
    path: str
    status: Status
    message: str = ""
    changes: tuple[Change, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass
class Summary:
    counts: Counter[Status] = field(default_factory=lambda: Counter[Status]())
    limited: bool = False
    warnings: int = 0  # the files with a warning


_T = TypeVar("_T")


def backs_off(error: Error) -> bool:
    """Whether the error is about the requests, not the video: YouTube
    restricts them (bot check, rate limit) or the network is down. The request
    is asked again after a longer pause."""
    return error.category in (
        Error.Category.BOT_CHECK,
        Error.Category.RATE_LIMITED,
        Error.Category.NETWORK,
    )


class _Skip(Exception):
    """The file is left as it is, for a reason that is no error."""


def find_videos(folder: str, recursive: bool = True) -> list[str]:
    """The mp4 and m4v files in the folder, sorted. Hidden files and folders
    (also the temporary files of ViDL and macOS) are left out, and links to
    folders are not followed."""
    found: list[str] = []
    for root, directories, files in os.walk(folder):
        directories[:] = sorted(d for d in directories if not d.startswith("."))
        for name in sorted(files):
            if not name.startswith(".") and name.lower().endswith(EXTENSIONS):
                found.append(os.path.join(root, name))
        if not recursive:
            break
    return sorted(found)


class Retagger:
    """Gives existing files the tags of new downloads, see the module text."""

    # The pause between requests while YouTube restricts them or the network
    # is down: the first, doubled after each failed request, up to the most
    FIRST_BACKOFF: ClassVar[float] = 60.0
    MAX_INTERVAL: ClassVar[float] = 600.0
    # How often an incomplete answer is asked again (with the pauses above)
    # before it is given up: a list may also never add up
    INCOMPLETE_RETRIES: ClassVar[int] = 4

    def __init__(
        self,
        source: Source,
        *,
        dry_run: bool = False,
        force: bool = False,
        force_small_episodes: bool = False,
        safe: bool = False,
        sleep: float = 3.0,
        tolerance: float = 5.0,
        channel_descriptions: bool = True,
        limit: int | None = None,
        verbose: bool = False,
        probe: Callable[[str], Probe | None] = probe_file,
        pause: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        write: Callable[[str], None] = print,
        copy: Callable[[str, str], None] = clone,
    ) -> None:
        self.__source = source
        self.__dry_run = dry_run
        self.__force = force
        self.__force_small = force_small_episodes
        self.__safe = safe
        self.__sleep = sleep
        self.__tolerance = tolerance
        self.__channel_descriptions = channel_descriptions
        self.__limit = limit
        self.__verbose = verbose
        self.__probe = probe
        self.__pause = pause
        self.__clock = clock
        self.__last_request: float | None = None  # when the last one started
        self.__interval = sleep  # longer while YouTube restricts the requests
        self.__write = write
        self.__copy = copy
        self.__requests = 0  # the requests made so far
        self.__fetched = 0  # the files YouTube was asked about
        self.__channels: dict[str, ChannelInfo] = {}
        # The covers by URL, downloaded once and retried, as for downloads
        self.__covers = CoverCache(pause=pause)
        self.__indexes: dict[str, EpisodeIndex | None] = {}
        self.__listed: set[str] = set()

    def run(self, folder: str, recursive: bool = True) -> Summary:
        paths = find_videos(folder, recursive)
        summary = Summary()
        for number, path in enumerate(paths, start=1):
            outcome = self.process(path)
            summary.counts[outcome.status] += 1
            summary.warnings += 1 if outcome.warnings else 0
            self.__report(number, len(paths), folder, outcome)
            if self.__limit is not None and self.__fetched >= self.__limit:
                summary.limited = number < len(paths)
                break
        return summary

    def process(self, path: str) -> Outcome:
        """Retags one file. Never raises."""
        try:
            return self.__process(path)
        except _Skip as e:
            return Outcome(path, Status.SKIPPED, str(e))
        except Exception as e:  # noqa: BLE001 - a file must not stop the run
            return Outcome(path, Status.FAILED, f"{type(e).__name__}: {e}")

    def __process(self, path: str) -> Outcome:
        if os.path.islink(path):
            raise _Skip("a symbolic link")
        before = os.stat(path)
        try:
            mp4 = MP4(path)
        except (MutagenError, OSError) as e:
            raise _Skip(f"not a readable mp4 ({type(e).__name__})") from e
        tags = _tags(mp4)
        ids = candidate_ids(tags, path)
        if not ids:
            raise _Skip("no video id in tven or in the file name")
        if not self.__forced(tags) and is_current(tags):
            return Outcome(path, Status.CURRENT, "already in the current format")
        length = float(mp4.info.length)
        probe = self.__probe(path)
        info, warnings = self.__fetch(ids, length)
        episode, order = self.__episode(info, tags)
        existing = text_of(tags.get("sdes"))
        description = existing
        if self.__channel_descriptions:
            description = self.__channel(info).description or existing
        context = MetadataContext(
            episode_number=episode,
            episode_order=order,
            # The season is 1 unless the video has one, as for a download
            group=text_of(tags.get("©grp")),
            channel_description=description,
        )
        video = dict(info)
        # The height of the file, not of the best format YouTube offers
        for key in ("height", "width", "requested_formats"):
            _ = video.pop(key, None)
        if probe is not None and probe.height is not None:
            video["height"] = probe.height
        video.update(metadata_updates(video, context))
        target = target_atoms(video)
        if not has_cover(tags):
            cover, problem = self.__cover(info)
            if cover is not None:
                target.values["covr"] = [cover]
            elif problem is not None:
                warnings = (*warnings, problem)
        changes = tuple(plan_changes(tags, target))
        if not changes:
            return Outcome(
                path, Status.UNCHANGED, "the tags are as they should be", (), warnings
            )
        text = f"{len(changes)} tag{'s' if len(changes) != 1 else ''}"
        if self.__dry_run:
            return Outcome(path, Status.WOULD_UPDATE, text, changes, warnings)
        if self.__safe:
            self.__replace(path, before, tags, target, probe, length)
        else:
            self.__rewrite(path, before, tags, target, probe, length)
        return Outcome(path, Status.UPDATED, text, changes, warnings)

    def __forced(self, tags: Mapping[str, object]) -> bool:
        """Whether a file in the current format is checked anyway."""
        return self.__force or (self.__force_small and has_small_episode(tags))

    def __fetch(
        self, ids: list[str], length: float
    ) -> tuple[Mapping[str, object], tuple[str, ...]]:
        """The info of the video of the file, and the warnings about it.

        The id says which video it is. A duration that differs from that of the
        file is no reason to leave the file alone, as videos are shortened or
        edited after they were downloaded: it is a warning. When there are two
        ids (tven and the file name) and only one has the duration of the file,
        that one is taken. Otherwise the first video that was found is."""
        problems: list[str] = []
        different: tuple[Mapping[str, object], str] | None = None
        self.__fetched += 1
        for video_id in ids:
            try:
                info = self.__ask(lambda v=video_id: self.__source.video(v))
            except SourceError as e:
                # Unavailable, removed, private ...: the file is skipped
                problems.append(f"{video_id}: {e.error.summary}")
                continue
            if info.get("id") != video_id:
                problems.append(f"{video_id}: YouTube answered with another video")
                continue
            duration = info.get("duration")
            if isinstance(duration, (int, float)) and not isinstance(duration, bool):
                allowed = max(self.__tolerance, 0.02 * float(duration))
                if abs(float(duration) - length) > allowed:
                    if different is None:
                        different = (
                            info,
                            f"the video is {_clock(float(duration))} long on "
                            + f"YouTube, the file {_clock(length)}",
                        )
                    continue
            return info, ()
        if different is not None:
            return different[0], (different[1],)
        raise _Skip("; ".join(problems))

    def __ask(
        self, request: Callable[[], _T], again: Callable[[], None] | None = None
    ) -> _T:
        """Asks YouTube, slowly. When YouTube restricts the requests or the
        network is down (see backs_off) the run does not stop: the request is
        asked again after a longer pause, FIRST_BACKOFF doubled each time up to
        MAX_INTERVAL. An answer brings the regular interval back. `again` is
        called before a request is repeated. An incomplete answer is asked
        again the same way, INCOMPLETE_RETRIES times. Other errors are raised."""
        incomplete = 0
        while True:
            self.__throttle()
            try:
                result = request()
            except SourceError as e:
                if e.incomplete and incomplete < Retagger.INCOMPLETE_RETRIES:
                    incomplete += 1
                elif not backs_off(e.error):
                    raise
                self.__interval = min(
                    Retagger.MAX_INTERVAL,
                    max(Retagger.FIRST_BACKOFF, 2 * self.__interval),
                )
                reason = (
                    "the answer was incomplete"
                    if e.incomplete
                    else "the network seems to be down"
                    if e.error.category is Error.Category.NETWORK
                    else "YouTube restricts the requests"
                )
                self.__write(
                    f"      {reason} ({e.error.summary}), asking again in "
                    + f"{_clock(self.__interval)}"
                )
                if again is not None:
                    again()
                continue
            if self.__interval != self.__sleep:
                self.__interval = self.__sleep
                self.__write("      YouTube answers again, back to the regular pace")
            return result

    # YouTube is asked slowly: the requests start at least `sleep` seconds
    # apart (longer while it restricts them). The time the request and the work on the file took counts, so
    # the pause is only what is left of the interval (never more than it, also
    # when the clock stood still or went back, e.g. in a sleeping computer)
    def __throttle(self) -> None:
        now = self.__clock()
        if self.__last_request is not None:
            wait = self.__interval - (now - self.__last_request)
            if wait > 0:
                self.__pause(min(wait, self.__interval))
                now = self.__clock()
        self.__last_request = now
        self.__requests += 1

    def __episode(
        self, info: Mapping[str, object], tags: Mapping[str, object]
    ) -> tuple[int | None, str | None]:
        """The episode number of the video and how it was counted: the first
        video of the channel is 1. The number in the file is kept when there is
        no list (or the video is not in it, e.g. it is for members only), and
        when it was counted over a playlist, which cannot be known here."""
        existing = _number(tags.get("tves"), positive=True)
        kept_order = text_of(tags.get(FREEFORM_PREFIX + "EPISODE_ORDER"))
        if kept_order == PLAYLIST and existing is not None:
            return existing, PLAYLIST
        keep = (existing, kept_order if existing is not None else None)
        video_id = info.get("id")
        channel = info.get("channel_id")
        if not isinstance(video_id, str) or not isinstance(channel, str):
            return keep
        if channel not in self.__indexes:
            self.__indexes[channel] = self.__source.episodes(info)
        index = self.__indexes[channel]
        if index is None:
            return keep
        first = channel not in self.__listed
        if first:
            self.__listed.add(channel)
            self.__write(f"      listing the uploads of the channel {channel} ...")

        def renew() -> None:  # a failed index stays failed, a new one is asked
            self.__indexes[channel] = self.__source.episodes(info)

        def listed() -> int | None:
            current = self.__indexes[channel]
            return current.number(video_id) if current is not None else None

        try:
            # Only the first file of a channel makes the request
            number = self.__ask(listed, renew) if first else listed()
        except SourceError as e:
            self.__write(f"      the uploads could not be listed ({e.error.summary})")
            return keep
        index = self.__indexes[channel]
        if index is None:
            return keep
        if first and index.size is not None:
            self.__write(f"      {index.size} videos")
        return (number, index.order) if number is not None else keep

    def __channel(self, info: Mapping[str, object]) -> ChannelInfo:
        """The description and the cover of the channel of the video, asked
        once for each channel. Nothing when the channel cannot be asked."""
        key = info.get("channel_id") or info.get("channel_url")
        if not isinstance(key, str) or not key:
            return ChannelInfo()
        if key not in self.__channels:
            try:
                self.__channels[key] = self.__ask(lambda: self.__source.channel(info))
            except SourceError:
                self.__channels[key] = ChannelInfo()
        return self.__channels[key]

    def __cover(self, info: Mapping[str, object]) -> tuple[MP4Cover | None, str | None]:
        """The channel cover for a file that has none, as new downloads get
        it: the channel avatar, or the thumbnail of the video only when the
        channel has no avatar. Each image is downloaded once and retried when
        it fails (CoverCache). Without a cover the second value says why, and
        the file stays without one, so the next run tries again."""
        url = self.__channel(info).cover_url or video_thumbnail(info)
        if url is None:
            return None, "no cover was found for the channel"
        try:
            cover = self.__covers.get(
                url, self.__source.image, report=lambda m: self.__write(f"      {m}")
            )
        except CoverError as e:
            return None, f"the cover could not be downloaded ({e})"
        return cover, None

    def __rewrite(
        self,
        path: str,
        before: os.stat_result,
        tags: Mapping[str, object],
        target: Target,
        probe: Probe | None,
        length: float,
    ) -> None:
        """Writes the tags to the file itself: no copy is made, which is the
        fastest, needs no free space and keeps the file (its creation date,
        extended attributes, hard links) as it is. mutagen moves the data after
        the tags when they need more room, so a write that is interrupted may
        leave a damaged file. The modification time is restored."""
        now = os.stat(path)
        if (now.st_size, now.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
            raise RuntimeError("the file changed while it was being processed")
        started = False
        try:
            mp4 = MP4(path)
            self.__apply(mp4, target)
            started = True
            with _interrupt_after():
                mp4.save()  # pyright: ignore[reportUnknownMemberType]
            self.__check(path, tags, target, probe, length)
        except Exception as e:
            if started:
                raise RuntimeError(f"the file may be damaged: {e}") from e
            raise
        finally:
            if started:
                with suppress(OSError):
                    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))

    @staticmethod
    def __apply(mp4: MP4, target: Target) -> None:
        if mp4.tags is None:
            mp4.add_tags()
        written = mp4.tags
        assert written is not None
        for atom in target.remove:
            if atom in written:
                del written[atom]
        for atom, values in target.values.items():
            written[atom] = values

    def __replace(
        self,
        path: str,
        before: os.stat_result,
        tags: Mapping[str, object],
        target: Target,
        probe: Probe | None,
        length: float,
    ) -> None:
        """Writes the tags to a copy that is checked and then replaces the file."""
        directory = os.path.dirname(path) or "."
        temporary = os.path.join(directory, f".vidl-retag-{uuid.uuid4().hex}.tmp")
        try:
            self.__copy(path, temporary)
            mp4 = MP4(temporary)
            self.__apply(mp4, target)
            mp4.save()  # pyright: ignore[reportUnknownMemberType]
            self.__check(temporary, tags, target, probe, length)
            with open(temporary, "rb+") as f:
                os.fsync(f.fileno())
            os.utime(temporary, ns=(before.st_atime_ns, before.st_mtime_ns))
            now = os.stat(path)
            if (now.st_size, now.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
                raise RuntimeError("the file changed while it was being processed")
            os.replace(temporary, path)
        finally:
            with suppress(OSError):
                os.remove(temporary)

    def __check(
        self,
        path: str,
        old: Mapping[str, object],
        target: Target,
        probe: Probe | None,
        length: float,
    ) -> None:
        """Reads the new file back, before it replaces the file."""
        try:
            new = MP4(path)
        except (MutagenError, OSError) as e:
            raise RuntimeError(
                f"the new file cannot be read ({type(e).__name__})"
            ) from e
        tags = _tags(new)
        for atom, values in target.values.items():
            if normal(tags.get(atom)) != normal(values):
                raise RuntimeError(f"the tag {atom} was not written")
        for atom in target.remove:
            if atom in tags:
                raise RuntimeError(f"the tag {atom} was not removed")
        for atom, values in old.items():
            untouched = atom not in target.values and atom not in target.remove
            if untouched and normal(tags.get(atom)) != normal(values):
                raise RuntimeError(f"the tag {atom} was changed")
        for atom in tags:
            if atom not in old and atom not in target.values:
                raise RuntimeError(f"the tag {atom} appeared")
        if abs(float(new.info.length) - length) > 0.001:
            raise RuntimeError("the duration changed")
        if probe is not None:
            after = self.__probe(path)
            # A cover added is a stream for ffprobe, the media must be the same
            if after is None or _media(after) != _media(probe):
                raise RuntimeError("the streams of the new file differ")

    def __report(self, number: int, total: int, folder: str, outcome: Outcome) -> None:
        name = os.path.relpath(outcome.path, folder)
        width = len(str(total))
        line = f"[{number:>{width}}/{total}] {outcome.status.value.upper():<12} {name}"
        if outcome.message:
            line += f"  ({outcome.message})"
        self.__write(line)
        for warning in outcome.warnings:
            self.__write(f"      warning: {warning}")
        if self.__verbose or self.__dry_run:
            for change in outcome.changes:
                self.__write(f"      {change}")


@contextmanager
def _interrupt_after() -> Generator[None]:
    """Holds back Ctrl-C while the tags are written to the file itself, as an
    interrupted write may damage it: the interrupt is raised when it is done.
    Without a main thread (no signals) nothing is held back."""
    received: list[int] = []
    try:
        previous = signal.signal(
            signal.SIGINT, lambda number, _frame: received.append(number)
        )
    except ValueError:  # not in the main thread
        yield
        return
    try:
        yield
    finally:
        _ = signal.signal(signal.SIGINT, previous)
        if received:
            raise KeyboardInterrupt


def _media(probe: Probe) -> tuple[tuple[str, str, int, float | None], ...]:
    """The streams that are no cover (attached picture)."""
    return tuple(stream for stream in probe.streams if not stream[2])


def video_thumbnail(info: Mapping[str, object]) -> str | None:
    """The URL of the best thumbnail of a video (unprocessed info): the one
    with the highest preference, then the largest."""
    best: tuple[tuple[float, int], str] | None = None
    thumbnails = info.get("thumbnails")
    for item in (
        cast("list[object]", thumbnails) if isinstance(thumbnails, list) else []
    ):
        if not isinstance(item, Mapping):
            continue
        thumbnail = cast("Mapping[str, object]", item)
        url = thumbnail.get("url")
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            continue
        preference = thumbnail.get("preference")
        width, height = thumbnail.get("width"), thumbnail.get("height")
        key = (
            float(preference)
            if isinstance(preference, (int, float)) and not isinstance(preference, bool)
            else -1.0,
            width * height if isinstance(width, int) and isinstance(height, int) else 0,
        )
        if best is None or key >= best[0]:  # the later of equals, as yt-dlp
            best = (key, url)
    if best is not None:
        return best[1]
    url = info.get("thumbnail")
    return (
        url
        if isinstance(url, str) and url.startswith(("https://", "http://"))
        else None
    )


def _tags(mp4: MP4) -> dict[str, object]:
    return dict(mp4.tags) if mp4.tags is not None else {}


def _number(values: object, positive: bool = False) -> int | None:
    texts = normal(values)
    if not texts:
        return None
    number = _integer(texts[0])
    if number is None or (positive and number <= 0):
        return None
    return number


def _clock(seconds: float) -> str:
    whole = round(seconds)
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02}:{secs:02}" if hours else f"{minutes}:{secs:02}"


class Arguments(argparse.Namespace):
    """The command line, typed."""

    folder: str = ""
    dry_run: bool = False
    force: bool = False
    force_small_episodes: bool = False
    safe: bool = False
    no_recursive: bool = False
    sleep: float = 3.0
    tolerance: float = 5.0
    limit: int | None = None
    no_channel_description: bool = False
    config: str | None = None
    cookies_from_browser: str | None = None
    verbose: bool = False


def cookie_browser(arguments: Arguments) -> str | None:
    """The browser to take cookies from: the option, else General.cookie_browser
    of the configuration file when there is one. The configuration is only read."""
    option = arguments.cookies_from_browser
    if option is not None:
        return None if option.strip().lower() in ("", "none") else option.strip()
    path = arguments.config
    if path is None:
        path = "config.ini" if os.path.exists("config.ini") else None
    if path is None:
        return None
    Config.initialize(path)
    Config.load()  # the file exists, a missing one would be written
    browser = Config.settings["General"].get("cookie_browser")
    return str(browser) if browser else None


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        prog="python -m vidl.retag",
        description="Rewrites the tags of the mp4/m4v files of YouTube videos in a "
        + "folder to the format of new ViDL downloads. The video id is taken from "
        + "the tven tag, or from the file name.",
    )
    _ = result.add_argument(
        "folder", help="the folder with the videos (searched recursively)"
    )
    _ = result.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="only show the tags that would change, nothing is written",
    )
    _ = result.add_argument(
        "--force",
        action="store_true",
        help="also retag files that already have the current format",
    )
    _ = result.add_argument(
        "--force-small-episodes",
        action="store_true",
        help="like --force, but only for files in the current format whose "
        + "episode number is below 256 or missing: ffmpeg cut the numbers of "
        + "files downloaded by earlier versions to one byte (268 became 12)",
    )
    _ = result.add_argument(
        "--safe",
        action="store_true",
        help="write the tags to a checked copy that replaces the file, instead "
        + "of to the file itself: slower, needs free space, but a failed or "
        + "interrupted write never damages the file",
    )
    _ = result.add_argument(
        "--no-recursive", action="store_true", help="leave out subfolders"
    )
    _ = result.add_argument(
        "--sleep",
        type=float,
        default=3.0,
        metavar="SECONDS",
        help="minimum time between the starts of two requests to YouTube, the "
        + "time the work on a file takes counts (default: %(default)s)",
    )
    _ = result.add_argument(
        "--tolerance",
        type=float,
        default=5.0,
        metavar="SECONDS",
        help="the largest difference between the duration of the file and of the "
        + "video (or 2%%, whichever is more) that is not warned about "
        + "(default: %(default)s)",
    )
    _ = result.add_argument(
        "--limit",
        type=int,
        metavar="N",
        help="stop after N files YouTube was asked about, to try it on a few",
    )
    _ = result.add_argument(
        "--no-channel-description",
        action="store_true",
        help="keep the channel description (sdes) in the files; the channel is "
        + "still asked for its cover when a file has none",
    )
    _ = result.add_argument(
        "--config",
        metavar="FILE",
        help="the ViDL configuration for the cookie browser (default: config.ini "
        + "if there is one)",
    )
    _ = result.add_argument(
        "--cookies-from-browser",
        metavar="BROWSER",
        help="the browser to take cookies from, or none (default: as in the "
        + "configuration)",
    )
    _ = result.add_argument(
        "-v", "--verbose", action="store_true", help="show the tags that were changed"
    )
    return result


def main(
    argv: Sequence[str] | None = None,
    source: Callable[[str | None], Source] | None = None,
) -> int:
    """The command line, returns the exit status: 0 when all went well, 1 when
    a file failed, 2 for wrong arguments, 130 when it was
    interrupted."""
    arguments = parser().parse_args(argv, namespace=Arguments())
    if not os.path.isdir(arguments.folder):
        print(f"ERROR: {arguments.folder} is not a folder", file=sys.stderr)
        return 2
    if arguments.config is not None and not os.path.isfile(arguments.config):
        print(f"ERROR: {arguments.config} does not exist", file=sys.stderr)
        return 2
    if arguments.sleep < 0 or arguments.tolerance < 0:
        print("ERROR: --sleep and --tolerance must not be negative", file=sys.stderr)
        return 2
    if arguments.limit is not None and arguments.limit < 1:
        print("ERROR: --limit must be at least 1", file=sys.stderr)
        return 2
    browser = cookie_browser(arguments)
    youtube = source(browser) if source is not None else YoutubeSource(browser)
    print(
        f"Retagging {arguments.folder}"
        + (" (dry run, nothing is written)" if arguments.dry_run else "")
        + (f", cookies from {browser}" if browser else "")
    )
    retagger = Retagger(
        youtube,
        dry_run=arguments.dry_run,
        force=arguments.force,
        force_small_episodes=arguments.force_small_episodes,
        safe=arguments.safe,
        sleep=arguments.sleep,
        tolerance=arguments.tolerance,
        channel_descriptions=not arguments.no_channel_description,
        limit=arguments.limit,
        verbose=arguments.verbose,
    )
    try:
        summary = retagger.run(arguments.folder, recursive=not arguments.no_recursive)
    except KeyboardInterrupt:
        print("Interrupted, the file being written was finished", file=sys.stderr)
        return 130
    finally:
        close = getattr(youtube, "close", None)
        if callable(close):
            _ = cast("Callable[[], object]", close)()
    parts = [f"{summary.counts[s]} {s.value}" for s in Status if summary.counts[s]]
    if summary.warnings:
        parts.append(f"{summary.warnings} with a warning")
    print("Done: " + (", ".join(parts) if parts else "no mp4 or m4v files found"))
    if summary.limited:
        print("Stopped at the limit, more files were left")
    return 1 if summary.counts[Status.FAILED] else 0


if __name__ == "__main__":
    sys.exit(main())
