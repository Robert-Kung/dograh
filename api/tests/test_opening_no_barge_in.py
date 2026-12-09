"""The opening plays out whole: the caller is not heard until it has played
(opening-no-barge-in).

Pipeline-level on purpose: the real engine, the real ``LLMContextAggregatorPair``
with the production user mute strategies (``run_pipeline.py``: mute until the
first bot speech completes, function calls, ``engine.should_mute_user``), the
real safetynet watchdog and LLM gates, a mock LLM and a mock TTS that plays at
audio speed (``api/tests/support/idle_pipeline.py``). The opening runs through
the real ``event_handlers.maybe_trigger_initial_response`` with the real
recording consent gate (the helpers of ``test_opening_order_pipeline``); what
the caller heard is read at the output transport.

The cause (design Context): with a recording notice the notice is the first
bot speech, so ``MuteUntilFirstBotComplete`` lets the caller through once it
stopped; a start node that allows interruption does not mute either, so the
opening that follows could be talked over.
"""

import asyncio
import types
from unittest.mock import AsyncMock

import pytest
from loguru import logger
from pipecat.audio.dtmf.types import KeypadEntry
from pipecat.frames.frames import ErrorFrame, InputDTMFFrame, InterruptionFrame
from pipecat.observers.base_observer import BaseObserver
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.stt_service import STTService

from api.services.pipecat import closed_greeting as cg
from api.services.pipecat import event_handlers
from api.services.pipecat import livekit_safetynet as sn
from api.services.pipecat.livekit_safetynet import LiveKitFailureExits
from api.services.workflow.pipecat_engine import (
    OPENING_LOCK_BACKSTOP_SECONDS,
    OPENING_PLAY_LIMIT_SECONDS,
)
from api.tests.support.idle_pipeline import (
    ScriptedTTS,
    build_idle_call,
    other_mode_run,
    scripted_llm,
    seen,
)
from api.tests.test_opening_order_pipeline import (  # noqa: F401 - fixtures
    CLOSED,
    NOTICE,
    NOTICE_MS,
    TRANSFER_TOOL,
    _bytes,
    _hang_up,
    _no_db,
    _run,
    _wire,
    _workflow,
    consent_records,
    events,
    exits,
    notice_set,
)
from pipecat.tests import MockTTSService

pytestmark = pytest.mark.usefixtures(
    "reset_safetynet_latch", "no_leaked_background_tasks"
)

# No greeting word, so it is spoken as written after the notice's 您好.
GREETING = "我是 AI 智慧客服，請問今天有什麼需要？"
GREETING_MS = 1500
CALLER = "我要查帳單"
REPLY = "好的，請問您的帳號是？"
REPLY_2 = "了解，我幫您查詢。"
REPLY_MS = 1500

_FIRST_FRAME = 640  # see test_opening_order_pipeline


def _played_out(segment: int, ms: int) -> bool:
    return _bytes(ms) - _FIRST_FRAME <= segment <= _bytes(ms)


class _TTS(ScriptedTTS):
    """Every text through the scripted path. The notice is NOTICE_MS long and
    plays as ``notice_mode`` says; the greeting is GREETING_MS long, plays as
    ``greeting_mode`` says (``play``, ``hang``, ``error``: see ScriptedTTS) and
    starts ``greeting_delay`` after it is taken up (the TTS pauses until the
    speech ahead has stopped, so the delay is a gap between the two); the AI's
    replies are REPLY_MS long; anything else 300 ms."""

    def __init__(
        self,
        *,
        greeting_delay: float = 0.0,
        greeting_mode: str = "play",
        notice_mode: str = "play",
    ):
        super().__init__(marker="")
        self.greeting_delay = greeting_delay
        self.greeting_mode = greeting_mode
        self.notice_mode = notice_mode

    async def run_tts(self, text: str, context_id: str):
        greeting = text == GREETING
        self.duration_ms = {NOTICE: NOTICE_MS, GREETING: GREETING_MS}.get(
            text, REPLY_MS if text in (REPLY, REPLY_2) else 300
        )
        self.mode = {NOTICE: self.notice_mode, GREETING: self.greeting_mode}.get(
            text, "play"
        )
        self.first_audio_delay = self.greeting_delay if greeting else 0.0
        async for frame in super().run_tts(text, context_id):
            yield frame


class _Interruptions(BaseObserver):
    """Interruptions that reached the TTS."""

    def __init__(self, tts, **kwargs):
        super().__init__(**kwargs)
        self._tts = tts
        self.count = 0
        self._seen: set[int] = set()

    async def on_push_frame(self, data) -> None:
        frame = data.frame
        if (
            isinstance(frame, InterruptionFrame)
            and data.destination is self._tts
            and frame.id not in self._seen
        ):
            self._seen.add(frame.id)
            self.count += 1


async def _call(*, tts=None, press0_config=None, **start):
    start.setdefault("greeting_type", "text")
    start.setdefault("greeting", GREETING)
    call = await build_idle_call(
        _workflow(**start),
        scripted_llm(REPLY, REPLY_2),
        tts=tts or _TTS(),
        idle_timeout=30.0,
        function_call_mute=True,
        press0_config=press0_config,
    )
    call.interruptions = _Interruptions(call.tts)
    call.task.add_observer(call.interruptions)
    return call


def _caller_reached_the_llm(call) -> bool:
    return any(
        m.get("role") == "user" and CALLER in str(m.get("content"))
        for m in call.engine.context.messages
    )


def _assert_opening_played_out_unheard(call, recording, opening_index: int):
    segments = recording.segments_before_end()
    heard = {
        "segments": segments,
        "interruptions": call.interruptions.count,
        "spoken": call.tts.received_texts,
        "caller_reached_llm": _caller_reached_the_llm(call),
    }
    assert len(segments) > opening_index, heard
    assert _played_out(segments[opening_index], GREETING_MS), heard
    assert call.interruptions.count == 0, heard
    assert REPLY not in call.tts.received_texts, heard
    assert not heard["caller_reached_llm"], heard


# ── 1.2 the opening after the notice (AC1, AC2) ───────────────────────────


async def test_caller_speaking_as_the_opening_starts_does_not_cut_it(
    monkeypatch, notice_set, consent_records, exits, events
):
    """AC1 (a): red before opening-no-barge-in (the opening was interrupted and
    the caller's words went to the AI)."""
    call = await _call()
    connect = _wire(monkeypatch, call)

    async def script(call):
        await connect()
        await seen(call, "bot_started", 2)  # the opening started
        await asyncio.sleep(0.3)
        await call.caller.says(CALLER)
        await seen(call, "bot_stopped", 2)
        await asyncio.sleep(0.8)  # room for an AI reply, if one comes
        await _hang_up(call)

    recording = await _run(call, script)

    assert call.tts.received_texts[:2] == [NOTICE, GREETING]
    _assert_opening_played_out_unheard(call, recording, 1)


async def test_caller_speaking_between_notice_and_opening_is_not_heard(
    monkeypatch, notice_set, consent_records, exits, events
):
    """AC2 (b): the gap after the notice stopped and before the opening's first
    audio (longer than the caller's words and the turn decision)."""
    call = await _call(tts=_TTS(greeting_delay=0.8))
    connect = _wire(monkeypatch, call)

    async def script(call):
        await connect()
        await seen(call, "bot_stopped", 1)  # the notice stopped
        await asyncio.sleep(0.05)
        assert len(call.recording.times("bot_started")) == 1  # still the gap
        await call.caller.says(CALLER)
        await seen(call, "bot_stopped", 2)
        await asyncio.sleep(0.8)
        await _hang_up(call)

    recording = await _run(call, script)

    assert call.tts.received_texts[:2] == [NOTICE, GREETING]
    _assert_opening_played_out_unheard(call, recording, 1)


# ── fixtures for the release paths ────────────────────────────────────────


@pytest.fixture
def lock_log():
    """The engine's opening-lock log lines."""
    lines: list[str] = []
    sink = logger.add(
        lambda m: lines.append(m.record["message"]),
        level="INFO",
        filter=lambda r: r["message"].startswith("opening lock"),
    )
    yield lines
    logger.remove(sink)


def _released(lock_log) -> list[str]:
    return [
        line.split("(", 1)[1].split(")", 1)[0]
        for line in lock_log
        if line.startswith("opening lock released")
    ]


@pytest.fixture
def no_watchdog(monkeypatch):
    """A LIVEKIT call without the safetynet watchdog: nothing transfers, so
    no transfer releases the lock in the release path's stead."""
    monkeypatch.setattr(LiveKitFailureExits, "install_watchdog", AsyncMock())
    monkeypatch.setattr(
        "api.db.db_client.get_workflow_run_by_id", AsyncMock(return_value=None)
    )


def _capture_handlers(monkeypatch) -> dict:
    """The run's real event handlers, as ``register_event_handlers`` registers
    them on the (fake) task ``_wire`` passes it."""
    handlers: dict = {}
    real = event_handlers.register_event_handlers

    def capturing(task, *args, **kwargs):
        register = task.event_handler

        def event_handler(name):
            decorate = register(name)

            def keep(fn):
                handlers[name] = fn
                return decorate(fn)

            return keep

        task.event_handler = event_handler
        return real(task, *args, **kwargs)

    monkeypatch.setattr(event_handlers, "register_event_handlers", capturing)
    return handlers


def _wire_errors(monkeypatch, call, **kwargs):
    """``_wire``, with the production ``on_pipeline_error`` on the real task
    (``PipelineWorker`` calls it for every ``ErrorFrame`` reaching it)."""
    handlers = _capture_handlers(monkeypatch)
    connect = _wire(monkeypatch, call, **kwargs)
    call.errors = []

    @call.task.event_handler("on_pipeline_error")
    async def on_pipeline_error(task, frame):
        await handlers["on_pipeline_error"](task, frame)
        call.errors.append((frame, call.engine.opening_lock_armed))

    return connect


async def _until(predicate, timeout: float = 5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.01)


# ── AC3 the lock goes once the opening played ─────────────────────────────


async def test_after_the_opening_the_caller_interrupts_as_the_node_allows(
    monkeypatch, notice_set, consent_records, exits, events, lock_log
):
    call = await _call()
    connect = _wire(monkeypatch, call)

    async def script(call):
        await connect()
        await seen(call, "bot_stopped", 2)  # the opening played
        await call.caller.says(CALLER)
        await seen(call, "bot_started", 3)  # the AI's reply
        await asyncio.sleep(0.3)
        await call.caller.says("等一下")
        await seen(call, "bot_stopped", 4)
        await asyncio.sleep(0.3)
        await _hang_up(call)

    recording = await _run(call, script)

    segments = recording.segments_before_end()
    assert _played_out(segments[1], GREETING_MS), segments
    assert not _played_out(segments[2], REPLY_MS), segments  # cut short
    # Each caller turn starts with an interruption; the second cut the reply.
    assert call.interruptions.count == 2
    assert call.tts.received_texts[:4] == [NOTICE, GREETING, REPLY, REPLY_2]
    assert _caller_reached_the_llm(call)
    assert _released(lock_log) == ["played"]


# ── AC5 errors, deadlines, exceptions ─────────────────────────────────────


async def test_a_tts_error_during_the_opening_releases_the_lock_at_once(
    monkeypatch, notice_set, consent_records, exits, events, no_watchdog, lock_log
):
    """Without the safetynet watchdog (a transfer would release the lock in
    the error's stead) the handler goes on to end the call, which releases
    it too — so the release reason tells the two apart."""
    call = await _call(tts=_TTS(greeting_mode="error"))
    connect = _wire_errors(monkeypatch, call)

    async def script(call):
        await connect()
        await _until(lambda: call.errors)
        await asyncio.sleep(0.2)
        if not call.recording.ended:
            await _hang_up(call)

    await _run(call, script)

    ((frame, armed_after),) = call.errors
    assert frame.fatal is False and frame.processor is call.tts
    assert armed_after is False
    assert _released(lock_log) == ["error"]  # before the call's end


class _STT(STTService):
    async def run_stt(self, audio):
        yield None


async def test_an_stt_error_during_the_opening_keeps_the_lock(
    monkeypatch, notice_set, consent_records, exits, events, lock_log
):
    """With the watchdog (it transfers only after repeated STT errors), as in
    production: the handler returns early for a non-fatal error."""
    call = await _call()
    connect = _wire_errors(monkeypatch, call)

    async def script(call):
        await connect()
        await seen(call, "bot_started", 2)
        await call.caller.push_frame(
            ErrorFrame("stt reconnecting", processor=_STT()), FrameDirection.UPSTREAM
        )
        await _until(lambda: call.errors)
        await asyncio.sleep(0.1)
        await call.caller.says(CALLER)
        await seen(call, "bot_stopped", 2)
        await asyncio.sleep(0.8)
        await _hang_up(call)

    recording = await _run(call, script)

    ((frame, armed_after),) = call.errors
    assert armed_after is True
    _assert_opening_played_out_unheard(call, recording, 1)
    assert _released(lock_log) == ["played"]


def _fake_clock(call) -> list:
    now = [1000.0]
    call.engine._opening_clock = lambda: now[0]
    return now


async def test_an_opening_that_never_reports_playing_is_released_after_the_limit(
    monkeypatch, notice_set, consent_records, exits, events, no_watchdog, lock_log
):
    call = await _call(tts=_TTS(greeting_mode="hang"))
    now = _fake_clock(call)
    connect = _wire(monkeypatch, call)

    async def script(call):
        await connect()
        await seen(call, "bot_stopped", 1)  # the notice: the opening's turn
        await asyncio.sleep(0.2)
        now[0] += OPENING_PLAY_LIMIT_SECONDS - 0.5
        await call.caller.says("喂")
        await asyncio.sleep(0.3)
        assert not _caller_reached_the_llm(call)
        now[0] += 0.5
        await call.caller.says(CALLER)
        await _until(lambda: _caller_reached_the_llm(call), timeout=2.0)
        await _hang_up(call)

    await _run(call, script)

    assert _released(lock_log) == ["limit"]


async def test_speech_ahead_that_never_stops_is_released_by_the_backstop(
    monkeypatch, notice_set, consent_records, exits, events, no_watchdog, lock_log
):
    call = await _call(tts=_TTS(notice_mode="hang"))
    now = _fake_clock(call)
    connect = _wire(monkeypatch, call)

    async def script(call):
        await connect()
        await _until(lambda: call.engine._opening_speech_ahead == 1)
        now[0] += OPENING_LOCK_BACKSTOP_SECONDS - 0.5
        await call.caller.makes_a_sound()
        await asyncio.sleep(0.1)
        assert call.engine.opening_lock_armed
        now[0] += 0.5
        await call.caller.makes_a_sound()
        await _until(lambda: not call.engine.opening_lock_armed, timeout=2.0)
        await _hang_up(call)

    await _run(call, script)

    assert _released(lock_log) == ["backstop"]


async def test_an_exception_after_arming_releases_the_lock(
    monkeypatch, notice_set, consent_records, exits, events, lock_log
):
    call = await _call()
    connect = _wire(monkeypatch, call)

    async def broken_set_node(*args, **kwargs):
        raise RuntimeError("set_node failed")

    monkeypatch.setattr(call.engine, "set_node", broken_set_node)

    async def script(call):
        with pytest.raises(RuntimeError):
            await connect()
        await _hang_up(call)

    await _run(call, script)

    assert call.engine.opening_lock_armed is False
    assert _released(lock_log) == ["exception"]


async def test_not_armed_when_0_was_pressed_during_the_ringer(
    monkeypatch, notice_set, consent_records, exits, events, lock_log
):
    call = await _call()
    call.engine._transfer_attempts = 1
    connect = _wire(monkeypatch, call)

    async def script(call):
        await connect()
        await asyncio.sleep(0.1)
        await _hang_up(call)

    await _run(call, script)

    assert lock_log == ["opening lock not armed: transfer_attempted"]


# ── closed hours: 「預設句後接原本開場」 and the closed text ─────────────────


async def test_closed_default_sentence_played_keeps_the_lock_until_the_opening_played(
    monkeypatch, notice_set, consent_records, exits, events, lock_log
):
    call = await _call()
    connect = _wire(monkeypatch, call, closed=True)

    async def script(call):
        await connect()
        await seen(call, "bot_started", 3)  # the opening started
        await asyncio.sleep(0.3)
        await call.caller.says(CALLER)
        await seen(call, "bot_stopped", 3)
        await asyncio.sleep(0.8)
        await _hang_up(call)

    recording = await _run(call, script)

    assert call.tts.received_texts[:3] == [NOTICE, cg.DEFAULT_CLOSED_GREETING, GREETING]
    assert call.engine._opening_speech_ahead == 2
    _assert_opening_played_out_unheard(call, recording, 2)
    assert _released(lock_log) == ["played"]


def _first_try(result):
    """``speak_and_wait`` whose first call ends as ``result`` (an exception is
    raised) without speaking; later calls report the sentence played."""
    calls = []

    async def speak_and_wait(*args, **kwargs):
        calls.append(result)
        if len(calls) > 1:
            return cg._Played.PLAYED
        if isinstance(result, Exception):
            raise result
        return result

    return speak_and_wait


@pytest.mark.parametrize(
    "result",
    [
        cg._Played.NOTICE_UNCONFIRMED,
        cg._Played.START_TIMEOUT,
        cg._Played.PLAYBACK_STALLED,
        cg._Played.TTS_UNAVAILABLE,
        RuntimeError("speak failed"),
    ],
    ids=["notice-unconfirmed", "start-timeout", "stalled", "tts-unavailable", "raises"],
)
async def test_closed_default_sentence_unconfirmed_releases_before_the_opening(
    monkeypatch, notice_set, consent_records, exits, events, lock_log, result
):
    """Released before the opening is queued: the opening is interruptible as
    it was before opening-no-barge-in (rather early than a longer mute)."""
    call = await _call()
    monkeypatch.setattr(cg, "speak_and_wait", _first_try(result))
    queue_node_opening = call.engine.queue_node_opening
    armed_at_queueing = []

    async def recording_queue(**kwargs):
        armed_at_queueing.append(call.engine.opening_lock_armed)
        return await queue_node_opening(**kwargs)

    monkeypatch.setattr(call.engine, "queue_node_opening", recording_queue)
    connect = _wire(monkeypatch, call, closed=True)

    async def script(call):
        await connect()
        await seen(call, "bot_started", 2)  # the opening (no sentence spoken)
        await asyncio.sleep(0.3)
        await call.caller.says(CALLER)
        await _until(lambda: _caller_reached_the_llm(call), timeout=3.0)
        await _hang_up(call)

    await _run(call, script)

    assert armed_at_queueing == [False]
    assert call.interruptions.count == 1
    assert _released(lock_log) == ["closed_unconfirmed"]


@pytest.mark.parametrize("action", ["answer", "hangup"])
async def test_a_closed_text_replacing_the_opening_releases_the_lock(
    monkeypatch, notice_set, consent_records, exits, events, lock_log, action
):
    call = await _call(closed_greeting=CLOSED, closed_action=action)
    connect = _wire(monkeypatch, call, closed=True)

    async def script(call):
        await connect()
        await seen(call, "bot_stopped", 2)
        await asyncio.sleep(0.3)
        if not call.recording.ended:
            await _hang_up(call)

    await _run(call, script)

    assert call.tts.received_texts[:2] == [NOTICE, CLOSED]
    assert _released(lock_log)[:1] == ["closed_text"]


# ── AC4 pressing 0 ────────────────────────────────────────────────────────

PRESS0 = dict(TRANSFER_TOOL, schedule=None)
# The output may already be writing the frame in hand when the interruption
# lands: a few 20 ms frames.
_TAIL = 4 * 640


def _recorded_greeting(call):
    """A recorded greeting (no notice is played before one)."""
    audio = MockTTSService.create_mock_audio(GREETING_MS)

    async def fetch(recording_pk):
        return types.SimpleNamespace(audio=audio, transcript=GREETING)

    call.engine.set_fetch_recording_audio(fetch)
    call.engine.set_transport_output(call.transport.output())
    call.engine.set_audio_config(types.SimpleNamespace(pipeline_sample_rate=16000))


def _audio_after(recording, at: float) -> int:
    """Bytes the caller heard after ``at`` until the bot next stopped."""
    total = 0
    for kind, when, *detail in recording.events:
        if when < at:
            continue
        if kind == "bot_stopped":
            break
        if kind == "audio":
            total += detail[0]
    return total


async def _press_0(call):
    call.recording.add("pressed_0")
    await call.caller.push_frame(InputDTMFFrame(button=KeypadEntry.ZERO))


def _press_0_during_the_opening(opening_index: int):
    async def script(call, connect):
        await connect()
        await seen(call, "bot_started", opening_index + 1)
        await asyncio.sleep(0.3)
        await _press_0(call)
        await asyncio.sleep(1.0)
        if not call.recording.ended:
            await _hang_up(call)

    return script


@pytest.mark.parametrize(
    ("case", "start"),
    [
        ("notice-interruptible", {}),
        ("no-notice", {}),
        ("recorded-greeting", {"greeting_type": "audio", "greeting_recording_id": "7"}),
        ("not-interruptible", {"allow_interrupt": False}),
    ],
    ids=["notice-interruptible", "no-notice", "recorded-greeting", "not-interruptible"],
)
async def test_pressing_0_during_the_opening_stops_it_and_transfers(
    monkeypatch, notice_set, consent_records, exits, events, lock_log, case, start
):
    if case == "no-notice":
        monkeypatch.delenv("RECORD_CONSENT_NOTICE_TEXT", raising=False)
    interruptible = start.pop("allow_interrupt", True)
    call = await _call(press0_config=PRESS0, **start)
    call.engine.workflow.nodes["start"].allow_interrupt = interruptible
    if start.get("greeting_type") == "audio":
        _recorded_greeting(call)
    connect = _wire(monkeypatch, call)
    opening_index = 1 if case in ("notice-interruptible", "not-interruptible") else 0

    recording = await _run(
        call, lambda c: _press_0_during_the_opening(opening_index)(c, connect)
    )

    assert len(exits.refers) == 1  # pressing 0 transferred
    (pressed_at,) = recording.times("pressed_0")
    heard = _audio_after(recording, pressed_at)
    assert heard <= _TAIL, (heard, recording.segments_before_end())
    assert _released(lock_log) == ["transfer, interrupt=True"]


async def test_pressing_0_during_the_notice_lets_the_notice_play_out(
    monkeypatch, notice_set, consent_records, exits, events, lock_log
):
    """Before the opening's turn the speech ahead plays by its own rules: no
    interruption is forced (R-CM)."""
    call = await _call(press0_config=PRESS0)
    connect = _wire(monkeypatch, call)

    async def script(call):
        await connect()
        await seen(call, "bot_started", 1)  # the notice
        await asyncio.sleep(0.2)
        await _press_0(call)
        await asyncio.sleep(2.5)
        if not call.recording.ended:
            await _hang_up(call)

    recording = await _run(call, script)

    assert len(exits.refers) == 1
    segments = recording.segments_before_end()
    assert _played_out(segments[0], NOTICE_MS), segments
    assert _released(lock_log) == ["transfer, interrupt=False"]
    # The opening, already queued behind the notice, plays out after it (the
    # fake REFER succeeds without the caller leaving the room).
    assert call.tts.received_texts[:2] == [NOTICE, GREETING]
    assert _played_out(segments[1], GREETING_MS), segments


async def test_pressing_0_during_the_delayed_start_does_not_interrupt(
    monkeypatch, consent_records, exits, events, lock_log
):
    """No notice, the start node waits before speaking: the opening is not
    queued yet when 0 is pressed."""
    monkeypatch.delenv("RECORD_CONSENT_NOTICE_TEXT", raising=False)
    call = await _call(
        press0_config=PRESS0, delayed_start=True, delayed_start_duration=0.5
    )
    connect = _wire(monkeypatch, call)

    async def script(call):
        connecting = asyncio.ensure_future(connect())
        await asyncio.sleep(0.2)
        assert call.engine._opening_speech_ahead is None
        await _press_0(call)
        await connecting
        await asyncio.sleep(2.5)
        if not call.recording.ended:
            await _hang_up(call)

    recording = await _run(call, script)

    assert len(exits.refers) == 1
    assert _released(lock_log) == ["transfer, interrupt=False"]
    # The REFER succeeded and the call ended before the opening was heard.
    assert recording.ended
    assert recording.segments_before_end() == []


async def test_a_safetynet_transfer_stops_the_opening_and_its_prompt_plays_out(
    monkeypatch, notice_set, consent_records, exits, events, lock_log
):
    call = await _call()
    connect = _wire(monkeypatch, call)

    async def script(call):
        await connect()
        await seen(call, "bot_started", 2)  # the opening
        await asyncio.sleep(0.3)
        call.recording.add("llm_failed")
        await call.caller.push_frame(
            ErrorFrame("llm failed", processor=call.llm), FrameDirection.UPSTREAM
        )
        await _until(lambda: exits.refers, timeout=8.0)
        await asyncio.sleep(0.3)
        if not call.recording.ended:
            await _hang_up(call)

    recording = await _run(call, script)

    assert exits.refers  # the safetynet transferred
    (failed_at,) = recording.times("llm_failed")
    assert _audio_after(recording, failed_at) <= _TAIL
    assert sn._ANNOUNCE_MESSAGE in call.tts.received_texts
    segments = recording.segments_before_end()
    announce = call.tts.received_texts.index(sn._ANNOUNCE_MESSAGE)
    assert _played_out(segments[announce], 300), segments
    assert _released(lock_log) == ["transfer, interrupt=True"]


# ── AC6 nothing else is locked ────────────────────────────────────────────


async def test_a_start_node_without_a_greeting_never_arms(
    monkeypatch, notice_set, consent_records, exits, events, lock_log
):
    call = await _call(greeting=None)
    connect = _wire(monkeypatch, call)

    async def script(call):
        await connect()
        await seen(call, "bot_stopped", 2)  # the notice, the AI's first sentence
        await asyncio.sleep(0.2)
        await _hang_up(call)

    await _run(call, script)

    assert call.tts.received_texts[:2] == [NOTICE, REPLY]
    assert lock_log == []


async def test_a_greeting_rendering_empty_releases_before_the_ai_first_sentence(
    monkeypatch, notice_set, consent_records, exits, events, lock_log
):
    """The AI's first sentence is interruptible, as before."""
    call = await _call(greeting="{{caller_name}}")
    connect = _wire(monkeypatch, call)

    async def script(call):
        await connect()
        await seen(call, "bot_started", 2)  # the AI's first sentence
        await asyncio.sleep(0.3)
        await call.caller.says(CALLER)
        await _until(lambda: _caller_reached_the_llm(call), timeout=3.0)
        await asyncio.sleep(0.2)
        await _hang_up(call)

    recording = await _run(call, script)

    assert call.tts.received_texts[:2] == [NOTICE, REPLY]
    assert not _played_out(recording.segments_before_end()[1], REPLY_MS)
    assert _released(lock_log) == ["no_greeting"]


async def test_a_recording_that_fails_to_fetch_releases_before_the_ai_first_sentence(
    monkeypatch, notice_set, consent_records, exits, events, lock_log
):
    call = await _call(greeting_type="audio", greeting_recording_id="7")
    call.engine.set_fetch_recording_audio(AsyncMock(return_value=None))
    call.engine.set_transport_output(call.transport.output())
    connect = _wire(monkeypatch, call)

    async def script(call):
        await connect()
        await seen(call, "bot_stopped", 1)
        await asyncio.sleep(0.2)
        await _hang_up(call)

    await _run(call, script)

    assert call.tts.received_texts[:1] == [REPLY]  # no notice before a recording
    assert _released(lock_log) == ["no_greeting"]


async def test_a_realtime_call_never_arms(
    monkeypatch, notice_set, consent_records, exits, events, lock_log
):
    call = await build_idle_call(
        _workflow(greeting_type="text", greeting=GREETING),
        scripted_llm(REPLY),
        tts=_TTS(),
        idle_timeout=30.0,
        is_realtime=True,
    )
    connect = _wire(monkeypatch, call)

    async def script(call):
        await connect()
        await asyncio.sleep(0.3)
        await _hang_up(call)

    await _run(call, script)

    assert call.engine._opening_lock == "unused"
    assert lock_log == []


async def test_an_opening_after_a_node_transition_leaves_the_lock_alone(lock_log):
    """Only the call's opening passes ``opening_speech_ahead``; a node entered
    later queues its greeting as before and neither ends nor sets the lock."""
    call = await _call()
    call.engine.arm_opening_lock()
    await call.engine.queue_node_opening(node_id="start", previous_node_id="agent")
    await call.engine.queue_node_opening(
        node_id="agent", previous_node_id="start", generate_if_no_greeting=True
    )

    assert call.engine.opening_lock_armed
    assert call.engine._opening_speech_ahead is None
    assert _released(lock_log) == []


async def test_a_web_test_call_locks_the_opening_too(
    monkeypatch, notice_set, consent_records, exits, events, lock_log
):
    """A non-LIVEKIT voice call: no notice, no closed hours, no watchdog. The
    opening is the first bot speech here, so it was not interruptible before
    either; this pins that the lock arms and ends on the same path."""
    call = await build_idle_call(
        _workflow(greeting_type="text", greeting=GREETING),
        scripted_llm(REPLY, REPLY_2),
        workflow_run=other_mode_run(),
        tts=_TTS(),
        idle_timeout=30.0,
        function_call_mute=True,
    )
    call.interruptions = _Interruptions(call.tts)
    call.task.add_observer(call.interruptions)
    connect = _wire(monkeypatch, call, livekit=False)

    async def script(call):
        await connect()
        await seen(call, "bot_started", 1)
        await asyncio.sleep(0.3)
        await call.caller.says(CALLER)
        await seen(call, "bot_stopped", 1)
        await asyncio.sleep(0.8)
        await _hang_up(call)

    recording = await _run(call, script)

    assert call.tts.received_texts[:1] == [GREETING]
    _assert_opening_played_out_unheard(call, recording, 0)
    assert call.engine._opening_speech_ahead == 0
    assert _released(lock_log) == ["played"]
