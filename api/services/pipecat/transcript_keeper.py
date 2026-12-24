"""Final transcripts survive the interruption their own turn starts (livekit-silent-gaps D9).

A quiet caller whose speech VAD misses starts the turn with the first interim
transcript. Starting a turn broadcasts an interruption, and the user aggregator
empties its own queue on the way: the final transcript of a short sentence,
which arrives in the same instant, was thrown away with it. The turn then ended
without text and nobody answered (measured on run 336, evidence/1.1.md).

Placed directly after the STT, this hands finals on as frames an interruption
does not clear. They are still ``TranscriptionFrame``s: mute strategies, turn
strategies and the aggregator treat them as before. Interims may be lost.
"""

import dataclasses
from dataclasses import dataclass

from pipecat.frames.frames import Frame, TranscriptionFrame, UninterruptibleFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor


@dataclass
class KeptTranscriptionFrame(TranscriptionFrame, UninterruptibleFrame):
    """A final transcript that stays in the queues when the bot is interrupted."""


def _kept(frame: TranscriptionFrame) -> KeptTranscriptionFrame:
    fields = dataclasses.fields(frame)
    kept = KeptTranscriptionFrame(
        **{f.name: getattr(frame, f.name) for f in fields if f.init}
    )
    # The id too: it is the same transcript, and observers that count a frame
    # once per id would otherwise report it twice.
    for f in fields:
        if not f.init:
            setattr(kept, f.name, getattr(frame, f.name))
    return kept


class TranscriptKeeper(FrameProcessor):
    """Direct mode: converts as the STT pushes, with no queue of its own for an
    interruption to clear."""

    def __init__(self, **kwargs):
        super().__init__(enable_direct_mode=True, **kwargs)

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, TranscriptionFrame):
            frame = _kept(frame)
        await self.push_frame(frame, direction)
