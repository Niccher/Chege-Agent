import asyncio
from datetime import datetime, timedelta, timezone
import json
import re
import time
from typing import Any, Dict
import uuid
import httpx
from sqlmodel import Session, select

from chege_agent.agent.approval_engine import ApprovalEngine
from chege_agent.agent.context import ContextBuilder
from chege_agent.agent.loop_guard import LoopGuard, StalledExecutionError, ThinkingLoopGuard
from chege_agent.core.logging import get_logger
from chege_agent.db.database import get_db_engine
from chege_agent.db.models import Message, Project, Run, Session as DBSession, ToolCall, utc_now
from chege_agent.events.manager import get_event_manager
from chege_agent.providers.base import InternalMessage, ModelOptions, Provider, normalize_tool_calls
from chege_agent.tools import governance
from chege_agent.tools.base import ToolContext
from chege_agent.tools.registry import get_tool_registry

logger = get_logger("agent.run_manager")


def _elapsed_ms_since(started_at: datetime | None) -> int:
    """Return elapsed wall-clock milliseconds for timezone-aware/naive runs."""
    if started_at is None:
        return 0
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    return max(0, int((utc_now() - started_at).total_seconds() * 1000))


class RunManager:
    """
    Supervises asynchronous execution of agent runs (AGT-05), supporting real-time SSE,
    loop protection (AGT-03), context budgeting (CTX-01), and approval pauses (AGT-07).
    """

    def __init__(self, provider: Provider, sandbox_factory: Any):
        self.provider = provider
        self.sandbox_factory = sandbox_factory
        self.registry = get_tool_registry()
        self.event_mgr = get_event_manager()
        self._active_tasks: Dict[str, asyncio.Task] = {}
        self._cancel_events: Dict[str, asyncio.Event] = {}
        # Provider instance actually used per run, so an approval resume reuses
        # the same instance instead of constructing a new (possibly real) one.
        self._providers: Dict[str, Any] = {}
        # Optional per-run thinking override ('on'/'off'/None), preserved across
        # approval pauses and ask_user replies.
        self._think_overrides: Dict[str, bool | None] = {}
        # Tracks runs that modified workspace files (including during continue_run)
        # so Auto-Verify fires reliably across approval pauses.
        self._modified_runs: set[str] = set()

    def is_running(self, run_id: str) -> bool:
        return run_id in self._active_tasks and not self._active_tasks[run_id].done()

    def has_active_run_for_project(self, project_slug: str) -> bool:
        """Return True if any active background run belongs to `project_slug`."""
        active_ids = [rid for rid, t in list(self._active_tasks.items()) if not t.done()]
        if not active_ids:
            return False
        engine = get_db_engine()
        with Session(engine) as db:
            for rid in active_ids:
                run = db.get(Run, rid)
                if not run:
                    continue
                sess = db.get(DBSession, run.session_id)
                if not sess:
                    continue
                proj = db.get(Project, sess.project_id)
                if proj and proj.slug == project_slug:
                    return True
        return False

    async def cancel_run(self, run_id: str) -> bool:
        """Cancel an active run (AGT-05)."""
        if run_id in self._cancel_events:
            self._cancel_events[run_id].set()

        engine = get_db_engine()
        with Session(engine, expire_on_commit=False) as db:
            run = db.get(Run, run_id)
            if run and run.status in ("running", "awaiting_approval", "awaiting_input"):
                run.status = "cancelled"
                run.completed_at = utc_now()
                run.duration_ms = _elapsed_ms_since(run.created_at)
                db.add(run)
                db.commit()
                self._providers.pop(run_id, None)
                self._think_overrides.pop(run_id, None)
                self._modified_runs.discard(run_id)
                await self.event_mgr.emit(db, run_id, "run.cancelled", {"run_id": run_id})
                logger.info(f"Run {run_id} cancelled.")
                return True
        return False

    async def start_run(
        self,
        run_id: str,
        session_id: str,
        user_prompt: str,
        model_name: str,
        max_steps: int = 50,
        policy_mode: str = "auto_edit",
        provider_name: str | None = None,
        think: bool | None = None,
        attachments: list[dict] | None = None,
    ) -> None:
        """Launch background run task with optional provider override (MDL-01)."""
        cancel_evt = asyncio.Event()
        self._cancel_events[run_id] = cancel_evt
        if think is not None:
            self._think_overrides[run_id] = think

        task = asyncio.create_task(
            self._execute_loop(
                run_id=run_id,
                session_id=session_id,
                user_prompt=user_prompt,
                model_name=model_name,
                max_steps=max_steps,
                policy_mode=policy_mode,
                cancel_evt=cancel_evt,
                provider_name=provider_name,
                think=think,
                attachments=attachments,
            )
        )
        self._active_tasks[run_id] = task

    async def resume_run(
        self,
        run_id: str,
        *,
        provider_name: str | None = None,
        model_name: str | None = None,
        policy_mode: str | None = None,
        max_steps: int | None = None,
    ) -> str:
        """Resume a cancelled, failed, or interrupted run by launching a continuation run.

        Repairs any orphaned assistant tool_calls in the session history so strict
        provider APIs (Gemini, OpenAI, Anthropic) never reject the resumed context.
        """
        from chege_agent.core.config import get_settings

        settings = get_settings()
        engine = get_db_engine()
        with Session(engine, expire_on_commit=False) as db:
            prev = db.get(Run, run_id)
            if not prev:
                raise KeyError(f"Run {run_id} not found.")
            if prev.status not in ("cancelled", "failed", "interrupted"):
                raise ValueError(
                    f"Run {run_id} has status '{prev.status}' and cannot be resumed. "
                    "Only cancelled, failed, or interrupted runs can be resumed."
                )

            # Repair orphaned assistant tool_calls lacking matching tool results
            # across the session, placing each synthetic tool message right after
            # its assistant message in chronological order.
            msgs = db.exec(
                select(Message)
                .where(Message.session_id == prev.session_id)
                .order_by(Message.created_at.asc())
            ).all()
            answered_ids = {m.tool_call_id for m in msgs if m.role == "tool" and m.tool_call_id}
            for m in msgs:
                if m.role == "assistant" and m.tool_calls_json:
                    try:
                        tcs = json.loads(m.tool_calls_json)
                    except Exception:
                        tcs = []
                    offset_us = 1
                    for tc in tcs:
                        if not isinstance(tc, dict):
                            continue
                        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                        tc_name = (fn.get("name") if isinstance(fn, dict) else None) or "tool"
                        tc_id = tc.get("id") or tc_name
                        if tc_id and tc_id not in answered_ids:
                            answered_ids.add(tc_id)
                            base_ts = m.created_at or utc_now()
                            db.add(
                                Message(
                                    session_id=prev.session_id,
                                    role="tool",
                                    tool_name=tc_name,
                                    tool_call_id=tc_id,
                                    content="Interrupted before completion — inspect workspace state and continue.",
                                    created_at=base_ts + timedelta(microseconds=offset_us),
                                )
                            )
                            offset_us += 1

            if provider_name:
                effective_provider = provider_name
            elif model_name and prev.model and model_name != prev.model:
                # Caller switched models without specifying a provider (e.g. Default
                # provider selected before provider metadata loaded): prefer the active
                # default provider rather than pairing a new model with prev.provider.
                effective_provider = settings.default_provider or prev.provider
            else:
                effective_provider = prev.provider or settings.default_provider
            effective_model = model_name or prev.model or "qwen2.5-coder:latest"
            effective_policy = policy_mode or prev.policy_mode or "auto_edit"
            effective_max_steps = max_steps or settings.max_steps

            new_run = Run(
                session_id=prev.session_id,
                model=effective_model,
                provider=effective_provider,
                policy_mode=effective_policy,
                status="running",
            )
            db.add(new_run)
            db.commit()
            db.refresh(new_run)
            new_run_id = new_run.id
            session_id = prev.session_id

        continuation_prompt = (
            "Continue from where the previous run was interrupted. "
            "Check what is already in the workspace and complete the remaining work "
            "without repeating already-finished steps."
        )
        await self.start_run(
            run_id=new_run_id,
            session_id=session_id,
            user_prompt=continuation_prompt,
            model_name=effective_model,
            max_steps=effective_max_steps,
            policy_mode=effective_policy,
            provider_name=effective_provider,
        )
        return new_run_id

    def _parse_text_tool_calls(self, content: str) -> list[dict]:
        """Strict text protocol parsing for models in text mode (AGT-06, SEC-05).

        Supports explicit `<tool_call>...</tool_call>` blocks first, and falls
        back to a single standalone JSON object (bare or inside one fenced
        ```json``` block) ONLY when the entire assistant message is that single
        object and `"name"` matches a registered tool.
        """
        calls = []
        pattern = r"<tool_call>\s*(.*?)\s*</tool_call>"
        for match in re.finditer(pattern, content, re.DOTALL):
            raw_json = match.group(1).strip()
            try:
                data, _ = json.JSONDecoder().raw_decode(raw_json)
                if isinstance(data, dict) and "name" in data and "arguments" in data:
                    calls.append({
                        "id": f"tc_{len(calls) + 1}",
                        "function": {"name": data["name"], "arguments": data["arguments"]}
                    })
            except Exception:
                continue
        if calls:
            return calls

        # Safe fallback for local models (e.g. qwen2.5-coder:7b on Ollama) that
        # omit <tool_call> wrappers and emit raw or fenced JSON tool-call objects
        # anywhere in the response (before or after short prose). Strictly require
        # exact tool-call keys and a registered tool name to avoid false positives.
        stripped = (content or "").strip()
        if not stripped or "{" not in stripped:
            return []

        decoder = json.JSONDecoder()
        fallback_calls = []
        pos = 0
        n = len(stripped)
        while pos < n:
            brace_idx = stripped.find("{", pos)
            if brace_idx == -1:
                break
            try:
                data, end_pos = decoder.raw_decode(stripped, brace_idx)
            except Exception:
                pos = brace_idx + 1
                continue
            if (
                isinstance(data, dict)
                and set(data.keys()) <= {"name", "arguments", "id"}
                and isinstance(data.get("name"), str)
                and isinstance(data.get("arguments"), dict)
                and self.registry.get(data["name"]) is not None
            ):
                fallback_calls.append({
                    "id": str(data.get("id") or f"tc_{len(fallback_calls) + 1}"),
                    "function": {"name": data["name"], "arguments": data["arguments"]},
                })
                pos = end_pos
            else:
                pos = brace_idx + 1
        return fallback_calls

    async def _execute_loop(
        self,
        run_id: str,
        session_id: str,
        user_prompt: str | None,
        model_name: str,
        max_steps: int,
        policy_mode: str,
        cancel_evt: asyncio.Event,
        provider_name: str | None = None,
        think: bool | None = None,
        attachments: list[dict] | None = None,
    ) -> None:
        from chege_agent.providers.factory import get_provider
        # Reuse the provider chosen at run start (important for approval
        # resumes and for injected test providers). Only resolve a new one on
        # the first pass for this run.
        active_provider = self._providers.get(run_id)
        if active_provider is None:
            active_provider = get_provider(provider_name) if provider_name else self.provider
            self._providers[run_id] = active_provider
        engine = get_db_engine()
        loop_guard = LoopGuard()
        run_started = time.monotonic()
        prompt_tokens = 0
        completion_tokens = 0
        total_thinking_ms = 0

        try:
            with Session(engine, expire_on_commit=False) as db:
                session_rec = db.get(DBSession, session_id)
                if not session_rec:
                    logger.error(f"Session {session_id} not found.")
                    return

                project_rec = db.get(Project, session_rec.project_id)
                if not project_rec:
                    logger.error(f"Project for session {session_id} not found.")
                    return

                run = db.get(Run, run_id)
                if not run:
                    run = Run(id=run_id, session_id=session_id, model=model_name, provider="default")
                    db.add(run)
                    db.commit()

                # Record user prompt (and optional image attachments) if supplied
                if user_prompt or attachments:
                    clean_attachments = [
                        {
                            "path": str(a.get("path", "")),
                            "name": str(a.get("name", "")),
                            "mime_type": str(a.get("mime_type", "application/octet-stream")),
                            "kind": str(a.get("kind") or ("image" if str(a.get("mime_type", "")).startswith("image/") else "document")),
                            "size_bytes": int(a.get("size_bytes") or 0),
                        }
                        for a in (attachments or [])
                        if isinstance(a, dict) and a.get("path")
                    ]
                    user_msg = Message(
                        session_id=session_id,
                        role="user",
                        content=user_prompt or "",
                        media_json=json.dumps(clean_attachments) if clean_attachments else None,
                    )
                    db.add(user_msg)
                    db.commit()

                await self.event_mgr.emit(db, run_id, "run.started", {"run_id": run_id, "model": model_name})
                await self.event_mgr.emit(
                    db, run_id, "run.phase", {"phase": "preparing", "label": "Preparing workspace", "step": 0, "max_steps": max_steps}
                )

                from chege_agent.core.config import get_settings
                settings = get_settings()
                workspace_root = settings.project_root(project_rec.slug)
                workspace_root.mkdir(parents=True, exist_ok=True)
                deadline = time.monotonic() + settings.run_timeout_seconds

                # Automatic pre-run checkpoint: every mutating tool that follows
                # can be undone with POST /api/v1/runs/{id}/revert.
                from chege_agent.agent.checkpoints import CheckpointManager
                CheckpointManager.create_checkpoint(workspace_root, run_id, project_rec.id, db)

                sandbox = self.sandbox_factory(workspace_root, project_rec.slug)
                if hasattr(sandbox, "set_context"):
                    sandbox.set_context(session_id=session_id, run_id=run_id)
                project_id = project_rec.id
                project_slug = project_rec.slug
                verify_attempts = 0

            for step in range(max_steps):
                if cancel_evt.is_set():
                    with Session(engine, expire_on_commit=False) as db:
                        run = db.get(Run, run_id)
                        if run and run.status == "running":
                            run.status = "cancelled"
                            run.completed_at = utc_now()
                            run.duration_ms = _elapsed_ms_since(run.created_at)
                            db.add(run)
                            db.commit()
                            await self.event_mgr.emit(db, run_id, "run.cancelled", {"status": "cancelled"})
                    return


                with Session(engine, expire_on_commit=False) as db:
                    # Refresh session and project records
                    session_rec = db.get(DBSession, session_id)
                    project_rec = db.get(Project, session_rec.project_id)
                    history = list(
                        db.exec(
                            select(Message)
                            .where(Message.session_id == session_id)
                            .order_by(Message.created_at.asc())
                        ).all()
                    )

                    await self.event_mgr.emit(
                        db, run_id, "run.phase",
                        {"phase": "planning", "label": f"Planning step {step + 1} of {max_steps}", "step": step + 1, "max_steps": max_steps},
                    )

                    # Only enabled tools are advertised to the model. Tool
                    # schemas are measured and subtracted before history is
                    # built, preventing the 12k-prompt / 4k-server mismatch.
                    enabled = governance.enabled_tool_names(db)
                    tool_schemas = self.registry.get_schemas(enabled)
                    tool_tokens = len(json.dumps(tool_schemas)) // 4 + 8 * len(tool_schemas)

                    target_provider = (provider_name or settings.default_provider or "").lower()
                    num_ctx = settings.ollama_num_ctx if target_provider == "ollama" else settings.default_context_window
                    # Architectural Rationale:
                    # Models require token headroom to generate thinking traces and structured tool call arguments.
                    # Without an explicit completion reserve, prompt assembly could consume 100% of the context budget,
                    # leading to truncated JSON arguments, missing closing braces, or abrupt OOM/abort errors from the inference engine.
                    # Clamping between 512 and 2048 guarantees adequate output budget for compact contexts (e.g. 4k)
                    # while preventing excessive reservation from starving input history in large contexts (e.g. 32k+).
                    reserve = max(512, min(2048, settings.default_context_window // 8))
                    stored_think = self._think_overrides.get(run_id)
                    effective_think = (
                        think
                        if think is not None
                        else (stored_think if stored_think is not None else settings.ollama_think)
                    )
                    eff_temp = settings.default_temperature
                    eff_top_p = settings.default_top_p
                    eff_top_k = settings.default_top_k
                    eff_repeat_penalty = settings.default_repeat_penalty
                    # Qwen3 / QwQ thinking mode enters repetition loops at greedy/low temperature (0.0-0.2).
                    # Apply Qwen3's recommended thinking sampling unless thinking is explicitly disabled.
                    model_lc = (model_name or "").lower()
                    if effective_think is not False and ("qwen3" in model_lc or "qwq" in model_lc):
                        if eff_temp < 0.5:
                            eff_temp = 0.6
                        eff_top_p = max(eff_top_p, 0.95)
                        eff_top_k = eff_top_k or 20
                        eff_repeat_penalty = max(eff_repeat_penalty, 1.15)
                    options = ModelOptions(
                        num_ctx=num_ctx,
                        temperature=eff_temp,
                        top_p=eff_top_p,
                        keep_alive=settings.ollama_keep_alive,
                        repeat_penalty=eff_repeat_penalty,
                        top_k=eff_top_k,
                        ollama_think=effective_think,
                    )

                    ctx_builder = ContextBuilder(
                        workspace_root, project_rec, session_rec,
                        max_budget=settings.default_context_window,
                    )
                    system_prompt = ctx_builder.build_system_prompt(use_native_tools=bool(tool_schemas))

                    # Auto-compaction: when unsummarized history exceeds ~75% of
                    # available history budget, summarize the oldest ~50% of turns.
                    from chege_agent.agent.compaction import (
                        compact_session_history,
                        find_compaction_split,
                        slice_unsummarized,
                    )
                    from chege_agent.agent.context import estimate_tokens

                    unsummarized = slice_unsummarized(history, session_rec.summary_up_to_message_id)
                    avail_history_budget = max(
                        512,
                        settings.default_context_window - reserve - tool_tokens - estimate_tokens(system_prompt),
                    )
                    unsummarized_tokens = sum(estimate_tokens(m.content or "") for m in unsummarized)
                    if unsummarized_tokens > int(avail_history_budget * 0.75):
                        split_idx = find_compaction_split(unsummarized)
                        if split_idx > 0:
                            await self.event_mgr.emit(
                                db, run_id, "run.phase",
                                {"phase": "compacting", "label": "Compacting conversation history", "step": step + 1, "max_steps": max_steps},
                            )
                            to_compact = unsummarized[:split_idx]
                            new_summary = await compact_session_history(
                                provider=active_provider,
                                model_name=model_name,
                                to_compact=to_compact,
                                prior_summary=session_rec.summary_text or "",
                            )
                            session_rec.summary_text = new_summary
                            session_rec.summary_up_to_message_id = to_compact[-1].id
                            db.add(session_rec)
                            db.commit()
                            db.refresh(session_rec)

                    assembled = ctx_builder.assemble_messages(
                        history, system_prompt, reserve_for_completion=reserve, tool_tokens=tool_tokens
                    )

                    # Stream model response with a cumulative run deadline.
                    accumulated_content = []
                    accumulated_thinking = []
                    streamed_tool_calls = []
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(
                            f"Run exceeded its {settings.run_timeout_seconds}s time limit. "
                            "Increase 'Run timeout' in Settings or reduce the task."
                        )

                    await self.event_mgr.emit(
                        db, run_id, "run.phase",
                        {"phase": "model", "label": "Waiting for the model", "step": step + 1, "max_steps": max_steps},
                    )

                    step_started = time.monotonic()
                    thinking_started: float | None = None
                    thinking_ended: float | None = None
                    first_token_at: float | None = None
                    gen_started: float | None = None
                    gen_ended: float | None = None
                    last_phase = "Waiting for first token"
                    provider_label = provider_name or settings.default_provider

                    async def _record_failure(exc: Exception, *, is_run_timeout: bool) -> None:
                        now_m = time.monotonic()
                        is_provider_timeout = (not is_run_timeout) and isinstance(exc, httpx.TimeoutException)
                        if is_run_timeout:
                            failure_kind = "run_timeout"
                            timeout_limit_ms: int | None = int(settings.run_timeout_seconds * 1000)
                            timeout_setting: str | None = "run_timeout_seconds"
                        elif is_provider_timeout:
                            failure_kind = "provider_timeout"
                            timeout_limit_ms = int(settings.provider_timeout_seconds * 1000)
                            timeout_setting = "provider_timeout_seconds"
                        else:
                            failure_kind = "provider_error"
                            timeout_limit_ms = None
                            timeout_setting = None

                        step_elapsed_ms = max(0, int((now_m - step_started) * 1000))
                        first_token_wait_ms = max(
                            0, int(((first_token_at if first_token_at is not None else now_m) - step_started) * 1000)
                        )
                        fail_reasoning_ms = (
                            max(0, int((thinking_ended - thinking_started) * 1000))
                            if thinking_started is not None and thinking_ended is not None
                            else 0
                        )
                        fail_generation_ms = (
                            max(0, int((gen_ended - gen_started) * 1000))
                            if gen_started is not None and gen_ended is not None
                            else 0
                        )
                        partial_thinking = "".join(accumulated_thinking)
                        partial_content = "".join(accumulated_content)

                        run = db.get(Run, run_id)
                        run.status = "failed"
                        run.completed_at = utc_now()
                        elapsed_ms = _elapsed_ms_since(run.created_at)
                        run.duration_ms = elapsed_ms
                        run.prompt_tokens = prompt_tokens
                        run.completion_tokens = completion_tokens
                        db.add(run)

                        if is_run_timeout:
                            detail = str(exc).strip() or f"Run exceeded its {settings.run_timeout_seconds}s time limit"
                        else:
                            detail = str(exc).strip() or f"{type(exc).__name__}: provider request failed or timed out"

                        failure_payload = {
                            "run_id": run_id,
                            "error": detail,
                            "failure_kind": failure_kind,
                            "provider": provider_label,
                            "model": model_name,
                            "step": step + 1,
                            "max_steps": max_steps,
                            "last_phase": last_phase,
                            "elapsed_ms": elapsed_ms,
                            "step_elapsed_ms": step_elapsed_ms,
                            "timeout_limit_ms": timeout_limit_ms,
                            "timeout_setting": timeout_setting,
                            "first_token_wait_ms": first_token_wait_ms,
                            "reasoning_ms": fail_reasoning_ms,
                            "generation_ms": fail_generation_ms,
                            "partial_thinking": partial_thinking,
                            "partial_content": partial_content,
                            "prompt_tokens": prompt_tokens,
                            "completion_tokens": completion_tokens,
                        }

                        from chege_agent.db.models import Notification

                        db.add(
                            Message(
                                session_id=session_id,
                                role="assistant",
                                content=partial_content or "",
                                thinking=partial_thinking or None,
                                thinking_ms=fail_reasoning_ms or None,
                                metrics_json=json.dumps({
                                    "failure": failure_payload,
                                    "thinking_ms": fail_reasoning_ms,
                                }),
                            )
                        )
                        notif_title = (
                            "Run Timeout"
                            if failure_kind == "run_timeout"
                            else "Provider Timeout"
                            if failure_kind == "provider_timeout"
                            else "Provider Error"
                        )
                        db.add(
                            Notification(
                                title=notif_title,
                                message=detail,
                                kind="warning" if is_run_timeout or is_provider_timeout else "danger",
                                source="run_manager",
                                page="/app",
                                project_slug=project_rec.slug,
                                session_id=session_id,
                                run_id=run_id,
                                details_json=json.dumps(failure_payload),
                            )
                        )
                        db.commit()

                        await self.event_mgr.emit(db, run_id, "run.failed", failure_payload)

                    thinking_loop_reason: str | None = None
                    for attempt in range(2):
                        thinking_guard = ThinkingLoopGuard()
                        attempt_messages = assembled
                        attempt_options = options
                        if attempt == 1:
                            # Retry concisely with thinking disabled after a thinking loop was detected.
                            attempt_options = ModelOptions(
                                num_ctx=options.num_ctx,
                                temperature=min(options.temperature, 0.3),
                                top_p=options.top_p,
                                keep_alive=options.keep_alive,
                                repeat_penalty=max(options.repeat_penalty or 1.1, 1.15),
                                top_k=options.top_k,
                                ollama_think=False,
                            )
                            no_think_suffix = " /no_think" if "qwen3" in model_lc else ""
                            attempt_messages = list(assembled) + [
                                InternalMessage(
                                    role="system",
                                    content=(
                                        "Your previous internal reasoning entered a repetitive loop. "
                                        "Do NOT deliberate further. Emit the exact tool call or concise final answer immediately."
                                        + no_think_suffix
                                    ),
                                )
                            ]
                            await self.event_mgr.emit(
                                db, run_id, "run.phase",
                                {
                                    "phase": "model",
                                    "label": "Thinking loop detected — retrying concisely",
                                    "step": step + 1,
                                    "max_steps": max_steps,
                                },
                            )

                        thinking_loop_reason = None
                        try:
                            async with asyncio.timeout(max(1.0, deadline - time.monotonic())):
                                async for chunk in active_provider.stream_chat(
                                    model=model_name,
                                    messages=attempt_messages,
                                    tools=tool_schemas,
                                    options=attempt_options,
                                ):
                                    if cancel_evt.is_set():
                                        break

                                    if chunk.delta_content:
                                        now = time.monotonic()
                                        if first_token_at is None:
                                            first_token_at = now
                                        if thinking_started is not None and (thinking_ended is None or thinking_ended <= thinking_started):
                                            thinking_ended = now
                                        if gen_started is None:
                                            gen_started = now
                                        gen_ended = now
                                        last_phase = "Streaming response"
                                        accumulated_content.append(chunk.delta_content)
                                        await self.event_mgr.emit(
                                            db, run_id, "message.delta", {"content": chunk.delta_content}
                                        )

                                    if chunk.delta_thinking:
                                        now = time.monotonic()
                                        if first_token_at is None:
                                            first_token_at = now
                                        if thinking_started is None:
                                            thinking_started = now
                                        thinking_ended = now
                                        last_phase = "Streaming reasoning"
                                        accumulated_thinking.append(chunk.delta_thinking)
                                        await self.event_mgr.emit(
                                            db, run_id, "thinking.delta", {"thinking": chunk.delta_thinking}
                                        )
                                        if attempt == 0:
                                            loop_hit = thinking_guard.feed(
                                                chunk.delta_thinking,
                                                elapsed_seconds=now - thinking_started,
                                            )
                                            if loop_hit:
                                                thinking_loop_reason = loop_hit
                                                logger.warning(
                                                    f"Run {run_id} step {step + 1}: {loop_hit}; interrupting thinking and retrying concisely."
                                                )
                                                break

                                    if chunk.prompt_tokens:
                                        prompt_tokens = max(prompt_tokens, int(chunk.prompt_tokens))
                                    if chunk.completion_tokens:
                                        completion_tokens = max(completion_tokens, int(chunk.completion_tokens))

                                    if chunk.tool_calls:
                                        now = time.monotonic()
                                        if first_token_at is None:
                                            first_token_at = now
                                        if thinking_started is not None and (thinking_ended is None or thinking_ended <= thinking_started):
                                            thinking_ended = now
                                        if gen_started is None:
                                            gen_started = now
                                        gen_ended = now
                                        last_phase = "Receiving tool calls"
                                        streamed_tool_calls.extend(chunk.tool_calls)
                        except TimeoutError as e:
                            logger.warning(f"Run {run_id} timed out ({provider_label}/{model_name}) [{type(e).__name__}]: {e}")
                            await _record_failure(e, is_run_timeout=True)
                            return
                        except Exception as e:
                            logger.error(f"Provider inference failed ({provider_label}/{model_name}) [{type(e).__name__}]: {e}")
                            await _record_failure(e, is_run_timeout=False)
                            return

                        if thinking_loop_reason and attempt == 0 and not cancel_evt.is_set() and not streamed_tool_calls and not accumulated_content:
                            accumulated_thinking.append(
                                f"\n\n[Thinking interrupted: {thinking_loop_reason} — retried concisely]"
                            )
                            continue
                        break

                    if thinking_started is not None and (thinking_ended is None or thinking_ended <= thinking_started):
                        thinking_ended = time.monotonic()

                    await self.event_mgr.emit(
                        db, run_id, "run.phase",
                        {"phase": "working", "label": "Reviewing the response", "step": step + 1, "max_steps": max_steps},
                    )

                    full_content = "".join(accumulated_content)
                    full_thinking = "".join(accumulated_thinking)

                    # Check for tool calls (native or text protocol fallback)
                    effective_tool_calls = streamed_tool_calls or self._parse_text_tool_calls(full_content)

                    if not effective_tool_calls:
                        # Auto-Verify hook: if the project configured a verify_command and
                        # files were modified in this run, run it in the sandbox before completing.
                        verify_cmd = ""
                        verify_max_retries = 2
                        try:
                            proj_cfg = json.loads(project_rec.settings_json or "{}")
                            if isinstance(proj_cfg, dict):
                                verify_cmd = str(proj_cfg.get("verify_command") or "").strip()
                                verify_max_retries = max(1, min(int(proj_cfg.get("verify_max_retries") or 2), 3))
                        except (ValueError, TypeError):
                            pass

                        if verify_cmd and (run_id in self._modified_runs) and verify_attempts < verify_max_retries:
                            from chege_agent.security.scrubber import scrub_secrets

                            await self.event_mgr.emit(
                                db, run_id, "run.phase",
                                {"phase": "verifying", "label": f"Verifying: {verify_cmd[:60]}", "step": step + 1, "max_steps": max_steps},
                            )
                            v_code, v_out, v_err = await sandbox.execute(verify_cmd, timeout=120)
                            v_combined = scrub_secrets(
                                "\n".join(p for p in (v_out.strip(), v_err.strip()) if p)
                            )[:3000]
                            passed = (v_code == 0)
                            await self.event_mgr.emit(
                                db, run_id, "run.verified",
                                {"passed": passed, "command": verify_cmd, "exit_code": v_code, "output": v_combined[:500]},
                            )
                            if not passed:
                                verify_attempts += 1
                                self._modified_runs.discard(run_id)
                                if full_content:
                                    db.add(Message(
                                        session_id=session_id,
                                        role="assistant",
                                        content=full_content,
                                        thinking=full_thinking if full_thinking else None,
                                    ))
                                db.add(Message(
                                    session_id=session_id,
                                    role="system",
                                    content=(
                                        f"AUTO-VERIFY FAILED (attempt {verify_attempts}/{verify_max_retries}) "
                                        f"for `{verify_cmd}` (exit code {v_code}):\n{v_combined}\n\n"
                                        "Inspect and fix the failing issues before concluding."
                                    ),
                                ))
                                db.commit()
                                continue

                        # Model finished reasoning and returned final text response
                        run = db.get(Run, run_id)
                        elapsed_ms = (
                            _elapsed_ms_since(run.created_at)
                            if run is not None
                            else int((time.monotonic() - run_started) * 1000)
                        )
                        step_thinking_ms = (
                            max(1, int((thinking_ended - thinking_started) * 1000))
                            if thinking_started is not None and thinking_ended is not None and full_thinking
                            else 0
                        )
                        total_thinking_ms += step_thinking_ms
                        metrics = {
                            "run_id": run_id,
                            "model": model_name,
                            "duration_ms": elapsed_ms,
                            "thinking_ms": total_thinking_ms,
                            "prompt_tokens": prompt_tokens,
                            "completion_tokens": completion_tokens,
                            "total_tokens": prompt_tokens + completion_tokens,
                        }
                        assistant_msg = Message(
                            session_id=session_id,
                            role="assistant",
                            content=full_content,
                            thinking=full_thinking if full_thinking else None,
                            thinking_ms=step_thinking_ms or None,
                            metrics_json=json.dumps(metrics),
                        )
                        db.add(assistant_msg)
                        run = db.get(Run, run_id)
                        run.status = "completed"
                        run.prompt_tokens = prompt_tokens
                        run.completion_tokens = completion_tokens
                        run.total_tokens = prompt_tokens + completion_tokens
                        run.duration_ms = elapsed_ms
                        run.completed_at = utc_now()
                        db.add(run)
                        db.commit()
                        await self.event_mgr.emit(
                            db, run_id, "run.completed",
                            {"status": "completed", "metrics": metrics},
                        )
                        return

                    # Normalize tool calls before persisting so every call has a unique
                    # non-empty `id` and `type: "function"` matching the `tool` messages
                    # that follow (required by strict OpenAI/DeepSeek/Anthropic/Gemini APIs).
                    effective_tool_calls = normalize_tool_calls(
                        effective_tool_calls,
                        id_prefix=f"call_{uuid.uuid4().hex[:8]}",
                    )

                    # Record assistant message with proposed tool calls
                    step_thinking_ms = (
                        max(1, int((thinking_ended - thinking_started) * 1000))
                        if thinking_started is not None and thinking_ended is not None and full_thinking
                        else 0
                    )
                    total_thinking_ms += step_thinking_ms
                    assistant_msg = Message(
                        session_id=session_id,
                        role="assistant",
                        content=full_content,
                        thinking=full_thinking if full_thinking else None,
                        thinking_ms=step_thinking_ms or None,
                        tool_calls_json=json.dumps(effective_tool_calls),
                    )
                    db.add(assistant_msg)
                    db.commit()

                    await self.event_mgr.emit(
                        db, run_id, "run.phase",
                        {"phase": "evaluating", "label": "Planning tool calls", "step": step + 1, "max_steps": max_steps},
                    )

                    # Build step-scoped ApprovalEngine and ToolContext bound to the active DB session.
                    approval_engine = ApprovalEngine(db, project_id, policy_mode, run_id=run_id)
                    tool_ctx = ToolContext(
                        project_slug=project_slug,
                        workspace_root=workspace_root,
                        session_id=session_id,
                        run_id=run_id,
                        sandbox=sandbox,
                        db=db,
                        provider=active_provider,
                        model_name=model_name,
                        cancel_evt=cancel_evt,
                        deadline=deadline,
                    )

                    # Evaluate approvals and loop guards for each proposed call.
                    # Partition into auto-approved calls (executed now), interactive
                    # user questions (paused in awaiting_input), and calls requiring
                    # user approval (paused in awaiting_approval).
                    pending_proposals = []
                    pending_questions = []
                    auto_approved_calls = []
                    loop_warnings: list[str] = []
                    answered_step_ids: set[str] = set()

                    def _close_unanswered_step_calls(reason: str) -> None:
                        for remaining_tc in effective_tool_calls:
                            rem_id = remaining_tc.get("id")
                            rem_name = (remaining_tc.get("function") or {}).get("name", "tool")
                            if rem_id and rem_id not in answered_step_ids:
                                answered_step_ids.add(rem_id)
                                db.add(Message(
                                    session_id=session_id,
                                    role="tool",
                                    tool_name=rem_name,
                                    tool_call_id=rem_id,
                                    content=reason,
                                ))

                    for tc in effective_tool_calls:
                        fn = tc.get("function", {})
                        fn_name = fn.get("name", "")
                        fn_args = fn.get("arguments", {})
                        tc_id = tc.get("id") or str(fn_name)

                        if isinstance(fn_args, str):
                            try:
                                fn_args = json.loads(fn_args)
                            except Exception:
                                fn_args = {}

                        tool_instance = self.registry.get(fn_name)
                        if not tool_instance:
                            err_msg = Message(
                                session_id=session_id,
                                role="tool",
                                tool_name=fn_name,
                                tool_call_id=tc_id,
                                content=f"ERROR: Unknown tool '{fn_name}'",
                            )
                            answered_step_ids.add(tc_id)
                            db.add(err_msg)
                            db.commit()
                            continue

                        # LoopGuard check (AGT-03)
                        try:
                            warning = loop_guard.record_call(fn_name, fn_args)
                            if warning:
                                loop_warnings.append(warning)
                        except StalledExecutionError as se:
                            _close_unanswered_step_calls(f"ERROR: Execution halted ({se})")
                            run = db.get(Run, run_id)
                            run.status = "stalled"
                            run.completed_at = utc_now()
                            run.duration_ms = _elapsed_ms_since(run.created_at)
                            db.add(run)
                            db.commit()
                            await self.event_mgr.emit(db, run_id, "run.failed", {"error": str(se)})
                            return

                        # Evaluate approval / per-project policy
                        decision = approval_engine.evaluate(tool_instance, fn_args)
                        if decision.denied:
                            denied_record = ToolCall(
                                run_id=run_id,
                                llm_call_id=tc_id,
                                tool_name=fn_name,
                                arguments_json=json.dumps(fn_args),
                                status="rejected",
                                risk=tool_instance.risk.value,
                                error=decision.reason,
                            )
                            db.add(denied_record)
                            answered_step_ids.add(tc_id)
                            db.add(Message(
                                session_id=session_id,
                                role="tool",
                                tool_name=fn_name,
                                tool_call_id=tc_id,
                                content=f"ERROR: {decision.reason}",
                            ))
                            db.commit()
                            continue

                        if decision.requires_approval:
                            pending_record = approval_engine.create_pending_tool_call(
                                run_id, tool_instance, fn_args, llm_call_id=tc_id
                            )
                            pending_proposals.append({
                                "id": pending_record.id,
                                "tool": fn_name,
                                "arguments": fn_args,
                                "risk": tool_instance.risk.value,
                                "reason": decision.reason,
                            })
                        elif fn_name == "ask_user":
                            try:
                                q_args = tool_instance.args_model(**fn_args)
                            except Exception as ex:
                                answered_step_ids.add(tc_id)
                                db.add(Message(
                                    session_id=session_id,
                                    role="tool",
                                    tool_name=fn_name,
                                    tool_call_id=tc_id,
                                    content=f"ERROR: Invalid arguments for ask_user: {ex}",
                                ))
                                db.commit()
                                continue
                            pending_questions.append({
                                "tool": tool_instance,
                                "tc_id": tc_id,
                                "args": q_args.model_dump(),
                                "question": q_args.question,
                                "options": q_args.options,
                                "allow_custom": q_args.allow_custom,
                            })
                        else:
                            auto_approved_calls.append((tool_instance, fn_name, fn_args, tc_id))

                    # Execute all auto-approved tool calls first (even when other calls in the
                    # same turn require approval, so no tool_call_id is left orphaned).
                    for tool_instance, fn_name, fn_args, tc_id in auto_approved_calls:
                        # Execution-time guard: text-protocol tool calls that
                        # were never in the advertised schema must still be
                        # refused when the tool is disabled.
                        if not governance.is_enabled(db, fn_name):
                            answered_step_ids.add(tc_id)
                            db.add(Message(
                                session_id=session_id,
                                role="tool",
                                tool_name=fn_name,
                                tool_call_id=tc_id,
                                content=f"ERROR: Tool '{fn_name}' is disabled in the Tools console.",
                            ))
                            db.commit()
                            continue

                        # Persist every executed call, including auto-approved
                        # calls, so GET /runs/{id} is a complete audit trail.
                        tool_record = ToolCall(
                            run_id=run_id,
                            llm_call_id=tc_id,
                            tool_name=fn_name,
                            arguments_json=json.dumps(fn_args),
                            status="executing",
                            risk=tool_instance.risk.value,
                        )
                        db.add(tool_record)
                        db.commit()
                        db.refresh(tool_record)

                        await self.event_mgr.emit(
                            db, run_id, "run.phase",
                            {"phase": "tool", "label": f"Running {fn_name}", "step": step + 1, "max_steps": max_steps},
                        )
                        await self.event_mgr.emit(
                            db, run_id, "tool.started", {"tool": fn_name, "arguments": fn_args}
                        )

                        stalled_err: StalledExecutionError | None = None
                        try:
                            args_obj = tool_instance.args_model(**fn_args)
                            result = await tool_instance.run(tool_ctx, args_obj)
                        except Exception as ex:
                            result_str = f"ERROR executing {fn_name}: {str(ex)}"
                            try:
                                loop_guard.record_result(is_error=True)
                            except StalledExecutionError as se:
                                stalled_err = se
                            tool_record.status = "failed"
                            tool_record.error = result_str
                        else:
                            result_str = result.content
                            if not result.is_error and fn_name in ("write_file", "edit_file", "delete_file"):
                                self._modified_runs.add(run_id)
                            try:
                                loop_guard.record_result(is_error=result.is_error)
                            except StalledExecutionError as se:
                                stalled_err = se
                            tool_record.status = "failed" if result.is_error else "completed"
                        tool_record.result = result_str
                        db.add(tool_record)
                        db.commit()

                        answered_step_ids.add(tc_id)
                        tool_msg = Message(
                            session_id=session_id,
                            role="tool",
                            tool_name=fn_name,
                            tool_call_id=tc_id,  # AGT-02: associate tool call ID
                            content=result_str,
                        )
                        db.add(tool_msg)
                        db.commit()

                        tool_is_error = tool_record.status == "failed"
                        await self.event_mgr.emit(
                            db,
                            run_id,
                            "tool.completed",
                            {
                                "tool": fn_name,
                                "result": result_str[:4000],
                                "is_error": tool_is_error,
                                "duration_ms": _elapsed_ms_since(tool_record.created_at),
                            },
                        )

                        if stalled_err is not None:
                            _close_unanswered_step_calls(f"ERROR: Execution halted ({stalled_err})")
                            run = db.get(Run, run_id)
                            run.status = "stalled"
                            run.completed_at = utc_now()
                            run.duration_ms = _elapsed_ms_since(run.created_at)
                            db.add(run)
                            db.commit()
                            await self.event_mgr.emit(db, run_id, "run.failed", {"error": str(stalled_err)})
                            return

                    # Persist deferred LoopGuard warnings only after all tool responses
                    # for this turn are recorded (never between assistant(tool_calls) and tool).
                    if loop_warnings and not pending_proposals and not pending_questions:
                        for warning in loop_warnings:
                            db.add(Message(session_id=session_id, role="system", content=warning))
                        db.commit()

                    if pending_proposals:
                        # If the model also emitted ask_user in the same turn, close those
                        # tool_call_ids with a deferral note so they are never orphaned.
                        for q in pending_questions:
                            db.add(Message(
                                session_id=session_id,
                                role="tool",
                                tool_name="ask_user",
                                tool_call_id=q["tc_id"],
                                content="DEFERRED: Pending tool approvals in this turn must be resolved before asking the user.",
                            ))
                        # Halt loop and wait for user approval one call at a time (AGT-07).
                        # All pending calls are persisted in order, but only the first one is
                        # surfaced to the UI so two approval cards never collide on screen.
                        run = db.get(Run, run_id)
                        run.status = "awaiting_approval"
                        db.add(run)
                        db.commit()
                        first_proposal = dict(pending_proposals[0])
                        first_proposal["queue_index"] = 1
                        first_proposal["queue_total"] = len(pending_proposals)
                        await self.event_mgr.emit(
                            db, run_id, "run.phase",
                            {
                                "phase": "awaiting_approval",
                                "label": (
                                    f"Waiting for your approval (1 of {len(pending_proposals)})"
                                    if len(pending_proposals) > 1
                                    else "Waiting for your approval"
                                ),
                                "step": step + 1,
                                "max_steps": max_steps,
                            },
                        )
                        await self.event_mgr.emit(
                            db,
                            run_id,
                            "tool.approval_required",
                            {
                                "pending": [first_proposal],
                                "queue_index": 1,
                                "queue_total": len(pending_proposals),
                            },
                        )
                        return

                    if pending_questions:
                        # Pause loop and wait for interactive user reply (TL-12)
                        emitted_questions = []
                        for q in pending_questions:
                            q_record = approval_engine.create_pending_tool_call(
                                run_id, q["tool"], q["args"], llm_call_id=q["tc_id"]
                            )
                            emitted_questions.append({
                                "id": q_record.id,
                                "question": q["question"],
                                "options": q["options"],
                                "allow_custom": q["allow_custom"],
                            })
                        run = db.get(Run, run_id)
                        run.status = "awaiting_input"
                        db.add(run)
                        db.commit()
                        await self.event_mgr.emit(
                            db, run_id, "run.phase",
                            {"phase": "awaiting_input", "label": "Waiting for your reply", "step": step + 1, "max_steps": max_steps},
                        )
                        for q_evt in emitted_questions:
                            await self.event_mgr.emit(db, run_id, "tool.ask_user", q_evt)
                        return

            # Reached max steps limit
            with Session(engine, expire_on_commit=False) as db:
                run = db.get(Run, run_id)
                if run and run.status == "running":
                    elapsed_ms = _elapsed_ms_since(run.created_at)
                    run.status = "completed"
                    run.prompt_tokens = prompt_tokens
                    run.completion_tokens = completion_tokens
                    run.total_tokens = prompt_tokens + completion_tokens
                    run.duration_ms = elapsed_ms
                    run.completed_at = utc_now()
                    limit_msg = Message(
                        session_id=session_id,
                        role="assistant",
                        content="Operational budget limit reached (maximum steps). Let me know how you would like to proceed.",
                        metrics_json=json.dumps({
                            "run_id": run_id,
                            "model": model_name,
                            "duration_ms": elapsed_ms,
                            "thinking_ms": total_thinking_ms,
                            "prompt_tokens": prompt_tokens,
                            "completion_tokens": completion_tokens,
                            "total_tokens": prompt_tokens + completion_tokens,
                        }),
                    )
                    db.add(limit_msg)
                    db.add(run)
                    db.commit()
                    await self.event_mgr.emit(
                        db, run_id, "run.phase",
                        {"phase": "done", "label": "Step limit reached", "step": max_steps, "max_steps": max_steps},
                    )
                    await self.event_mgr.emit(db, run_id, "run.completed", {"status": "budget_limit"})

        except Exception as e:
            logger.error(f"Fatal error in run loop {run_id}: {e}", exc_info=True)
            with Session(engine, expire_on_commit=False) as db:
                run = db.get(Run, run_id)
                if run and run.status not in ("completed", "cancelled"):
                    run.status = "failed"
                    run.completed_at = utc_now()
                    run.duration_ms = _elapsed_ms_since(run.created_at)
                    db.add(run)
                    db.commit()
                    await self.event_mgr.emit(
                        db, run_id, "run.failed",
                        {"error": str(e).strip() or f"{type(e).__name__}: run failed"},
                    )
        finally:
            self._active_tasks.pop(run_id, None)
            self._cancel_events.pop(run_id, None)
            # Keep the provider only while a run may resume after approval.
            # Completed/failed/cancelled runs were leaking provider instances
            # for the lifetime of the process.
            try:
                with Session(engine) as db:
                    run = db.get(Run, run_id)
                    if not run or run.status not in ("awaiting_approval", "awaiting_input"):
                        self._providers.pop(run_id, None)
                        self._modified_runs.discard(run_id)
            except Exception:
                self._providers.pop(run_id, None)
                self._think_overrides.pop(run_id, None)
                self._modified_runs.discard(run_id)

    async def continue_run(
        self,
        run_id: str,
        approvals: list[dict],
        model_name: str,
        policy_mode: str = "auto_edit",
    ) -> None:
        """Resume execution of an awaiting_approval run after user feedback (AGT-07).

        Validates and marks the run active synchronously so duplicate approval
        clicks cannot collide, then executes the approved tool(s) sequentially
        in a background task (streaming live SSE progress). If additional
        pending approvals remain in the same turn, surfaces only the next single
        approval after the current command finishes; otherwise resumes the LLM loop.
        """
        engine = get_db_engine()
        with Session(engine, expire_on_commit=False) as db:
            run = db.get(Run, run_id)
            if not run:
                raise KeyError(f"Run {run_id} not found.")
            if run.status != "awaiting_approval":
                raise ValueError(f"Run {run_id} is not awaiting approval (status: {run.status}).")
            session_rec = db.get(DBSession, run.session_id)
            if not session_rec:
                raise KeyError(f"Session {run.session_id} not found.")
            effective_policy = policy_mode or run.policy_mode or "auto_edit"
            run.status = "running"
            db.add(run)
            db.commit()
            session_id = session_rec.id

        cancel_evt = asyncio.Event()
        self._cancel_events[run_id] = cancel_evt
        task = asyncio.create_task(
            self._process_approvals_and_continue(
                run_id=run_id,
                session_id=session_id,
                approvals=list(approvals),
                model_name=model_name,
                policy_mode=effective_policy,
                cancel_evt=cancel_evt,
            )
        )
        self._active_tasks[run_id] = task

    async def _process_approvals_and_continue(
        self,
        run_id: str,
        session_id: str,
        approvals: list[dict],
        model_name: str,
        policy_mode: str,
        cancel_evt: asyncio.Event,
    ) -> None:
        engine = get_db_engine()
        from chege_agent.core.config import get_settings
        settings = get_settings()
        should_resume_loop = False
        try:
            with Session(engine, expire_on_commit=False) as db:
                run = db.get(Run, run_id)
                session_rec = db.get(DBSession, session_id)
                project_rec = db.get(Project, session_rec.project_id)
                workspace_root = settings.project_root(project_rec.slug)
                sandbox = self.sandbox_factory(workspace_root, project_rec.slug)
                if hasattr(sandbox, "set_context"):
                    sandbox.set_context(session_id=session_id, run_id=run_id)
                await self.event_mgr.emit(
                    db,
                    run_id,
                    "run.phase",
                    {"phase": "resuming", "label": "Executing approved action", "step": 0, "max_steps": settings.max_steps},
                )
                tool_ctx = ToolContext(
                    project_slug=project_rec.slug,
                    workspace_root=workspace_root,
                    session_id=session_rec.id,
                    run_id=run_id,
                    sandbox=sandbox,
                    db=db,
                    cancel_evt=cancel_evt,
                )

                for item in approvals:
                    if cancel_evt.is_set():
                        break
                    call_id = item.get("id")
                    action = item.get("action")  # "approve" or "reject"
                    edited_args = item.get("arguments")

                    tc = db.get(ToolCall, call_id)
                    if not tc or tc.run_id != run_id or tc.status != "pending":
                        continue

                    tool_call_ref = tc.llm_call_id or tc.id
                    tool_instance = self.registry.get(tc.tool_name)

                    if action == "approve":
                        if not tool_instance:
                            tc.status = "error"
                            res_content = f"ERROR: Approved tool '{tc.tool_name}' is not registered in the active tool catalog."
                            tc.error = res_content
                            db.add(tc)
                            db.commit()
                            db.add(Message(
                                session_id=session_rec.id,
                                role="tool",
                                tool_name=tc.tool_name,
                                tool_call_id=tool_call_ref,
                                content=res_content,
                            ))
                            db.commit()
                            continue

                        args_to_use = edited_args if edited_args is not None else json.loads(tc.arguments_json)
                        tc.status = "executing"
                        if edited_args is not None:
                            tc.edited_by_user = True
                            tc.arguments_json = json.dumps(edited_args)
                        db.add(tc)
                        db.commit()

                        if governance.grant_required(db, tc.tool_name):
                            governance.grant_tool(db, run_id, tc.tool_name)

                        if not governance.is_enabled(db, tc.tool_name):
                            res_content = f"ERROR: Tool '{tc.tool_name}' was disabled before approval; not executed."
                            tc.status = "failed"
                            tc.error = res_content
                        else:
                            await self.event_mgr.emit(
                                db,
                                run_id,
                                "run.phase",
                                {"phase": "tool", "label": f"Running {tc.tool_name}", "step": 0, "max_steps": settings.max_steps},
                            )
                            await self.event_mgr.emit(
                                db,
                                run_id,
                                "tool.started",
                                {"tool": tc.tool_name, "arguments": args_to_use},
                            )
                            try:
                                args_obj = tool_instance.args_model(**args_to_use)
                                result = await tool_instance.run(tool_ctx, args_obj)
                                res_content = result.content
                                if not result.is_error and tc.tool_name in ("write_file", "edit_file", "delete_file"):
                                    self._modified_runs.add(run_id)
                                tc.status = "failed" if result.is_error else "completed"
                            except Exception as ex:
                                res_content = f"ERROR: {str(ex)}"
                                tc.status = "failed"
                                tc.error = res_content
                            tc.result = res_content
                            await self.event_mgr.emit(
                                db,
                                run_id,
                                "tool.completed",
                                {
                                    "tool": tc.tool_name,
                                    "result": res_content[:4000],
                                    "is_error": tc.status == "failed",
                                    "duration_ms": _elapsed_ms_since(tc.created_at),
                                },
                            )

                        db.add(tc)
                        db.add(Message(
                            session_id=session_rec.id,
                            role="tool",
                            tool_name=tc.tool_name,
                            tool_call_id=tool_call_ref,
                            content=res_content,
                        ))
                        db.commit()
                    else:
                        tc.status = "rejected"
                        db.add(tc)
                        db.commit()
                        db.add(Message(
                            session_id=session_rec.id,
                            role="tool",
                            tool_name=tc.tool_name,
                            tool_call_id=tool_call_ref,
                            content="ERROR: User denied execution of this tool call.",
                        ))
                        db.commit()

                if cancel_evt.is_set():
                    run = db.get(Run, run_id)
                    if run and run.status == "running":
                        run.status = "cancelled"
                        run.completed_at = utc_now()
                        run.duration_ms = _elapsed_ms_since(run.created_at)
                        db.add(run)
                        db.commit()
                        await self.event_mgr.emit(db, run_id, "run.cancelled", {"status": "cancelled"})
                    return

                # Check if additional pending approvals remain for this run.
                # Only surface the NEXT single pending call so approvals stay strictly sequential.
                remaining_pending = list(
                    db.exec(
                        select(ToolCall)
                        .where(
                            ToolCall.run_id == run_id,
                            ToolCall.status == "pending",
                            ToolCall.tool_name != "ask_user",
                        )
                        .order_by(ToolCall.created_at.asc())
                    ).all()
                )
                if remaining_pending:
                    next_tc = remaining_pending[0]
                    try:
                        next_args = json.loads(next_tc.arguments_json or "{}")
                    except Exception:
                        next_args = {}
                    # Compute cumulative position across this turn's approval batch
                    # (e.g. Approval 2 of 3 instead of resetting to 1 of 2).
                    batch_total = len(remaining_pending) + len(approvals)
                    # Check previous tool.approval_required event to preserve original turn total
                    try:
                        from chege_agent.db.models import Event as _Evt
                        prev_ev = db.exec(
                            select(_Evt)
                            .where(_Evt.run_id == run_id, _Evt.event_type == "tool.approval_required")
                            .order_by(_Evt.seq.desc())
                        ).first()
                        if prev_ev and prev_ev.payload_json:
                            prev_total = int(json.loads(prev_ev.payload_json).get("queue_total") or 0)
                            if prev_total >= len(remaining_pending) + 1:
                                batch_total = prev_total
                    except Exception:
                        pass
                    queue_idx = max(1, batch_total - len(remaining_pending) + 1)
                    next_proposal = {
                        "id": next_tc.id,
                        "tool": next_tc.tool_name,
                        "arguments": next_args,
                        "risk": next_tc.risk,
                        "reason": f"Approval required for {next_tc.tool_name}",
                        "queue_index": queue_idx,
                        "queue_total": batch_total,
                    }
                    run = db.get(Run, run_id)
                    run.status = "awaiting_approval"
                    db.add(run)
                    db.commit()
                    await self.event_mgr.emit(
                        db,
                        run_id,
                        "run.phase",
                        {
                            "phase": "awaiting_approval",
                            "label": (
                                f"Waiting for your approval ({queue_idx} of {batch_total})"
                                if batch_total > 1
                                else "Waiting for your approval"
                            ),
                            "step": 0,
                            "max_steps": settings.max_steps,
                        },
                    )
                    await self.event_mgr.emit(
                        db,
                        run_id,
                        "tool.approval_required",
                        {
                            "pending": [next_proposal],
                            "queue_index": queue_idx,
                            "queue_total": batch_total,
                        },
                    )
                    return

                should_resume_loop = True
        except Exception as e:
            logger.error(f"Error processing approval for run {run_id}: {e}", exc_info=True)
            with Session(engine, expire_on_commit=False) as db:
                run = db.get(Run, run_id)
                if run and run.status not in ("completed", "cancelled"):
                    run.status = "failed"
                    run.completed_at = utc_now()
                    run.duration_ms = _elapsed_ms_since(run.created_at)
                    db.add(run)
                    db.commit()
                    await self.event_mgr.emit(
                        db, run_id, "run.failed",
                        {"error": str(e).strip() or f"{type(e).__name__}: approval execution failed"},
                    )
            return
        finally:
            if not should_resume_loop:
                self._active_tasks.pop(run_id, None)
                self._cancel_events.pop(run_id, None)

        if should_resume_loop:
            await self._execute_loop(
                run_id=run_id,
                session_id=session_id,
                user_prompt=None,
                model_name=model_name,
                max_steps=settings.max_steps,
                policy_mode=policy_mode,
                cancel_evt=cancel_evt,
                provider_name=None,
            )

    async def reply_to_run(
        self,
        run_id: str,
        reply: str,
        call_id: str | None = None,
    ) -> None:
        """Resume an awaiting_input run with the user's answer to ask_user (TL-12)."""
        from chege_agent.security.scrubber import scrub_secrets

        if not isinstance(reply, str) or not reply.strip():
            raise ValueError("Reply must be a non-empty string.")
        if "\x00" in reply:
            raise ValueError("Reply must not contain NUL bytes.")
        if len(reply) > 16384:
            raise ValueError("Reply exceeds the 16 KB length limit.")

        clean_reply = scrub_secrets(reply.strip())
        engine = get_db_engine()
        with Session(engine, expire_on_commit=False) as db:
            run = db.get(Run, run_id)
            if not run:
                raise KeyError(f"Run {run_id} not found.")
            if run.status != "awaiting_input":
                raise RuntimeError(f"Run {run_id} is not awaiting user input (status: {run.status}).")

            stmt = select(ToolCall).where(
                ToolCall.run_id == run_id,
                ToolCall.tool_name == "ask_user",
                ToolCall.status == "pending",
            )
            if call_id:
                stmt = stmt.where(ToolCall.id == call_id)
            tc = db.exec(stmt.order_by(ToolCall.created_at.asc())).first()
            if not tc:
                raise RuntimeError(f"No pending ask_user prompt found for run {run_id}.")

            from chege_agent.core.config import get_settings
            settings = get_settings()

            tc.status = "completed"
            tc.result = clean_reply
            db.add(tc)
            db.add(
                Message(
                    session_id=run.session_id,
                    role="tool",
                    tool_name="ask_user",
                    tool_call_id=tc.llm_call_id or tc.id,
                    content=clean_reply,
                )
            )
            run.status = "running"
            db.add(run)
            db.commit()

            await self.event_mgr.emit(
                db, run_id, "run.phase",
                {"phase": "resuming", "label": "Resuming with your reply", "step": 0, "max_steps": settings.max_steps},
            )
            await self.event_mgr.emit(
                db, run_id, "tool.completed",
                {"tool": "ask_user", "result": clean_reply[:400]},
            )
            session_id = run.session_id
            model_name = run.model or ""
            policy_mode = run.policy_mode or "auto_edit"
            max_steps = settings.max_steps

        cancel_evt = asyncio.Event()
        self._cancel_events[run_id] = cancel_evt
        task = asyncio.create_task(
            self._execute_loop(
                run_id=run_id,
                session_id=session_id,
                user_prompt=None,
                model_name=model_name,
                max_steps=max_steps,
                policy_mode=policy_mode,
                cancel_evt=cancel_evt,
                provider_name=None,
            )
        )
        self._active_tasks[run_id] = task
