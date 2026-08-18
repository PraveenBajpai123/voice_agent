"""
bot.py — Pipecat voice pipeline for the Eyenetra voice agent (Part 2).

Replaces agent.py's hand-rolled while-loop with a real-time speech pipeline:

    Customer speaks
          v
    WebRTC transport (in)   SmallWebRTC — see transport note in bot() below
          v
    SarvamSTTService        saarika:v2.5, hi-IN
          v
    LLMContextAggregator (user)
          v
    GoogleLLMService         gemini-2.0-flash + the same 6 tools as Part 1
          v  ^
          '--'-- execute_tool() -> catalogue.py   (unchanged from Part 1)
          v
    SarvamTTSService          bulbul:v3
          v
    WebRTC transport (out)
          v
    Customer hears

catalogue.py, tools.py, normalise.py and system_prompt.txt are untouched —
see PART2_PLAN.md for why. This file is the only rewrite.

Usage:
    python bot.py

Serves a local test page at http://localhost:7860 — open it in a browser to
talk to the bot. Needs SARVAM_API_KEY and GEMINI_API_KEY in .env.
"""

import os
from pathlib import Path

from dotenv import load_dotenv
from loguru import logger

from pipecat.adapters.schemas.function_schema import FunctionSchema
from pipecat.adapters.schemas.tools_schema import ToolsSchema
from pipecat.frames.frames import LLMRunFrame, TTSSpeakFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineTask, PipelineParams
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.runner.types import RunnerArguments
from pipecat.runner.utils import create_transport
from pipecat.services.google.llm import GoogleLLMService
from pipecat.services.llm_service import FunctionCallParams
from pipecat.services.sarvam.stt import SarvamSTTService
from pipecat.services.sarvam.tts import SarvamTTSService
from pipecat.transcriptions.language import Language
from pipecat.transports.base_transport import TransportParams
from pipecat.turns.user_start import MinWordsUserTurnStartStrategy
from pipecat.turns.user_stop import ExternalUserTurnStopStrategy
from pipecat.turns.user_turn_strategies import UserTurnStrategies

from tools import TOOL_DECLARATIONS, execute_tool

load_dotenv(override=True)

# ---------------------------------------------------------------------------
# Workaround for two live bugs in pipecat-ai 1.7.0's SarvamTTSService._send_config():
#
# 1. It sends the wire key "target_language_code", but Sarvam's streaming TTS
#    API expects "language_code" (confirmed against
#    https://docs.sarvam.ai/api-reference-docs/text-to-speech/stream).
# 2. It also sends "min_buffer_size" and "max_chunk_length" — pipecat's own
#    internal text-buffering knobs — as if they were part of Sarvam's wire
#    protocol. They aren't in Sarvam's documented config schema at all.
#
# Verified live against the real Sarvam API: with both bugs present, every
# config message is rejected with "Input parameters has to be a valid
# dictionary" and the bot never speaks. Fixing #1 alone did not resolve it —
# #2 (unexpected extra fields) was the actual cause of the rejection.
# Nothing to fix in bot.py itself — this corrects a third-party library bug.
# Delete this block once pipecat-ai ships a fix.
# ---------------------------------------------------------------------------
import json as _json

import pipecat.services.sarvam.tts as _sarvam_tts_module


async def _patched_sarvam_tts_send_config(self):
    if not self._websocket:
        raise Exception("WebSocket not connected")
    config_data = {
        "language_code": self._settings.language,  # was "target_language_code"
        "speaker": self._settings.voice,
        "speech_sample_rate": self._speech_sample_rate,
        "enable_preprocessing": self._settings.enable_preprocessing,
        # min_buffer_size / max_chunk_length deliberately omitted — not part
        # of Sarvam's wire schema, see comment above.
        "output_audio_codec": self._output_audio_codec,
        "output_audio_bitrate": self._output_audio_bitrate,
        "pace": self._settings.pace,
        "model": self._settings.model,
    }
    if self._settings.pitch is not None:
        config_data["pitch"] = self._settings.pitch
    if self._settings.loudness is not None:
        config_data["loudness"] = self._settings.loudness
    if self._settings.temperature is not None:
        config_data["temperature"] = self._settings.temperature
    logger.debug(f"Config being sent is {config_data}")
    config_message = {"type": "config", "data": config_data}
    try:
        await self._websocket.send(_json.dumps(config_message))
        logger.debug("Configuration sent successfully")
    except Exception as e:
        await self.push_error(error_msg=f"Unknown error occurred: {e}", exception=e)
        raise


_sarvam_tts_module.SarvamTTSService._send_config = _patched_sarvam_tts_send_config

SYSTEM_PROMPT_PATH = Path(__file__).parent / "system_prompt.txt"
if not SYSTEM_PROMPT_PATH.exists():
    raise FileNotFoundError("system_prompt.txt not found next to bot.py")
SYSTEM_PROMPT = SYSTEM_PROMPT_PATH.read_text(encoding="utf-8")

# gemini-2.0-flash(-lite) are retired (404). Google's own error message points
# to gemini-3.6-flash, but that hangs indefinitely in practice (verified live —
# even a trivial no-tools call never returns). gemini-2.5-flash is confirmed
# fast (~1.3s) and stable with this key.
MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")

# Opening line, spoken directly via TTS on join instead of the text-mode
# "[System: ...]" greeting trigger agent.py used — see PART2_PLAN.md,
# "System prompt changes for voice".
GREETING = "Namaste! Eyenetra mein aapka swagat hai. Aap kya dhoondh rahe hain — chashma, dhoop ka chashma, ya eye check-up?"


# ---------------------------------------------------------------------------
# Tools: reuse the Part 1 declarations and dispatcher unchanged.
# One adapter turns TOOL_DECLARATIONS (Gemini FunctionDeclaration dicts) into
# Pipecat FunctionSchema objects, and one handler forwards every call to
# tools.execute_tool() — the same dispatcher agent.py used, so the coercion
# layer, whitelist, and lens decision tree all run exactly as in Part 1.
# ---------------------------------------------------------------------------

def _build_tools_schema() -> ToolsSchema:
    schemas = [
        FunctionSchema(
            name=decl["name"],
            description=decl["description"],
            properties=decl["parameters"]["properties"],
            required=decl["parameters"].get("required", []),
        )
        for decl in TOOL_DECLARATIONS
    ]
    return ToolsSchema(standard_tools=schemas)


async def _handle_tool_call(params: FunctionCallParams) -> None:
    result = execute_tool(params.function_name, dict(params.arguments or {}))
    await params.result_callback(result)


async def bot(runner_args: RunnerArguments) -> None:
    transport = await create_transport(
        runner_args,
        {
            # webrtc only for now: PART2_PLAN.md specifies Daily, but
            # daily-python (Daily's transport) ships no Windows wheels at
            # all — only macOS/Linux — so it can't install on this machine.
            # Pipecat's own SmallWebRTC transport needs no native Daily SDK
            # and runs locally at http://localhost:7860. Add a "daily" entry
            # back (DailyParams from pipecat.transports.daily.transport) if
            # this later moves to WSL/Linux/the kiosk box directly.
            #
            # No Silero VAD here on purpose either way: Sarvam's STT does
            # server-side VAD, and two VADs disagreeing produces phantom
            # interruptions.
            "webrtc": lambda: TransportParams(
                audio_in_enabled=True,
                audio_out_enabled=True,
            ),
        },
    )

    stt = SarvamSTTService(
        api_key=os.getenv("SARVAM_API_KEY"),
        # No `mode=` here: saarika:v2.5 (transcribe Hindi speech to Hindi text,
        # vs. saaras which translates) doesn't accept a mode param at all —
        # passing one raises ValueError at construction.
        settings=SarvamSTTService.Settings(
            model="saarika:v2.5",
            language=Language.HI_IN,
            # Turns on Sarvam's server-side VAD, which is what emits the
            # UserStarted/UserStoppedSpeakingFrame pair ExternalUserTurnStopStrategy
            # below listens for. Without this, nothing signals turn-stop at all.
            vad_signals=True,
        ),
    )

    @stt.event_handler("on_connection_error")
    async def on_stt_connection_error(service, error):
        # Sarvam's realtime STT has no working auto-reconnect despite
        # reconnect_on_error=True (PART2_PLAN.md, Production settings). Rather
        # than a fragile in-process hot-swap, log loudly and end the task —
        # deploy bot.py under a process supervisor (pm2/systemd) that restarts
        # on exit, so a dropped STT socket costs one reconnect, not a deaf kiosk.
        logger.error(f"Sarvam STT connection error: {error} — ending task for restart")
        await task.cancel()

    tts = SarvamTTSService(
        api_key=os.getenv("SARVAM_API_KEY"),
        settings=SarvamTTSService.Settings(
            model="bulbul:v3",
            language=Language.HI_IN,  # default is English — must be set for Hindi output
            min_buffer_size=20,  # default 50 is the single biggest latency cost
        ),
    )

    llm = GoogleLLMService(
        api_key=os.getenv("GEMINI_API_KEY"),
        settings=GoogleLLMService.Settings(
            model=MODEL,
            system_instruction=SYSTEM_PROMPT,
            temperature=0.7,
            max_tokens=400,
        ),
    )

    for decl in TOOL_DECLARATIONS:
        llm.register_function(decl["name"], _handle_tool_call)

    context = LLMContext(messages=[], tools=_build_tools_schema())
    context_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            user_turn_strategies=UserTurnStrategies(
                # Word-count gated, not Sarvam-VAD gated: a strategy list is a
                # race (first to fire wins), so pairing this with an external/
                # VAD-triggered start strategy wouldn't actually require both —
                # the VAD one would just fire first on any noise. Gating on
                # transcribed word count is what actually filters ambient shop
                # chatter per PART2_PLAN.md's noisy-kiosk concern.
                start=[MinWordsUserTurnStartStrategy(min_words=3, use_interim=True)],
                # Driven by the UserStoppedSpeakingFrame Sarvam's vad_signals
                # produces on END_SPEECH (see stt.Settings above).
                stop=[ExternalUserTurnStopStrategy(timeout=0.25, wait_for_transcript=True)],
            ),
            # "Indian speakers often pause mid-sentence" (system_prompt.txt) —
            # this is the knob that actually enforces patience for that.
            user_turn_stop_timeout=3.0,
            # Wired to the SILENCE behaviour already in system_prompt.txt.
            user_idle_timeout=12.0,
        ),
    )

    pipeline = Pipeline(
        [
            transport.input(),
            stt,
            context_aggregator.user(),
            llm,
            tts,
            transport.output(),
            context_aggregator.assistant(),
        ]
    )

    task = PipelineTask(
        pipeline,
        params=PipelineParams(
            enable_metrics=True,  # time-to-first-audio — see PART2_PLAN.md exit gate
            enable_usage_metrics=True,
        ),
    )

    @transport.event_handler("on_client_connected")
    async def on_client_connected(transport, client):
        logger.info("Customer connected")
        # Spoken directly instead of round-tripping a greeting through the LLM —
        # cheaper and faster for a fixed opening line.
        await task.queue_frames([TTSSpeakFrame(GREETING)])

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(transport, client):
        logger.info("Customer disconnected")
        await task.cancel()

    runner = PipelineRunner(handle_sigint=runner_args.handle_sigint)
    await runner.run(task)


if __name__ == "__main__":
    from pipecat.runner.run import main

    main()
