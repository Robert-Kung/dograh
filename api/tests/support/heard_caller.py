"""A caller who is only heard: audio and transcripts, never turn boundaries.

:class:`HeardCaller` stands where the STT does. It passes the caller's audio on
and pushes the transcripts a test scripts, so the turn starts and stops are the
production strategies' own decisions. :class:`LoudnessVAD` replaces only the
Silero model behind the real VAD state machine: any loud sound is a voice,
which is what a cough or a television is to the model.
"""

import asyncio

import numpy as np
from pipecat.audio.vad.vad_analyzer import VADAnalyzer
from pipecat.frames.frames import (
    Frame,
    InputAudioRawFrame,
    InterimTranscriptionFrame,
    TranscriptionFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.utils.time import time_now_iso8601

RATE = 16000
CHUNK_SECONDS = 0.02
_SAMPLES = int(RATE * CHUNK_SECONDS)
_LOUD = np.full(_SAMPLES, 12000, np.int16).tobytes()
_QUIET = bytes(2 * _SAMPLES)


class LoudnessVAD(VADAnalyzer):
    def num_frames_required(self) -> int:
        return _SAMPLES

    def voice_confidence(self, buffer: bytes) -> float:
        return float(np.abs(np.frombuffer(buffer, np.int16)).max() > 1000)


class HeardCaller(FrameProcessor):
    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)

    async def _audio(self, chunk: bytes, seconds: float) -> None:
        for _ in range(round(seconds / CHUNK_SECONDS)):
            await self.push_frame(InputAudioRawFrame(chunk, RATE, 1))
            await asyncio.sleep(CHUNK_SECONDS)

    async def noise(self, seconds: float = 0.4) -> None:
        """A sound loud enough for VAD, and the quiet after it. No text."""
        await self._audio(_LOUD, seconds)
        await self._audio(_QUIET, 0.3)

    async def interim(self, text: str) -> None:
        await self.push_frame(
            InterimTranscriptionFrame(text, "caller", time_now_iso8601())
        )

    async def final(self, text: str) -> None:
        await self.push_frame(
            TranscriptionFrame(text, "caller", time_now_iso8601(), finalized=True)
        )

    async def quiet_words(self, text: str) -> None:
        """A short sentence VAD misses: the interim and the final arrive in
        the same instant."""
        await self.interim(text)
        await self.final(text)
