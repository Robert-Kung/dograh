"""The design D9 silence budget of the LIVEKIT idle path, from the code's constants.

On the idle path the caller says nothing: the bot's last audio ends, pipecat's
output transport waits ``BOT_VAD_STOP_SECS`` before ``BotStoppedSpeakingFrame``
starts the idle clock, and after the LIVEKIT idle timeout the idle prompt asks
the LLM for a reply (which also arms bot_silence, 5.1 fix review R2). What
follows depends on what fails; each budget test adds the terms of its branch
to :func:`idle_path_silence` and asserts the total is within
:data:`SILENCE_BUDGET`.

Every term is read from the code, so changing a timeout re-checks the sums. A
workflow's ``run_configs`` and the ``SAFETYNET_MAX_SILENCE_SECONDS`` env can
still lengthen the path at run time; the sums use the defaults.
"""

import inspect

from pipecat.transports.base_output import BOT_VAD_STOP_SECS

from api.services.pipecat import livekit_safetynet as sn
from api.services.pipecat.livekit_failure_exits import (
    PLAYBACK_GAP_TIMEOUT_SECONDS,
    PLAYBACK_START_TIMEOUT_SECONDS,
)
from api.services.pipecat.livekit_idle_farewell import IDLE_END_DEADLINE_SECONDS
from api.services.pipecat.livekit_recorded_prompts import (
    INTERRUPTION_SETTLE_SECONDS,
    RECORDED_START_TIMEOUT_SECONDS,
)
from api.services.pipecat.run_pipeline import LIVEKIT_MAX_USER_IDLE_TIMEOUT_SECS
from api.services.pipecat.service_factory import (
    GEMINI_LLM_FIRST_CHUNK_TIMEOUT_SECS,
    GEMINI_TTS_STREAM_IDLE_TIMEOUT_SECS,
)

# design D9: TTS-unavailable continuous silence, provisional cap (1.4).
SILENCE_BUDGET = 20.0


def watchdog_poll_seconds() -> float:
    """How late bot_silence can fire after its deadline: the monitor's poll."""
    return (
        inspect.signature(sn.SafetynetWatchdog.__init__)
        .parameters["poll_seconds"]
        .default
    )


def idle_path_silence(*after_idle_prompt: float) -> float:
    """Silence from the bot's last audio to the exit, on the LIVEKIT idle turn.

    Args:
        *after_idle_prompt: The branch's terms after the idle prompt goes out
            (detection, poll delay, playback timeout).
    """
    return (
        LIVEKIT_MAX_USER_IDLE_TIMEOUT_SECS + BOT_VAD_STOP_SECS + sum(after_idle_prompt)
    )


def idle_hangup_silence() -> dict[str, float]:
    """Worst continuous silence on each branch of the idle hangup
    (idle-hangup-farewell design D5).

    The second idle waits for the bot to fall silent (bounded by the playback
    gap timeout, normally 0), queues the fixed goodbye and waits for it; once
    the end is decided the idle end deadline bounds the rest.
    """
    return {
        # up to the goodbye's first audio
        "played": idle_path_silence(
            PLAYBACK_GAP_TIMEOUT_SECONDS, PLAYBACK_START_TIMEOUT_SECONDS
        ),
        # from the goodbye's last audio to the end of the call
        "played_then_end": IDLE_END_DEADLINE_SECONDS,
        "start_timeout": idle_path_silence(
            PLAYBACK_GAP_TIMEOUT_SECONDS,
            PLAYBACK_START_TIMEOUT_SECONDS,
            IDLE_END_DEADLINE_SECONDS,
        ),
        # from the last audio that did go out
        "playback_stalled": PLAYBACK_GAP_TIMEOUT_SECONDS + IDLE_END_DEADLINE_SECONDS,
        # nothing queued, nothing waited for
        "tts_unavailable": idle_path_silence(IDLE_END_DEADLINE_SECONDS),
    }


def safetynet_prompt_silence() -> dict[str, float]:
    """Worst continuous silence up to the transfer prompt, or to the REFER's
    dial tone when it does not play, on the idle turn that bot_silence ends
    (livekit-silent-gaps design D6).
    """
    bot_silence = (sn.max_silence_seconds(), watchdog_poll_seconds())
    recording = (INTERRUPTION_SETTLE_SECONDS, RECORDED_START_TIMEOUT_SECONDS)
    return {
        # the spoken prompt never starts: straight to the REFER
        "spoken_start_timeout": idle_path_silence(
            *bot_silence, PLAYBACK_START_TIMEOUT_SECONDS
        ),
        # TTS already known to be down
        "recorded": idle_path_silence(*bot_silence, *recording),
        # TTS reports its error while the spoken prompt is awaited
        "spoken_error_then_recorded": idle_path_silence(
            *bot_silence, sn.LATE_TTS_ERROR_SECONDS, *recording
        ),
        # no bot_silence: the TTS stalls on the idle prompt's reply and says so
        "tts_stalled_then_recorded": idle_path_silence(
            GEMINI_LLM_FIRST_CHUNK_TIMEOUT_SECS,
            GEMINI_TTS_STREAM_IDLE_TIMEOUT_SECS,
            *recording,
        ),
    }
