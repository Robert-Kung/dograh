"""The caller's end of a LIVEKIT call, for tests that care what was *heard*.

``PlayoutTransport`` pairs a mock input with the real ``LiveKitOutputTransport``
— its media sender, and the source queue it clears on an interruption — around
a stand-in for the rtc client. ``PlayoutSource`` models ``rtc.AudioSource``: a
queue of up to one second that drains in real time, so audio is heard up to a
second after the transport handed it over, and ``clear_queue`` takes back what
has not been heard yet. That second is what design D7's drain wait is for.
"""

import asyncio
import time

from pipecat.tests.mock_transport import MockInputTransport
from pipecat.transports.base_transport import BaseTransport
from pipecat.transports.livekit.transport import LiveKitOutputTransport, LiveKitParams

RATE = 16000
SOURCE_QUEUE_SECONDS = 1.0


class PlayoutSource:
    """What an ``rtc.AudioSource`` plays to the caller, and when."""

    def __init__(self):
        self._queued: list[tuple[float, bytes]] = []  # start time, audio
        self._ends = 0.0

    async def capture_frame(self, frame) -> None:
        data = bytes(frame.data)
        start = max(time.monotonic(), self._ends)
        self._queued.append((start, data))
        self._ends = start + len(data) / 2 / RATE
        ahead = self._ends - SOURCE_QUEUE_SECONDS - time.monotonic()
        if ahead > 0:
            await asyncio.sleep(ahead)

    def clear_queue(self) -> None:
        now = time.monotonic()
        self._queued = [(at, self._until(at, data, now)) for at, data in self._queued]
        self._ends = min(self._ends, now)

    @staticmethod
    def _until(at: float, data: bytes, when: float) -> bytes:
        return data[: 2 * max(0, int((when - at) * RATE))]

    def heard(self, until: float | None = None) -> bytes:
        """The audio the caller has heard by ``until`` (default: now)."""
        until = time.monotonic() if until is None else until
        return b"".join(self._until(at, data, until) for at, data in self._queued)


class _PlayoutClient:
    """The parts of ``LiveKitTransportClient`` an output transport uses."""

    def __init__(self):
        self._audio_source = PlayoutSource()

    async def setup(self, setup):
        pass

    async def cleanup(self):
        pass

    async def start(self, frame):
        pass

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def send_data(self, data, participant_id=None):
        pass

    async def publish_audio(self, audio_frame) -> bool:
        await self._audio_source.capture_frame(audio_frame)
        return True


class PlayoutTransport(BaseTransport):
    def __init__(self):
        super().__init__()
        params = LiveKitParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            audio_in_sample_rate=RATE,
            audio_out_sample_rate=RATE,
            audio_out_end_silence_secs=0,
        )
        client = _PlayoutClient()
        self.source = client._audio_source
        self._input = MockInputTransport(params)
        self._output = LiveKitOutputTransport(self, client, params)

    def input(self):
        return self._input

    def output(self):
        return self._output
