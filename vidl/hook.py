from enum import Enum
from queue import Queue
from threading import Event

from .debug import Debug
from .item import Item
from .message import MediaMessage, Message, ProgressMessage


class DownloadCancelled(Exception):
    pass


class Hook:
    class State(Enum):
        PROGRESS = "Progress"
        MERGE = "Merger"
        MOVE = "MoveFiles"
        NORMALIZE = "FixupM3u8"
        METADATA = "Metadata"
        THUMBNAIL = "EmbedThumbnail"
        SUBTITLES = "EmbedSubtitle"
        ATOMS = "Atoms"
        COVER = "ChannelCover"

        @staticmethod
        def process(state: str) -> str:
            processes = {
                Hook.State.PROGRESS.value: "Progress",
                Hook.State.MERGE.value: "Merge",
                Hook.State.MOVE.value: "Move",
                Hook.State.NORMALIZE.value: "Normalize",
                Hook.State.METADATA.value: "Metadata",
                Hook.State.THUMBNAIL.value: "Thumbnail",
                Hook.State.SUBTITLES.value: "Subtitles",
                Hook.State.ATOMS.value: "Tags",
                Hook.State.COVER.value: "Cover",
            }
            return processes.get(state) or state

    class Status(Enum):
        DOWNLOADING = "downloading"
        STARTED = "started"
        FINISHED = "finished"

    def __init__(
        self, view_queue: Queue[Message], halt_event: Event, slot_index: int
    ) -> None:
        self.__view_queue = view_queue
        self.__halt_event: Event = halt_event
        self.__slot_index = slot_index

    def common(self, data: dict[str, object]):
        progress = Item.get_progress(data=data)
        if progress.status != self.Status.DOWNLOADING.value:
            Debug.print(
                self.__slot_index,
                f"HOOK --> {progress.process}: {progress.status}",
            )
        self.__view_queue.put(
            ProgressMessage(
                index=self.__slot_index,
                provider=Message.Provider.HOOK,
                progress=progress,
            )
        )
        self.__view_queue.put(
            MediaMessage(
                index=self.__slot_index,
                provider=Message.Provider.HOOK,
                media=Item.get_media(info=Item.get_dct(data, "info_dict")),
            )
        )

        if self.__halt_event.is_set():
            raise DownloadCancelled("Download cancelled due to halt")
