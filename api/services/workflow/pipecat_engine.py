from typing import (
    TYPE_CHECKING,
    Awaitable,
    Callable,
    Collection,
    Dict,
    Literal,
    Optional,
    Union,
)

from pipecat.adapters.schemas.tools_schema import ToolsSchema
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    CancelFrame,
    EndFrame,
    FunctionCallResultProperties,
    InterruptionFrame,
    LLMContextFrame,
    LLMRunFrame,
    TTSSpeakFrame,
)
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.aggregators.llm_context import NOT_GIVEN, LLMContext
from pipecat.services.llm_service import FunctionCallParams
from pipecat.services.settings import LLMSettings
from pipecat.utils.enums import EndTaskReason

from api.db import db_client
from api.enums import ToolCategory, WorkflowRunMode
from api.services.ccp.opening_vars import apply_opening_layer
from api.services.pipecat.audio_playback import play_audio
from api.services.pipecat.empty_llm_turn_fallback import (
    PHASE_CONVERSATION,
    PHASE_END_NODE,
    PHASE_ENDING,
)
from api.services.workflow.workflow_graph import Node, WorkflowGraph

if TYPE_CHECKING:
    from pipecat.frames.frames import Frame
    from pipecat.services.anthropic.llm import AnthropicLLMService
    from pipecat.services.google.llm import GoogleLLMService
    from pipecat.services.openai.llm import OpenAILLMService
    from pipecat.utils.tracing.tracing_context import TracingContext

    LLMService = Union[OpenAILLMService, AnthropicLLMService, GoogleLLMService]

import asyncio
import re
import time
from enum import Enum

from loguru import logger

from api.services.managed_model_services import MPS_CORRELATION_ID_CONTEXT_KEY
from api.services.workflow import pipecat_engine_callbacks as engine_callbacks
from api.services.workflow.mcp_tool_session import McpToolSession
from api.services.workflow.pipecat_engine_context_composer import (
    compose_functions_for_node,
    compose_system_prompt_for_node,
)
from api.services.workflow.pipecat_engine_context_summarizer import (
    ContextSummarizationManager,
)
from api.services.workflow.pipecat_engine_custom_tools import (
    CustomToolManager,
    allowed_tool_categories_or_none,
    log_scope_denied_tool,
)
from api.services.workflow.pipecat_engine_variable_extractor import (
    VariableExtractionManager,
)
from api.services.workflow.tools.knowledge_base import (
    retrieve_from_knowledge_base,
)
from api.utils.template_renderer import render_template

# A greeting word opening the text greeting, followed by punctuation, space or
# the end (opening-greeting-intro D3). "您好像…" does not match.
_LEADING_GREETING = re.compile(r"^\s*(?:您好|你好)(?:[\s，,、。.！!]+|$)")


def starts_with_greeting(text: str | None) -> bool:
    """Whether ``text`` opens with 您好／你好 (the same closed set)."""
    return bool(text) and _LEADING_GREETING.match(text) is not None


def strip_leading_greeting(text: str) -> str:
    """``text`` without its leading 您好／你好 and the punctuation after it.

    For a text greeting that follows system speech which itself greeted the
    caller (the recording notice), so the caller hears one greeting.
    Left as is when nothing would remain (never an empty opening, C4).
    """
    stripped = _LEADING_GREETING.sub("", text, count=1)
    return stripped if stripped.strip() else text


# opening-no-barge-in D5: the opening lock's two deadlines (C4). From the
# opening's turn to play (the speech ahead of it has stopped) until it must
# have played, and from arming until the lock goes regardless.
OPENING_PLAY_LIMIT_SECONDS = 20.0
OPENING_LOCK_BACKSTOP_SECONDS = 60.0

_LOCK_UNUSED, _LOCK_ARMED, _LOCK_RELEASED = "unused", "armed", "released"


class FirstTurn(str, Enum):
    """What ``queue_node_opening``'s ``wait_before_generation`` decides.

    NOW: queue the LLM first turn straight to the LLM (what is ahead of it
    has played). BEHIND_QUEUED_SPEECH: queue it from the pipeline head so it
    follows speech still queued upstream — playback was not confirmed within
    the bound, and the queued speech may still sit ahead of the LLM (e.g. STT
    holding it while connecting). SKIP: queue nothing (another path took the
    call).
    """

    NOW = "now"
    BEHIND_QUEUED_SPEECH = "behind_queued_speech"
    SKIP = "skip"


class PipecatEngine:
    def __init__(
        self,
        *,
        task: Optional[PipelineWorker] = None,
        llm: Optional["LLMService"] = None,
        inference_llm: Optional["LLMService"] = None,
        context: Optional[LLMContext] = None,
        workflow: WorkflowGraph,
        call_context_vars: dict,
        workflow_run_id: Optional[int] = None,
        node_transition_callback: Optional[
            Callable[[str, str, Optional[str], Optional[str], bool], Awaitable[None]]
        ] = None,
        embeddings_api_key: Optional[str] = None,
        embeddings_model: Optional[str] = None,
        embeddings_base_url: Optional[str] = None,
        embeddings_provider: Optional[str] = None,
        embeddings_endpoint: Optional[str] = None,
        embeddings_api_version: Optional[str] = None,
        has_recordings: bool = False,
        context_compaction_enabled: bool = False,
        workflow_run_mode: Optional[str] = None,
        room_name: Optional[str] = None,
        organization_id: Optional[int] = None,
    ):
        self.task = task
        self.llm = llm
        # LLM used for out-of-band inference (variable extraction, context
        # summarization). Falls back to the pipeline LLM when not provided.
        # In realtime mode the pipeline LLM is a speech-to-speech service
        # that does not implement run_inference, so a separate text LLM
        # must be passed in.
        self.inference_llm = inference_llm or llm
        self.context = context
        self.workflow = workflow
        self._call_context_vars = call_context_vars
        self._workflow_run_id = workflow_run_id
        self._node_transition_callback = node_transition_callback
        self._initialized = False
        self._call_disposed = False
        self._current_node: Optional[Node] = None
        self._gathered_context: dict = {}
        self._user_response_timeout_task: Optional[asyncio.Task] = None
        self._pending_extraction_tasks: set[asyncio.Task] = set()

        # Will be set later in initialize() when we have
        # access to _context
        self._variable_extraction_manager = None

        # Track current LLM reference text for TTS aggregation correction
        self._current_llm_generation_reference_text: str = ""

        # Controls whether user input should be muted
        self._mute_pipeline: bool = False

        # Mute state for queued TTSSpeakFrames (transition speech, custom tool messages)
        # "idle" = not muting, "waiting" = speech queued, "playing" = bot speaking it
        self._queued_speech_mute_state: str = "idle"

        # Tracks whether the bot is currently speaking (for allow_interrupt logic)
        self._bot_is_speaking: bool = False

        # Custom tool manager (initialized in initialize())
        self._custom_tool_manager: Optional[CustomToolManager] = None

        # Organization ID: passed by the production construction sites (the
        # opening deployment layer needs it synchronously in _format_prompt);
        # otherwise resolved lazily from the workflow run.
        self._organization_id: Optional[int] = organization_id

        # Open MCP tool sessions for this call, keyed by tool_uuid
        self._mcp_sessions: Dict[str, McpToolSession] = {}

        # Embeddings configuration (passed from run_pipeline.py)
        self._embeddings_api_key: Optional[str] = embeddings_api_key
        self._embeddings_model: Optional[str] = embeddings_model
        self._embeddings_base_url: Optional[str] = embeddings_base_url
        self._embeddings_provider: Optional[str] = embeddings_provider
        self._embeddings_endpoint: Optional[str] = embeddings_endpoint
        self._embeddings_api_version: Optional[str] = embeddings_api_version

        # Audio configuration (set via set_audio_config from _run_pipeline)
        self._audio_config = None

        # Transport output processor for injecting audio directly into the
        # output, bypassing STT (set via set_transport_output from _run_pipeline)
        self._transport_output = None

        # The call's livekit_failure_exits.CallFailureState (set via
        # set_failure_state from _run_pipeline); None off cascaded LIVEKIT.
        self._failure_state = None

        # Recording audio fetcher (set via set_fetch_recording_audio from _run_pipeline)
        self._fetch_recording_audio = None

        # True when the workflow has active recordings; enables recording
        # response mode instructions on all nodes for in-context learning.
        self._has_recordings: bool = has_recordings

        # Background context summarization on node transitions
        self._context_compaction_enabled: bool = context_compaction_enabled
        self._context_summarization_manager: Optional[ContextSummarizationManager] = (
            None
        )

        # S-L8-TRUST: mode passed at construction (registration happens per
        # node transition, where a DB fetch per tool would be wasteful);
        # room_name feeds trust.* event fields. Both LIVEKIT-only.
        self._workflow_run_mode: Optional[str] = workflow_run_mode
        self._room_name: Optional[str] = room_name
        # Set by resolve_transfer_call_config when the lookup raised (ccp#7
        # review #2): the resolver degrades to None like the quiet no-tool
        # branch, and consumers need this to say "lookup failed" rather than
        # "workflow choice" in their own not-installed line.
        self._transfer_config_lookup_failed = False
        # The transfer config resolved once at call setup (resolve_press0_gate
        # writes it) and whether that lookup failed; the opening's business-hours check
        # reuses it instead of looking up (and reporting) again
        # (r3b-closed-greeting E3). None until noted.
        self._setup_transfer_config: Optional[tuple[Optional[dict], bool]] = None
        # Monotonic count of transfer attempts (press-0, voice tool,
        # safetynet) — see livekit_transfer_flow.note_transfer_attempt.
        self._transfer_attempts: int = 0
        # opening-no-barge-in: the caller is not heard from the call's start
        # until the start node's opening has played (arm_opening_lock). Bot
        # stops are counted from the pipeline's start, as the user aggregator
        # sees them (should_mute_user); the lock is a one-shot latch.
        self._bot_stops_seen: int = 0
        self._opening_lock: str = _LOCK_UNUSED
        self._opening_lock_base: int = 0
        self._opening_lock_transfers: int = 0
        self._opening_lock_armed_at: float = 0.0
        self._opening_speech_ahead: Optional[int] = None
        self._opening_turn_at: Optional[float] = None
        self._opening_clock: Callable[[], float] = time.monotonic
        # Lazily resolved caller E.164 for platform-bound params (None =
        # not yet resolved; "" = resolved to anonymous/unavailable).
        self._caller_e164_cache: Optional[str] = None

    @property
    def trust_enforced(self) -> bool:
        """Deny-by-default tool trust boundary is LIVEKIT-only (C3)."""
        return self._workflow_run_mode == WorkflowRunMode.LIVEKIT.value

    @property
    def transfer_config_lookup_failed(self) -> bool:
        return self._transfer_config_lookup_failed

    def trust_event_context(self) -> dict:
        return {
            "room_name": self._room_name or "",
            "workflow_run_id": self._workflow_run_id,
        }

    async def get_platform_bound_values(
        self, sources: Optional[Collection[str]] = None
    ) -> dict:
        """Platform-side truth for identity params (C6 source binding).

        ``sources`` narrows the lookup to the keys a trust spec binds (None =
        all). The caller E.164 costs a LiveKit roundtrip with no deadline of
        its own, so a tool that does not bind it must not wait on it.
        """
        values: dict = {"workflow_run_id": self._workflow_run_id}
        if self._room_name and (sources is None or "caller_e164" in sources):
            # Only a resolved E.164 is cached. An empty result (anonymous
            # caller or a transient LiveKit lookup failure — get_caller_number
            # collapses both to "") is left unresolved so the next tool call
            # retries instead of caching a fail-open blank for the whole call.
            if not self._caller_e164_cache:
                try:
                    from api.services.pipecat.livekit_cold_transfer import livekit_api
                    from api.services.pipecat.transfer_context_handoff import (
                        get_caller_number,
                    )

                    async with livekit_api() as lk:
                        self._caller_e164_cache = await get_caller_number(
                            self._room_name, lk
                        )
                except Exception as e:
                    logger.debug(f"caller E.164 lookup failed: {e}")
            values["caller_e164"] = self._caller_e164_cache or ""
        return values

    async def _get_organization_id(self) -> Optional[int]:
        """Get and cache the organization ID from workflow run."""
        if self._organization_id is None:
            self._organization_id = (
                await db_client.get_organization_id_by_workflow_run_id(
                    self._workflow_run_id
                )
            )
        return self._organization_id

    def _get_otel_context(self):
        """Extract the OTel Context from the task's TracingContext.

        Returns the turn-level context if available, otherwise the
        conversation-level context, or None.
        """
        tracing_ctx: TracingContext | None = getattr(
            self.task, "_tracing_context", None
        )
        if not tracing_ctx:
            return None
        return tracing_ctx.get_turn_context() or tracing_ctx.get_conversation_context()

    async def initialize(self):
        # TODO: May be set_node in a separate task so that we return from initialize immediately
        if self._initialized:
            logger.warning(f"{self.__class__.__name__} already initialized")
            return
        try:
            self._initialized = True

            # Helper that encapsulates variable extraction logic
            self._variable_extraction_manager = VariableExtractionManager(self)

            # Helper that encapsulates custom tool management
            self._custom_tool_manager = CustomToolManager(self)

            # Open persistent MCP server sessions for this call (degrades on failure)
            await self._open_mcp_sessions()

            # Helper that encapsulates context summarization
            if self._context_compaction_enabled:
                self._context_summarization_manager = ContextSummarizationManager(self)

            logger.debug(f"{self.__class__.__name__} initialized")
        except Exception as e:
            logger.error(f"Error initializing {self.__class__.__name__}: {e}")
            raise

    async def _update_llm_context(
        self,
        system_prompt: str,
        functions: list[dict],
        *,
        tools_were_denied: bool = False,
    ):
        """Update LLM settings with the composed system prompt and tool list.

        ``set_tools`` is guarded, and **the guard is deliberately not just
        ``if functions:``**. Three states have to stay distinct:

        1. **Non-empty list** — set the schema. Ordinary case.
        2. **Empty because this node declared tools and every one was denied**
           (``tools_were_denied``) — clear the schema. Without this the caller
           keeps being offered the previous node's ``transfer_call`` on a node
           that granted no tools. This is the leak W2a's enabled-set filter
           creates and the reason this branch exists.
        3. **Empty because the node never asked for tools** — leave the schema
           alone, i.e. upstream behaviour.

        State 3 is not a corner case, which is what the first version of this
        fix got wrong (review H-1, 2026-08-20). Its docstring claimed the empty
        list only arose on "a terminal node whose tools were all denied"; in
        fact ``EndCallNodeData`` declares neither ``tool_uuids`` nor
        ``document_uuids``, so ``Node.__init__``'s ``getattr`` yields ``None``
        and **every end node in every workflow** composes to ``[]``. Clearing
        there put the universal end-of-call path into a shape providers do not
        uniformly accept: entry to an end node happens *from* a transition
        function call, so the context still holds a ``tool_use``/``tool_result``
        pair, and a completion is issued. Bedrock guards exactly this shape
        (``pipecat/services/aws/llm.py``: ``if has_tool_content and not tools``
        → inject a no-op tool, "AWS Bedrock doesn't allow empty tool
        configurations after tools were used"); Anthropic rejects it outright.
        Scoping the clear to state 2 keeps that path byte-identical to upstream.

        The trust assertion is hoisted out of the branch (review M-4): its
        catch-all check (``None in llm._functions``) does not depend on
        ``functions``, and leaving it inside meant the one S-L8-TRUST guard
        that needs no schema never ran on the most common transition there is.

        **This closes the advertisement leak, not the execution one.** Clearing
        the schema does not unregister anything: ``llm.register_function``
        accumulates into ``llm._functions``, there is no unregister anywhere
        under ``api/services/workflow`` or ``api/services/pipecat``, and pipecat
        dispatches off ``_functions`` without cross-checking ``context.tools``.
        A ``transfer_call`` handler registered at node A stays callable at node
        B. State 2 above stops the model from being *told* about it; a model
        that emits the name anyway — hallucination, cached tool list, a realtime
        session that already negotiated it — still reaches the handler. Strictly
        narrower than before this change (which leaked both halves) but not
        closed. Registered as residual R-AB; the fix is per-node unregistration
        or an enabled-set re-check at dispatch, and both are wider than this
        change. Note ``pipecat_engine_custom_tools`` already names this exact
        shape: "registering without advertising leaves a reachable handler off
        the schema".
        """

        if self.trust_enforced:
            self._assert_no_dormant_registration_paths(functions)

        if functions:
            tools_schema = ToolsSchema(standard_tools=functions)
            self.context.set_tools(tools_schema)
        elif tools_were_denied:
            # NOT_GIVEN is pipecat's "no tools" sentinel — distinct from an
            # empty ToolsSchema, which some providers reject outright.
            self.context.set_tools(NOT_GIVEN)

        # For Gemini Live, set context on the LLM before _update_settings so that
        # _connect (triggered by reconnect) can read tools from it.
        if hasattr(self.llm, "_context") and not self.llm._context and self.context:
            self.llm._context = self.context

        await self.llm._update_settings(LLMSettings(system_instruction=system_prompt))

    def _assert_no_dormant_registration_paths(self, functions: list) -> None:
        """S-L8-TRUST: fail fast if anything could bypass the guarded
        registration seams — a handler-carrying FunctionSchema would be
        auto-registered by pipecat's ``_register_advertised_tool_handlers``,
        and a catch-all ``register_function(None, ...)`` would answer for
        every undeclared tool. Neither is silently tolerable on LIVEKIT."""
        for schema in functions:
            if getattr(schema, "handler", None) is not None:
                name = getattr(schema, "name", repr(schema))
                logger.bind(call_event="trust.dormant_path", tool_name=name).error(
                    f"handler-carrying FunctionSchema '{name}' on LIVEKIT path"
                )
                raise RuntimeError(
                    f"S-L8-TRUST: FunctionSchema '{name}' carries a handler; "
                    f"advertised schemas must register through the guarded seams"
                )
        if None in getattr(self.llm, "_functions", {}):
            logger.bind(call_event="trust.dormant_path", tool_name="<catch-all>").error(
                "catch-all register_function(None) present on LIVEKIT path"
            )
            raise RuntimeError(
                "S-L8-TRUST: catch-all function handler is not allowed on LIVEKIT"
            )

    def _format_prompt(self, prompt: str) -> str:
        """Delegate prompt formatting to the shared workflow.utils implementation.

        The opening deployment layer (opening-customer-vars) is applied here, at
        the single point every greeting / node prompt / extraction prompt is
        rendered through, so client-supplied ``call_context_vars`` or a
        pre-call fetch response can never change the spoken company name.
        """

        return render_template(
            prompt,
            apply_opening_layer(self._call_context_vars, self._organization_id),
        )

    async def _create_transition_func(
        self,
        name: str,
        transition_to_node: str,
        transition_speech: Optional[str] = None,
        transition_speech_type: Optional[str] = None,
        transition_speech_recording_id: Optional[str] = None,
    ):
        async def transition_func(function_call_params: FunctionCallParams) -> None:
            """Inner function that handles the node change tool calls"""
            logger.info(f"LLM Function Call EXECUTED: {name}")
            logger.info(
                f"Function: {name} -> transitioning to node: {transition_to_node}"
            )
            logger.info(f"Arguments: {function_call_params.arguments}")

            try:
                # Perform variable extraction before transitioning to new node
                await self._perform_variable_extraction_if_needed(self._current_node)

                # Queue transition speech/audio before switching nodes
                speech_type = transition_speech_type or "text"
                if (
                    speech_type == "audio"
                    and transition_speech_recording_id
                    and self._fetch_recording_audio
                ):
                    logger.info(
                        f"Playing transition audio: {transition_speech_recording_id}"
                    )
                    self._queued_speech_mute_state = "waiting"
                    result = await self._fetch_recording_audio(
                        recording_pk=int(transition_speech_recording_id)
                    )
                    if result:
                        await play_audio(
                            result.audio,
                            sample_rate=self._audio_config.pipeline_sample_rate
                            if self._audio_config
                            else 16000,
                            queue_frame=self._transport_output.queue_frame,
                            transcript=result.transcript,
                            persist_to_logs=True,
                        )
                    else:
                        logger.warning(
                            f"Failed to fetch transition audio {transition_speech_recording_id}"
                        )
                elif transition_speech:
                    logger.info(f"Playing transition speech: {transition_speech}")
                    self._queued_speech_mute_state = "waiting"
                    await self.task.queue_frame(
                        TTSSpeakFrame(
                            transition_speech,
                            append_to_context=False,
                            persist_to_logs=True,
                        )
                    )

                # Set context for the new node, so that when the function call result
                # frame is received by LLMContextAggregator and an LLM generation
                # is done, we have updated context and functions
                await self.set_node(transition_to_node)

                async def on_context_updated() -> None:
                    """
                    pipecat framework will run this function after the function call result has been updated in the context.
                    This way, when we do set_node from within this function, and go for LLM completion with updated
                    system prompts, the context is updated with function call result.
                    """
                    # FIXME: There is a potential race condition, when we generate LLM Completion from UserContextAggregator
                    # with FunctionCallResultFrame and we call end_call_with_reason where we queue EndFrame or CancelFrame.
                    # If EndFrame reaches the LLM Processor before the ContextFrame, we might never run generation which
                    # might be intended

                    # Queue EndFrame if we just transitioned to EndNode
                    if self._current_node.is_end:
                        await self.end_call_with_reason(
                            EndTaskReason.USER_QUALIFIED.value
                        )

                result = {"status": "done"}

                properties = FunctionCallResultProperties(
                    on_context_updated=on_context_updated,
                )

                # Call results callback from the pipecat framework
                # so that a new llm generation can be triggred if
                # required
                await function_call_params.result_callback(
                    result, properties=properties
                )

            except Exception as e:
                logger.error(f"Error in transition function {name}: {str(e)}")
                error_result = {"status": "error", "error": str(e)}
                await function_call_params.result_callback(error_result)

        return transition_func

    async def _register_transition_function_with_llm(
        self,
        name: str,
        transition_to_node: str,
        transition_speech: Optional[str] = None,
        transition_speech_type: Optional[str] = None,
        transition_speech_recording_id: Optional[str] = None,
    ):
        logger.debug(
            f"Registering function {name} to transition to node {transition_to_node} with LLM"
        )

        # Create transition function
        transition_func = await self._create_transition_func(
            name,
            transition_to_node,
            transition_speech,
            transition_speech_type,
            transition_speech_recording_id,
        )

        # Register function with LLM
        self.llm.register_function(name, transition_func)

    async def _register_knowledge_base_function(
        self, document_uuids: list[str]
    ) -> None:
        """Register knowledge base retrieval function with the LLM.

        Args:
            document_uuids: List of document UUIDs to filter the search by
        """
        logger.debug(
            f"Registering knowledge base retrieval function with {len(document_uuids)} document(s)"
        )

        async def retrieve_kb_func(function_call_params: FunctionCallParams) -> None:
            logger.info("LLM Function Call EXECUTED: retrieve_from_knowledge_base")
            logger.info(f"Arguments: {function_call_params.arguments}")

            try:
                query = function_call_params.arguments.get("query", "")
                organization_id = await self._get_organization_id()

                if not organization_id:
                    raise ValueError(
                        "Organization ID not available for knowledge base retrieval"
                    )

                result = await retrieve_from_knowledge_base(
                    query=query,
                    organization_id=organization_id,
                    document_uuids=document_uuids,
                    limit=3,  # Return top 3 most relevant chunks
                    embeddings_api_key=self._embeddings_api_key,
                    embeddings_model=self._embeddings_model,
                    embeddings_base_url=self._embeddings_base_url,
                    embeddings_provider=self._embeddings_provider,
                    embeddings_endpoint=self._embeddings_endpoint,
                    embeddings_api_version=self._embeddings_api_version,
                    correlation_id=self._call_context_vars.get(
                        MPS_CORRELATION_ID_CONTEXT_KEY
                    ),
                    tracing_context=self._get_otel_context(),
                )

                await function_call_params.result_callback(result)

            except Exception as e:
                logger.error(f"Knowledge base retrieval failed: {e}")
                await function_call_params.result_callback(
                    {"error": str(e), "chunks": [], "query": query, "total_results": 0}
                )

        # Register the function with the LLM
        handler = retrieve_kb_func
        if self.trust_enforced:
            from api.services.workflow.tool_trust import guard, resolve_family_spec

            handler = guard(
                retrieve_kb_func,
                resolve_family_spec("knowledge_base"),
                tool_name="retrieve_from_knowledge_base",
                declared_params={"query"},
                platform_values_provider=self.get_platform_bound_values,
                event_context_provider=self.trust_event_context,
            )
        self.llm.register_function("retrieve_from_knowledge_base", handler)

    async def _perform_variable_extraction_if_needed(
        self, node: Optional[Node], run_in_background: bool = True
    ) -> None:
        """Perform variable extraction if the node has extraction enabled.

        Args:
            node: The node to extract variables from.
            run_in_background: If True, runs extraction as a fire-and-forget task.
                If False, awaits the extraction synchronously.
        """
        if not (node and node.extraction_enabled and node.extraction_variables):
            return

        # Capture the current turn context for otel tracing
        # before creating the background task.
        parent_context = self._get_otel_context()

        extraction_prompt = self._format_prompt(node.extraction_prompt)
        extraction_variables = [
            v.model_copy(update={"prompt": self._format_prompt(v.prompt)})
            if v.prompt
            else v
            for v in node.extraction_variables
        ]

        async def _do_extraction():
            try:
                logger.debug(f"Starting variable extraction for node: {node.name}")
                extracted_data = (
                    await self._variable_extraction_manager._perform_extraction(
                        extraction_variables, parent_context, extraction_prompt
                    )
                )
                if not isinstance(extracted_data, dict):
                    logger.warning(
                        f"Variable extraction for node {node.name} returned "
                        f"{type(extracted_data).__name__} instead of dict, "
                        f"skipping update. Data: {extracted_data}"
                    )
                    return
                self._gathered_context.update(extracted_data)
                extracted_variables = self._gathered_context.setdefault(
                    "extracted_variables", {}
                )
                extracted_variables.update(extracted_data)
                logger.debug(
                    f"Variable extraction completed for node: {node.name}. Extracted: {extracted_data}"
                )
            except Exception as e:
                logger.error(
                    f"Error during variable extraction for node {node.name}: {str(e)}"
                )

        if run_in_background:
            logger.debug(
                f"Scheduling background variable extraction for node: {node.name}"
            )
            task = asyncio.create_task(
                _do_extraction(), name=f"variable-extraction:{node.name}"
            )
            self._pending_extraction_tasks.add(task)
            task.add_done_callback(self._pending_extraction_tasks.discard)
        else:
            logger.debug(
                f"Performing synchronous variable extraction for node: {node.name}"
            )
            await _do_extraction()

    async def _await_pending_extractions(self, timeout: float = 30.0) -> None:
        """Await all in-flight background extraction tasks.

        Args:
            timeout: Maximum seconds to wait for pending extractions.
        """
        if not self._pending_extraction_tasks:
            return

        task_names = [t.get_name() for t in self._pending_extraction_tasks]
        logger.debug(
            f"Awaiting {len(self._pending_extraction_tasks)} pending extraction task(s): {task_names}"
        )
        start_time = asyncio.get_event_loop().time()
        try:
            results = await asyncio.wait_for(
                asyncio.gather(*self._pending_extraction_tasks, return_exceptions=True),
                timeout=timeout,
            )
            elapsed = asyncio.get_event_loop().time() - start_time
            # Log any exceptions returned by gather
            for task_name, result in zip(task_names, results):
                if isinstance(result, Exception):
                    logger.error(
                        f"Pending extraction task '{task_name}' failed: {result}"
                    )
            logger.debug(f"All pending extraction tasks completed in {elapsed:.2f}s")
        except asyncio.TimeoutError:
            incomplete = [
                t.get_name() for t in self._pending_extraction_tasks if not t.done()
            ]
            logger.warning(
                f"Timed out waiting for pending extraction tasks after {timeout}s. "
                f"Incomplete: {incomplete}"
            )

    async def _setup_llm_context(self, node: Node) -> None:
        """Common method to set up LLM context"""
        # Set OTel span name for tracing
        try:
            self.context.set_otel_span_name(f"llm-{node.name}")
        except AttributeError:
            logger.warning(f"context has no set_otel_span_name method")

        # Register transition functions if not an end node
        if not node.is_end:
            for outgoing_edge in node.out_edges:
                await self._register_transition_function_with_llm(
                    outgoing_edge.get_function_name(),
                    outgoing_edge.target,
                    outgoing_edge.transition_speech,
                    outgoing_edge.data.transition_speech_type,
                    outgoing_edge.data.transition_speech_recording_id,
                )

        # Register custom tool handlers for this node
        if node.tool_uuids and self._custom_tool_manager:
            await self._custom_tool_manager.register_handlers(
                node.tool_uuids,
                mcp_tool_filters=getattr(node, "mcp_tool_filters", None),
            )

        # Register knowledge base retrieval handler if node has documents
        if node.document_uuids:
            await self._register_knowledge_base_function(node.document_uuids)

        # Compose prompt and functions via the context composer module
        system_prompt = compose_system_prompt_for_node(
            node=node,
            workflow=self.workflow,
            format_prompt=self._format_prompt,
            has_recordings=self._has_recordings,
        )
        functions = await compose_functions_for_node(
            node=node,
            custom_tool_manager=self._custom_tool_manager,
        )
        # "This node asked for tools and ended up with none" — the only state in
        # which the previous node's schema must be cleared. See the docstring on
        # ``_update_llm_context``; an end node declares no tools at all and must
        # keep upstream behaviour.
        tools_were_denied = bool(node.tool_uuids) and not functions
        await self._update_llm_context(
            system_prompt, functions, tools_were_denied=tools_were_denied
        )

    async def set_node(self, node_id: str, emit_transition_event: bool = True):
        """
        Simplified set_node implementation according to v2 PRD.
        """
        node = self.workflow.nodes[node_id]

        logger.debug(
            f"Executing node: name: {node.name} allow_interrupt: {node.allow_interrupt} is_end: {node.is_end}"
        )

        # Track previous node for transition event
        previous_node_name = self._current_node.name if self._current_node else None
        previous_node_id = self._current_node.id if self._current_node else None

        # Set current node for all nodes (including static ones) so STT mute filter works
        self._current_node = node

        # Track visited nodes in gathered context for call tags
        nodes_visited = self._gathered_context.setdefault("nodes_visited", [])
        if node.name not in nodes_visited:
            nodes_visited.append(node.name)

        # Send node transition event if callback is provided
        if emit_transition_event and self._node_transition_callback:
            try:
                await self._node_transition_callback(
                    node_id,
                    node.name,
                    previous_node_id,
                    previous_node_name,
                    node.allow_interrupt,
                )
            except Exception as e:
                # Log but don't fail - feedback is non-critical
                logger.debug(f"Failed to send node transition event: {e}")

        # Handle start nodes
        if node.is_start:
            await self._handle_start_node(node)
        # Handle end nodes
        elif node.is_end:
            await self._handle_end_node(node)
        # Handle normal agent nodes
        else:
            await self._handle_agent_node(node)

        # Summarize context in background after non-start node transitions
        # to clean up tool calls from previous nodes
        if previous_node_id is not None and self._context_summarization_manager:
            self._context_summarization_manager.start()

    async def _handle_start_node(self, node: Node) -> None:
        """Handle start node execution."""
        # Check if delayed start is enabled
        if node.delayed_start:
            # Use configured duration or default to 3 seconds
            delay_duration = node.delayed_start_duration or 2.0
            logger.debug(
                f"Delayed start enabled - waiting {delay_duration} seconds before speaking"
            )
            await asyncio.sleep(delay_duration)

        # Setup LLM context with prompts and functions.
        await self._setup_llm_context(node)

    def get_node_greeting(self, node_id: str) -> Optional[tuple[str, Optional[str]]]:
        """Return the greeting info for a node, or None if not configured.

        Returns:
            A tuple of (greeting_type, value) where:
            - ("text", rendered_text) for text greetings spoken via TTS
            - ("audio", recording_id) for pre-recorded audio greetings
            Or None if no greeting is configured.
        """
        node = self.workflow.nodes.get(node_id)
        if not node:
            return None

        greeting_type = node.greeting_type or "text"

        if greeting_type == "audio" and node.greeting_recording_id:
            return ("audio", node.greeting_recording_id)

        if node.greeting:
            return ("text", self._format_prompt(node.greeting))

        return None

    def get_start_greeting(self) -> Optional[tuple[str, Optional[str]]]:
        """Return the greeting info for the start node, or None if not configured."""
        return self.get_node_greeting(self.workflow.start_node_id)

    def node_has_greeting(self, node_id: str) -> bool:
        """Whether the node is set up with a greeting, by the same rule as
        :meth:`get_node_greeting` (a recording needs its id, else the text
        counts) but without rendering it."""
        node = self.workflow.nodes.get(node_id)
        if not node:
            return False
        if (node.greeting_type or "text") == "audio" and node.greeting_recording_id:
            return True
        return bool(node.greeting)

    # ── opening lock (opening-no-barge-in D1–D6) ───────────────────────────

    def _opening_lock_log(self, what: str) -> None:
        logger.info(
            f"opening lock {what}: speech_ahead={self._opening_speech_ahead} "
            f"base={self._opening_lock_base} stops_seen={self._bot_stops_seen}"
        )

    def arm_opening_lock(self) -> bool:
        """Stop hearing the caller until the start node's opening has played.

        Called once at the call's start, before the recording notice is
        queued, so the stop count and transfer count it notes precede every
        sentence of the opening sequence. A one-shot latch: arming again, or
        after the lock went, does nothing. Not armed when a transfer already
        started (pressed 0 during the ringer) or the call is over — that
        transfer would never release it. Returns whether it is armed now.
        """
        if self._opening_lock != _LOCK_UNUSED:
            return False
        reason = None
        if getattr(self, "_livekit_transfer_in_progress", False) is True:
            reason = "transfer_in_progress"
        elif self._transfer_attempts > 0:
            reason = "transfer_attempted"
        elif self.is_call_disposed():
            reason = "call_disposed"
        if reason is not None:
            self._opening_lock = _LOCK_RELEASED
            logger.info(f"opening lock not armed: {reason}")
            return False
        self._opening_lock = _LOCK_ARMED
        self._opening_lock_base = self._bot_stops_seen
        self._opening_lock_transfers = self._transfer_attempts
        self._opening_lock_armed_at = self._opening_clock()
        self._opening_lock_log("armed")
        return True

    @property
    def opening_lock_armed(self) -> bool:
        return self._opening_lock == _LOCK_ARMED

    def set_opening_speech_ahead(self, speech_ahead: int) -> None:
        """The opening is being queued behind ``speech_ahead`` sentences of
        system speech (the notice, the closed default sentence): it has
        played once the bot stopped that many times plus one since arming."""
        if self._opening_lock != _LOCK_ARMED or self._opening_speech_ahead is not None:
            return
        self._opening_speech_ahead = speech_ahead
        self._opening_lock_log("opening queued")
        self._advance_opening_lock(self._opening_clock())

    def disarm_opening_lock(self, reason: str) -> None:
        """Release the lock (for good) if it is armed, logging ``reason``."""
        if self._opening_lock != _LOCK_ARMED:
            return
        self._opening_lock = _LOCK_RELEASED
        self._opening_lock_log(f"released ({reason})")

    def _speech_ahead_played(self) -> bool:
        ahead = self._opening_speech_ahead
        return ahead is not None and (
            self._bot_stops_seen - self._opening_lock_base >= ahead
        )

    def _advance_opening_lock(self, now: float) -> None:
        """Release the lock on the opening having played or a deadline."""
        if self._speech_ahead_played():
            stops = self._bot_stops_seen - self._opening_lock_base
            if stops >= self._opening_speech_ahead + 1:
                self.disarm_opening_lock("played")
                return
            if self._opening_turn_at is None:
                self._opening_turn_at = now
        if now - self._opening_lock_armed_at >= OPENING_LOCK_BACKSTOP_SECONDS:
            self.disarm_opening_lock("backstop")
        elif (
            self._opening_turn_at is not None
            and now - self._opening_turn_at >= OPENING_PLAY_LIMIT_SECONDS
        ):
            self.disarm_opening_lock("limit")

    async def _opening_lock_holds(self) -> bool:
        """Evaluated on every frame through the user aggregator."""
        if self._opening_lock != _LOCK_ARMED:
            return False
        if self._transfer_attempts > self._opening_lock_transfers:
            # A transfer started (pressed 0, or the safetynet). Stop the
            # opening too — unless speech ahead of it is still playing (the
            # notice plays out by its own rules). Sent below the user
            # aggregator, which drops interruptions while the caller is muted
            # (MuteUntilFirstBotComplete with no notice, a start node that
            # does not allow interruption); queued before any transfer
            # sentence, so that one is not cleared.
            interrupt = self._speech_ahead_played()
            self.disarm_opening_lock(f"transfer, interrupt={interrupt}")
            if interrupt and self.llm is not None:
                await self.llm.queue_frame(InterruptionFrame())
            return False
        self._advance_opening_lock(self._opening_clock())
        return self._opening_lock == _LOCK_ARMED

    async def queue_node_opening(
        self,
        *,
        node_id: str,
        previous_node_id: Optional[str] = None,
        generate_if_no_greeting: bool = False,
        after_greeting: bool = False,
        wait_before_generation: Optional[Callable[[], Awaitable[FirstTurn]]] = None,
        opening_speech_ahead: Optional[int] = None,
    ) -> Literal["none", "greeting", "llm"]:
        """Queue the opening behavior for a node.

        This is the shared source of truth for how a node begins once the
        engine is ready and the node has already been set on the context.

        ``after_greeting``: system speech queued ahead of this opening (the
        recording notice, the closed-hours default sentence) already opened
        with a greeting word; a text greeting drops its own
        (:func:`strip_leading_greeting`). Recordings and LLM first turns are
        left as they are.

        ``wait_before_generation``: awaited right before an LLM first turn is
        queued (that turn goes straight to the LLM, so it does not queue up
        behind earlier TTS on its own); its :class:`FirstTurn` says whether
        to queue it there, behind still-queued speech, or not at all. Chosen here and
        not by the caller because the branch depends on the rendered greeting
        and on the recording fetch (opening-greeting-intro D2).

        ``opening_speech_ahead``: the call's opening (opening-no-barge-in D3),
        queued behind that many sentences of system speech. With the opening
        lock armed, queueing a greeting tells the lock where it ends; falling
        to an LLM first turn releases it. Not given elsewhere (text chat, node
        transitions): the lock is left alone.

        Returns:
            "greeting" when a text/audio greeting was queued,
            "llm" when an initial LLM generation was queued,
            "none" when nothing was queued.
        """
        if previous_node_id != node_id:
            greeting_info = self.get_node_greeting(node_id)
            if greeting_info:
                greeting_type, greeting_value = greeting_info
                if (
                    greeting_type == "audio"
                    and greeting_value
                    and self._fetch_recording_audio
                    and self._transport_output is not None
                ):
                    logger.debug(f"Playing audio greeting recording: {greeting_value}")
                    result = await self._fetch_recording_audio(
                        recording_pk=int(greeting_value)
                    )
                    if result:
                        if opening_speech_ahead is not None:
                            self.set_opening_speech_ahead(opening_speech_ahead)
                        await play_audio(
                            result.audio,
                            sample_rate=self._audio_config.pipeline_sample_rate
                            if self._audio_config
                            else 16000,
                            queue_frame=self._transport_output.queue_frame,
                            transcript=result.transcript,
                            append_to_context=True,
                        )
                        await self._open_realtime_after_recorded_greeting(
                            result.transcript
                        )
                        return "greeting"
                    logger.warning(
                        f"Failed to fetch audio greeting {greeting_value}, "
                        "falling back to LLM generation"
                    )
                elif (
                    greeting_type == "text" and greeting_value and self.task is not None
                ):
                    logger.debug("Playing text greeting via TTS")
                    if after_greeting:
                        greeting_value = strip_leading_greeting(greeting_value)
                    if opening_speech_ahead is not None:
                        self.set_opening_speech_ahead(opening_speech_ahead)
                    # append_to_context=True so the assistant aggregator commits
                    # the greeting to the LLM context once TTS finishes; without
                    # it the LLM would re-greet on its first generation.
                    await self.task.queue_frame(
                        TTSSpeakFrame(greeting_value, append_to_context=True)
                    )
                    return "greeting"

        if opening_speech_ahead is not None:
            # No greeting after all (none set, the recording failed to fetch,
            # the text rendered empty): the AI's first sentence is not locked.
            self.disarm_opening_lock("no_greeting")

        if (
            generate_if_no_greeting
            and self.llm is not None
            and self.context is not None
        ):
            turn = FirstTurn.NOW
            if wait_before_generation is not None:
                turn = await wait_before_generation()
            if turn == FirstTurn.SKIP:
                return "none"
            if turn == FirstTurn.BEHIND_QUEUED_SPEECH and self.task is not None:
                # From the pipeline head, behind the queued speech: the user
                # aggregator turns the run frame into this context's turn.
                logger.debug("Queueing initial LLM generation behind queued speech")
                await self.task.queue_frame(LLMRunFrame())
                return "llm"
            logger.debug("Queueing initial LLM generation for node opening")
            # Queue after the voicemail detector in the live pipeline so the
            # detector can gate initial generations when needed.
            await self.llm.queue_frame(LLMContextFrame(self.context))
            return "llm"

        return "none"

    async def queue_closed_opening(self, *, exits=None, notice=None) -> None:
        """Open out of hours with the start node's closed-hours settings.

        LIVEKIT streaming calls only (r3b-closed-greeting E4/E5): the closed
        text replaces the opening, or the default sentence plays out before
        it; a ``hangup`` action ends the call once the text has played.
        ``exits`` is the call's ``LiveKitFailureExits`` and ``notice`` the
        recording notice's ``closed_greeting.NoticeMark``. Never raises past
        the opening: see :mod:`closed_greeting`.
        """
        from api.services.pipecat import closed_greeting

        settings = closed_greeting.opening_settings(
            self.workflow.nodes.get(self.workflow.start_node_id)
        )
        await closed_greeting.queue_closed_opening(
            self,
            settings,
            exits=exits,
            notice=notice or closed_greeting.NoticeMark(),
        )

    async def _open_realtime_after_recorded_greeting(
        self, transcript: Optional[str]
    ) -> None:
        """Hand the opening turn to a realtime service after a recording.

        A recorded greeting is queued straight to the output transport, so a
        realtime service never sees the opening turn and would greet again on
        the caller's first utterance. A no-op for text LLMs and for realtime
        services without the hook.
        """
        handle = getattr(self.llm, "handle_prerecorded_greeting", None)
        if handle is None or self.context is None:
            return
        await handle(self.context, transcript)

    async def _handle_end_node(self, node: Node) -> None:
        """Handle end node execution."""
        # Setup LLM context with prompts and functions.
        await self._setup_llm_context(node)

    async def _handle_agent_node(self, node: Node) -> None:
        """Handle agent node execution."""
        # Setup LLM context with prompts and functions.
        await self._setup_llm_context(node)

    async def end_call_with_reason(
        self,
        reason: str,
        abort_immediately: bool = False,
    ):
        """
        Centralized method to end the call with disposition mapping
        """
        if self._call_disposed:
            logger.debug(f"Call already Disposed: {self._call_disposed}")
            return

        self._call_disposed = True
        self.disarm_opening_lock("call_end")

        # Mute the pipeline
        self._mute_pipeline = True

        if reason not in (
            EndTaskReason.PIPELINE_ERROR.value,
            EndTaskReason.VOICEMAIL_DETECTED.value,
            # ccp livekit-event-wiring: the transfer watchdog fires because the
            # flow stalled, often on the same LLM the extraction would call —
            # an unbounded extraction here re-creates the stuck ending.
            "transfer_unknown",
        ):
            # Await any in-flight background extractions from previous nodes
            await self._await_pending_extractions()

            # Perform final variable extraction synchronously before ending
            await self._perform_variable_extraction_if_needed(
                self._current_node, run_in_background=False
            )

        frame_to_push = (
            CancelFrame(reason=reason) if abort_immediately else EndFrame(reason=reason)
        )

        call_disposition = self.record_call_disposition(reason)

        logger.debug(
            f"Finishing run with reason: {reason}, disposition: {call_disposition} "
            f"queueing frame {frame_to_push}"
        )
        await self.task.queue_frame(frame_to_push)

    def record_call_disposition(self, reason: str) -> str:
        """Record the call disposition: prefer one extracted from the
        conversation, otherwise fall back to the disconnect reason."""
        call_disposition = self._gathered_context.get("call_disposition", "") or reason
        self._gathered_context["call_disposition"] = call_disposition
        self._gathered_context["mapped_call_disposition"] = call_disposition

        if call_disposition:
            call_tags = self._gathered_context.get("call_tags", [])
            if call_disposition not in call_tags:
                call_tags.append(call_disposition)
            self._gathered_context["call_tags"] = call_tags
        return call_disposition

    async def should_mute_user(self, frame: "Frame") -> bool:
        """
        Callback for CallbackUserMuteStrategy to determine if the user should be muted.

        This method tracks bot speaking state from frames and mutes the user when:
        - The start node's opening has not played yet (the opening lock), OR
        - The pipeline is being shut down (_mute_pipeline is True), OR
        - The bot is speaking AND the current node has allow_interrupt=False

        Returns:
            True if the user should be muted, False otherwise.
        """
        # Track bot speaking state from frames
        if isinstance(frame, BotStartedSpeakingFrame):
            self._bot_is_speaking = True
            if self._queued_speech_mute_state == "waiting":
                self._queued_speech_mute_state = "playing"
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self._bot_is_speaking = False
            self._queued_speech_mute_state = "idle"
            self._bot_stops_seen += 1

        # The opening lock is evaluated ahead of every early return, so its
        # stop count, press-0 check and deadlines never miss a frame.
        if await self._opening_lock_holds():
            return True

        # Always mute if pipeline is shutting down
        if self._mute_pipeline:
            return True

        # Mute while queued speech (transition/tool message) is pending or playing
        if self._queued_speech_mute_state != "idle":
            return True

        # Mute if bot is speaking and current node doesn't allow interruption
        if self._bot_is_speaking and self._current_node:
            # If we should not allow interruption, mute the pipeline
            if not self._current_node.allow_interrupt:
                return True

        return False

    def create_user_idle_handler(self, livekit_exits=None):
        """
        Returns a UserIdleHandler that manages user-idle timeouts with state.
        The handler tracks retry count and handles escalating prompts.

        ``livekit_exits``: the call's ``LiveKitFailureExits``; with it, a
        LIVEKIT call's idle hangup says a fixed goodbye first.
        """
        return engine_callbacks.create_user_idle_handler(self, livekit_exits)

    def create_max_duration_callback(self):
        """
        This callback is called when the call duration exceeds the max duration.
        We use this to send the EndTaskFrame.
        """
        return engine_callbacks.create_max_duration_callback(self)

    def create_generation_started_callback(self):
        """
        This callback is called when a new generation starts.
        This is used to reset the flags that control the flow of the engine.
        """
        return engine_callbacks.create_generation_started_callback(self)

    def create_aggregation_correction_callback(self) -> Callable[[str], str]:
        """Create a callback that corrects corrupted aggregation using reference text."""
        return engine_callbacks.create_aggregation_correction_callback(self)

    def set_context(self, context: LLMContext) -> None:
        """Set the LLM context.

        This allows setting the context after the engine has been created,
        which is useful when the context needs to be created after the engine.
        """
        self.context = context

    def set_task(self, task: PipelineWorker) -> None:
        """Set the pipeline task.

        This allows setting the task after the engine has been created,
        which is useful when the task needs to be created after the engine.
        """
        self.task = task

    def set_audio_config(self, audio_config) -> None:
        """Set the audio configuration for the pipeline."""
        self._audio_config = audio_config

    def set_transport_output(self, transport_output) -> None:
        """Set the transport output processor for direct audio playback.

        Audio queued here bypasses STT and the rest of the pipeline,
        going straight to the caller.
        """
        self._transport_output = transport_output

    def set_failure_state(self, failure_state) -> None:
        """Share the call's failure-exit state: the transfer tool plays its
        announcement out against the playback progress it tracks."""
        self._failure_state = failure_state

    def set_fetch_recording_audio(self, fetch_fn) -> None:
        """Set the recording audio fetcher callback."""
        self._fetch_recording_audio = fetch_fn

    def set_mute_pipeline(self, mute: bool) -> None:
        """Set the pipeline mute state.

        This controls whether user input should be muted via the CallbackUserMuteStrategy.
        When muted, the user's audio input will be blocked.

        Args:
            mute: True to mute user input, False to allow input
        """
        logger.debug(f"Setting pipeline mute state to: {mute}")
        self._mute_pipeline = mute

    async def handle_llm_text_frame(self, text: str):
        """Accumulate LLM text frames to build reference text."""
        self._current_llm_generation_reference_text += text

    def is_call_disposed(self):
        """Check whether a call has been disposed by the engine"""
        return self._call_disposed

    def empty_turn_phase(self) -> str:
        """空輪補話處理器用的通話狀態（end-node-no-reprompt）。

        結束節點且已決定結束 → 補道別；其他路徑已決定結束 → 不補；其餘（含停在
        結束節點但未結束，例如轉移中途出錯）照對話中的規則。
        """
        if not self._call_disposed:
            return PHASE_CONVERSATION
        if self._current_node is not None and self._current_node.is_end:
            return PHASE_END_NODE
        return PHASE_ENDING

    async def get_gathered_context(self) -> dict:
        """Get the gathered context including extracted variables."""
        return self._gathered_context.copy()

    async def _open_mcp_sessions(self) -> None:
        """Connect every *enabled* MCP-category tool referenced by a node.

        Failures degrade (session marked unavailable); never raises.

        The enabled-set filter here is not redundant with the one in
        ``CustomToolManager`` (review B-3). This is a **third**
        ``get_tools_by_uuids`` path and it runs first: it dials the ``url``
        out of ``tool.definition`` with the tool's credential attached, at
        call start, before any node advertises anything. Filtering only at
        advertisement/registration would leave the connection — and the
        credential — already made to a host the canon never allowed. With
        ``mcp`` off the enabled set (the delivered canon allows ``end_call``
        and ``transfer_call``) nothing here should open at all, and C5's
        "MCP is blocked at call time" claim rests on this check, not on the
        two downstream ones.

        When the canon lists ``mcp`` under ``restricted_tool_types`` (kb-service
        D4), each tool is further compared with the fixed kb definition and at
        most one is opened; a refused tool gets no session and is therefore
        neither advertised nor registered downstream.
        """
        from api.services.kb_tool import runtime as kb_runtime
        from api.services.workflow.tools.mcp_tool import (
            McpDefinitionError,
            validate_mcp_definition,
        )

        try:
            tool_uuids: set[str] = set()
            for node in self.workflow.nodes.values():
                for tu in getattr(node, "tool_uuids", None) or []:
                    tool_uuids.add(tu)
            if not tool_uuids:
                return

            organization_id = await self._get_organization_id()
            if not organization_id:
                logger.warning("Cannot open MCP sessions: organization_id missing")
                return

            tools = await db_client.get_tools_by_uuids(
                list(tool_uuids), organization_id
            )
            allowed_categories = allowed_tool_categories_or_none()
            restricted_admitted = 0
            for tool in tools:
                if tool.category != ToolCategory.MCP.value:
                    continue
                # ``None`` = canon unreadable = open nothing, same fail-closed
                # direction the registration paths take. The per-tool deny line
                # is only for the "canon says no" case; the unreadable case has
                # already logged ``scope.canon_unavailable`` once, and emitting
                # both would make a mount failure look like a policy decision.
                if (
                    allowed_categories is None
                    or tool.category not in allowed_categories
                ):
                    if allowed_categories is not None:
                        log_scope_denied_tool(tool.category, tool.name)
                    continue
                try:
                    cfg = validate_mcp_definition(tool.definition)
                except McpDefinitionError as e:
                    logger.warning(
                        f"Skipping MCP tool '{tool.name}' ({tool.tool_uuid}): "
                        f"invalid definition: {e}"
                    )
                    continue

                credential = None
                if cfg["credential_uuid"]:
                    try:
                        credential = await db_client.get_credential_by_uuid(
                            cfg["credential_uuid"], organization_id
                        )
                    except Exception as e:
                        logger.warning(
                            f"MCP tool '{tool.name}': credential fetch failed: {e}"
                        )
                        continue

                restricted = allowed_categories.is_restricted(tool.category)
                if restricted:
                    if not kb_runtime.admit_for_session(
                        tool,
                        cfg,
                        credential,
                        admitted_so_far=restricted_admitted,
                        event_context=self.trust_event_context(),
                    ):
                        continue
                    restricted_admitted += 1

                session = McpToolSession(
                    tool_uuid=tool.tool_uuid,
                    tool_name=tool.name,
                    url=cfg["url"],
                    credential=credential,
                    tools_filter=cfg["tools_filter"],
                    timeout_secs=cfg["timeout_secs"],
                    sse_read_timeout_secs=cfg["sse_read_timeout_secs"],
                )
                await session.start()
                self._mcp_sessions[tool.tool_uuid] = session
                if restricted:
                    kb_runtime.warn_if_tool_missing(tool, session)
        except Exception as e:
            logger.warning(
                f"Failed to open MCP sessions; call proceeds without MCP tools: {e}",
                exc_info=True,
            )

    async def resolve_transfer_call_config(self) -> dict | None:
        """Return the workflow's ``transfer_call`` tool config, or None if absent.

        Single source of truth for the cold-transfer target shared by the LLM
        voice tool and the press-0 DTMF gate (lookup shared with the engine-less
        capacity overflow chain — see :mod:`transfer_call_config`).

        **Never raises** (ccp#7 D4). The lookup reads the database; without a
        guard a Postgres blip during pipeline setup propagated out of
        ``resolve_press0_gate`` and aborted the whole call build — dead air for
        the caller, C4's one forbidden shape, on a trigger that needs no
        abnormal operation. The guard lives here, in the one function every
        caller goes through, not per call site: the capacity gate and the
        mid-call safetynet had each wrapped their own lookup, press-0 had not,
        and a per-site wrap is exactly what misses the next call site. Failure
        degrades to ``None`` — "no transfer gate", the same value the quiet
        no-tool branch returns, with ``transfer_config_lookup_failed`` set so a
        consumer can still tell the two apart — but is **not** quiet: it emits
        ``transfer.config_unvalidatable`` (windowed, like the capacity gate's
        lookup failure — a DB blip during a burst must not page per call) and
        records an outcome so the degraded call does not read as a clean
        completion.
        """
        try:
            organization_id = await self._get_organization_id()
            if not organization_id:
                # Same verdict as the capacity gate's "workflow has no
                # organization" (round-2 M3): an org-less run cannot resolve
                # its config, and that is unresolved, not "no transfer tool".
                return await self._transfer_config_unresolved(
                    "workflow run has no organization"
                )

            from api.services.pipecat.transfer_call_config import (
                find_transfer_call_config,
            )

            return await find_transfer_call_config(self.workflow, organization_id)
        except Exception as e:
            # The traceback stays available at DEBUG; the warning line below
            # carries the class name only (ORM / asyncpg reprs can carry the
            # DSN, and this fires once per call during an outage).
            logger.opt(exception=e).debug("transfer config lookup traceback")
            return await self._transfer_config_unresolved(
                f"lookup failed ({type(e).__name__})"
            )

    def setup_transfer_config(self) -> tuple[Optional[dict], bool]:
        """``(config, lookup_failed)`` from call setup, never looked up again.

        Not noted yet reads as a failed lookup: a LIVEKIT run always resolves
        it while the pipeline is built (``resolve_press0_gate``), so the
        opening never runs ahead of it.
        """
        if self._setup_transfer_config is None:
            return None, True
        return self._setup_transfer_config

    async def _transfer_config_unresolved(self, why: str) -> None:
        """Report an unresolvable transfer config and degrade to ``None``.

        Sets ``transfer_config_lookup_failed`` (sticky for the engine's life —
        press-0 at pipeline setup is its only reader today; a consumer added
        after a successful retry would read a stale True), emits the windowed
        event and records the outcome. Never raises.
        """
        self._transfer_config_lookup_failed = True
        logger.warning(
            f"transfer config unresolved ({why}); degrading to no transfer gate "
            f"(ccp#7 D4)"
        )
        try:
            from api.services.observability.call_events import emit
            from api.services.observability.call_outcome import record_call_outcome

            emit(
                "transfer.config_unvalidatable",
                room_name=self._room_name or "",
                reason=f"transfer config unresolved ({why}); degrading to no "
                f"transfer gate (ccp#7 D4)",
                workflow_run_id=self._workflow_run_id,
            )
            await record_call_outcome(
                self,
                self._workflow_run_id,
                outcome="transfer_failed:config_unresolvable",
            )
        except Exception as report_error:  # noqa: BLE001 - never raises (C4)
            logger.warning(
                f"transfer config failure could not be reported "
                f"({type(report_error).__name__})"
            )
        return None

    async def close_mcp_sessions(self) -> None:
        """Close all open MCP tool sessions.

        Each session's anyio scopes live in that session's own owner task
        (McpToolSession.start), so this may run from any task; it is invoked
        where the call's lifetime ends (_run_pipeline's finally and the
        text-chat runner).
        """
        for tool_uuid, session in list(self._mcp_sessions.items()):
            try:
                await session.close()
            except Exception as e:
                logger.warning(f"Error closing MCP session {tool_uuid}: {e}")
        self._mcp_sessions = {}

    async def cleanup(self):
        """Clean up engine resources on disconnect.

        MCP tool sessions are closed by close_mcp_sessions(), not here.
        """
        # Cancel any pending timeout tasks
        if (
            self._user_response_timeout_task
            and not self._user_response_timeout_task.done()
        ):
            self._user_response_timeout_task.cancel()

        # Cancel any in-flight background summarization.
        if self._context_summarization_manager:
            await self._context_summarization_manager.cleanup()
