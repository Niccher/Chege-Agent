"""Auto-compaction (context summarization) for long Chege Agent sessions.

When unsummarized conversation history approaches ~75% of the available prompt
budget, compacts the oldest ~50% of turns into a structured recap stored on
the Session record while preserving recent turns verbatim and never splitting
assistant(tool_calls) / tool message pairs.
"""
from __future__ import annotations

import asyncio
import json

from chege_agent.core.logging import get_logger
from chege_agent.db.models import Message
from chege_agent.providers.base import InternalMessage, ModelOptions, Provider
from chege_agent.security.scrubber import scrub_secrets

logger = get_logger("agent.compaction")


def slice_unsummarized(history: list[Message], up_to_message_id: str | None) -> list[Message]:
    """Return only messages strictly after `up_to_message_id`."""
    if not up_to_message_id:
        return list(history)
    for idx, msg in enumerate(history):
        if msg.id == up_to_message_id:
            return list(history[idx + 1 :])
    return list(history)


def find_compaction_split(messages: list[Message], min_keep: int = 4) -> int:
    """Choose a safe split index (~50% of messages) that never orphans a tool message.

    Returns 0 if there are not enough messages to safely compact.
    """
    total = len(messages)
    if total < max(8, min_keep + 2):
        return 0

    split = max(2, min(total - min_keep, total // 2))
    # Advance split past any trailing `tool` responses so the remaining suffix
    # never begins with an orphaned `role == "tool"` message.
    while split < total - 1 and messages[split].role == "tool":
        split += 1
    if total - split < 2:
        # Fallback: walk backward instead so we keep at least 2 recent messages.
        split = total // 2
        while split > 0 and messages[split].role == "tool":
            split -= 1
    return split


def deterministic_summary(messages: list[Message], prior_summary: str = "") -> str:
    """Fast, zero-LLM extractive summary used as a fallback if provider summarization fails."""
    goals: list[str] = []
    tools_used: list[str] = []
    errors: list[str] = []

    for m in messages:
        text = (m.content or "").strip()
        if m.role == "user" and text:
            goals.append(text.splitlines()[0][:140])
        elif m.role == "tool":
            label = m.tool_name or "tool"
            if label not in tools_used:
                tools_used.append(label)
            if text.upper().startswith("ERROR") or "Exit code:" in text and "Exit code: 0" not in text:
                errors.append(f"{label}: {text.splitlines()[0][:120]}")
        elif m.role == "assistant" and m.tool_calls_json:
            try:
                for tc in json.loads(m.tool_calls_json):
                    fn = (tc.get("function") or {}).get("name")
                    if fn and fn not in tools_used:
                        tools_used.append(fn)
            except Exception:
                pass

    sections: list[str] = []
    if prior_summary.strip():
        sections.append(prior_summary.strip()[:1200])
    if goals:
        sections.append("User goals:\n" + "\n".join(f"- {g}" for g in goals[-5:]))
    if tools_used:
        sections.append("Tools used: " + ", ".join(tools_used[:15]))
    if errors:
        sections.append("Recent errors:\n" + "\n".join(f"- {e}" for e in errors[-4:]))

    return scrub_secrets("\n\n".join(sections) or "Earlier conversation compacted.")


async def compact_session_history(
    provider: Provider,
    model_name: str,
    to_compact: list[Message],
    prior_summary: str = "",
    timeout_seconds: float = 30.0,
) -> str:
    """Summarize older messages via the active provider, falling back safely on error."""
    transcript_lines: list[str] = []
    for m in to_compact:
        snippet = (m.content or "").strip().replace("\n", " ")[:400]
        if m.role == "tool":
            transcript_lines.append(f"[tool:{m.tool_name or 'tool'}] {snippet}")
        else:
            transcript_lines.append(f"[{m.role}] {snippet}")
    transcript = "\n".join(transcript_lines)[:8000]

    prompt_parts = [
        "Summarize the following earlier conversation turns concisely for an ongoing coding session.",
        "Use short bullet points covering: (1) Goals, (2) Files modified/inspected, (3) Key decisions, (4) Open errors or next steps.",
        "Keep the entire summary under 250 words.",
    ]
    if prior_summary.strip():
        prompt_parts.append(f"\nExisting summary to merge:\n{prior_summary.strip()[:1500]}")
    prompt_parts.append(f"\nConversation turns to compact:\n{transcript}")

    req_messages = [
        InternalMessage(role="system", content="You produce terse, factual engineering session summaries."),
        InternalMessage(role="user", content="\n".join(prompt_parts)),
    ]

    try:
        chunks: list[str] = []
        async with asyncio.timeout(timeout_seconds):
            async for chunk in provider.stream_chat(
                model=model_name,
                messages=req_messages,
                tools=[],
                options=ModelOptions(temperature=0.1, top_p=0.9),
            ):
                if chunk.delta_content:
                    chunks.append(chunk.delta_content)
        summary = "".join(chunks).strip()
        if summary:
            return scrub_secrets(summary[:3000])
    except Exception as exc:
        logger.warning(f"LLM auto-compaction failed; using deterministic fallback: {exc}")

    return deterministic_summary(to_compact, prior_summary=prior_summary)
