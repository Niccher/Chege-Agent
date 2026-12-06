from dataclasses import dataclass, field, replace
import json
from typing import AsyncIterator, Protocol
from pydantic import BaseModel


@dataclass
class ChatChunk:
    delta_content: str = ""
    delta_thinking: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    finish_reason: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0


@dataclass
class InternalMessage:
    role: str  # system, user, assistant, tool
    content: str = ""
    thinking: str | None = None
    tool_calls: list[dict] | None = None
    tool_call_id: str | None = None
    tool_name: str | None = None
    images: list[dict] | None = None  # [{"mime_type": "image/png", "data": "<base64>", "path": "..."}]


_VISION_MODEL_HINTS = (
    "vl",
    "vision",
    "gemma3",
    "llava",
    "minicpm-v",
    "moondream",
    "bakllava",
    "pixtral",
    "gpt-4o",
    "gpt-4.1",
    "gpt-5",
    "o1",
    "o3",
    "o4",
    "claude-3",
    "claude-4",
    "claude-sonnet",
    "claude-opus",
    "claude-haiku",
    "gemini",
    "grok-2-vision",
    "grok-3",
    "grok-4",
)


def model_supports_vision(model_name: str) -> bool:
    """Best-effort check whether a model accepts native multimodal image parts."""
    name = (model_name or "").lower()
    if "gemma3:1b" in name or "gemma3-1b" in name:
        return False
    return any(hint in name for hint in _VISION_MODEL_HINTS)


@dataclass
class ModelInfo:
    id: str
    name: str
    provider: str
    context_length: int = 16384
    supports_tools: bool = True
    supports_vision: bool = False
    supports_thinking: bool = False


class ModelOptions(BaseModel):
    temperature: float = 0.2
    top_p: float = 0.9
    num_ctx: int = 16384
    keep_alive: str = "15m"
    repeat_penalty: float | None = None
    top_k: int | None = None
    ollama_think: bool | None = None


class Provider(Protocol):
    """Abstract interface for LLM providers (MDL-01)."""

    async def list_models(self) -> list[ModelInfo]:
        """List available models and their capabilities."""
        ...

    def stream_chat(
        self,
        messages: list[InternalMessage],
        tools: list[dict],
        options: ModelOptions,
    ) -> AsyncIterator[ChatChunk]:
        """Stream conversational inference chunks."""
        ...


def normalize_tool_calls(
    tool_calls: list[dict] | None,
    *,
    id_prefix: str = "call",
) -> list[dict]:
    """Return a clean list of OpenAI-shaped tool_call dicts with unique non-empty IDs.

    Handles cross-provider differences (e.g. Ollama tool calls that omit `id` or
    `type`, text-protocol tool calls, or duplicate IDs within the same turn).
    """
    if not tool_calls:
        return []
    normalized: list[dict] = []
    seen_ids: set[str] = set()
    for idx, tc in enumerate(tool_calls):
        if not isinstance(tc, dict):
            continue
        fn_raw = tc.get("function")
        if not isinstance(fn_raw, dict):
            continue
        fn_name = str(fn_raw.get("name") or "").strip()
        if not fn_name:
            continue

        raw_id = tc.get("id")
        tc_id = str(raw_id).strip() if raw_id is not None else ""
        if not tc_id or tc_id in seen_ids:
            candidate = f"{id_prefix}_{idx}"
            suffix = 1
            while candidate in seen_ids:
                candidate = f"{id_prefix}_{idx}_{suffix}"
                suffix += 1
            tc_id = candidate
        seen_ids.add(tc_id)

        fn_copy = dict(fn_raw)
        fn_copy["name"] = fn_name
        if "arguments" not in fn_copy or fn_copy["arguments"] is None:
            fn_copy["arguments"] = {}

        tc_copy = dict(tc)
        tc_copy["id"] = tc_id
        tc_copy["type"] = str(tc_copy.get("type") or "function")
        tc_copy["function"] = fn_copy
        normalized.append(tc_copy)
    return normalized


def sanitize_tool_call_sequence(messages: list[InternalMessage]) -> list[InternalMessage]:
    """Enforce strict OpenAI / DeepSeek / Anthropic / Gemini tool-call adjacency.

    Guarantees:
    1. Every `assistant` message with `tool_calls` has unique, non-empty string IDs.
    2. Every `assistant(tool_calls)` message is immediately followed by `role="tool"`
       messages responding to every `tool_call_id` (synthesizing an interrupted-call
       placeholder for any missing ID and deferring any interleaved `system` warnings
       until after the tool responses).
    3. No orphaned or duplicate `role="tool"` messages remain anywhere in the sequence.
    """
    result: list[InternalMessage] = []
    n = len(messages)
    i = 0

    while i < n:
        msg = messages[i]

        # Drop any orphaned `tool` message that does not immediately follow an
        # `assistant(tool_calls)` message.
        if msg.role == "tool":
            i += 1
            continue

        if msg.role == "assistant" and msg.tool_calls:
            raw_calls = [tc for tc in msg.tool_calls if isinstance(tc, dict) and isinstance(tc.get("function"), dict) and str((tc.get("function") or {}).get("name") or "").strip()]
            norm_calls = normalize_tool_calls(raw_calls, id_prefix=f"call_{i}")
            if not norm_calls:
                if (msg.content or "").strip():
                    result.append(replace(msg, tool_calls=None))
                i += 1
                continue

            expected_ids = [tc["id"] for tc in norm_calls]
            expected_set = set(expected_ids)
            name_by_id = {tc["id"]: tc["function"]["name"] for tc in norm_calls}
            raw_id_by_norm: dict[str, str] = {}
            for raw_tc, norm_tc in zip(raw_calls, norm_calls):
                raw_id = str(raw_tc.get("id") or "").strip()
                raw_id_by_norm[norm_tc["id"]] = raw_id

            matched_tools: dict[str, InternalMessage] = {}
            deferred_systems: list[InternalMessage] = []

            j = i + 1
            while j < n:
                nxt = messages[j]
                if nxt.role == "system":
                    deferred_systems.append(nxt)
                    j += 1
                    continue
                if nxt.role == "tool":
                    nxt_id = str(nxt.tool_call_id or "").strip()
                    nxt_name = str(nxt.tool_name or "").strip()
                    target_id: str | None = None

                    # 1. Exact match on normalized ID
                    if nxt_id and nxt_id in expected_set and nxt_id not in matched_tools:
                        target_id = nxt_id
                    else:
                        # 2. Fallback match for legacy/Ollama calls whose ID was
                        #    missing, duplicated, or fell back to tool_name.
                        for eid in expected_ids:
                            if eid in matched_tools:
                                continue
                            if (nxt_id and nxt_id == raw_id_by_norm.get(eid)) or (
                                nxt_id and nxt_id == name_by_id[eid]
                            ) or (nxt_name and nxt_name == name_by_id[eid]):
                                target_id = eid
                                break

                    if target_id is not None:
                        matched_tools[target_id] = replace(
                            nxt,
                            tool_call_id=target_id,
                            tool_name=nxt.tool_name or name_by_id[target_id],
                        )
                    j += 1
                    continue
                break

            result.append(replace(msg, tool_calls=norm_calls))
            for tc_id in expected_ids:
                if tc_id in matched_tools:
                    result.append(matched_tools[tc_id])
                else:
                    result.append(
                        InternalMessage(
                            role="tool",
                            tool_call_id=tc_id,
                            tool_name=name_by_id[tc_id],
                            content="Tool call was interrupted before returning a result.",
                        )
                    )
            result.extend(deferred_systems)
            i = j
            continue

        result.append(msg)
        i += 1

    return result


def serialize_openai_tool_calls(tool_calls: list[dict]) -> list[dict]:
    """Ensure every tool call's `function.arguments` is a JSON string for OpenAI-compatible APIs."""
    serialized: list[dict] = []
    for tc in tool_calls:
        tc_copy = dict(tc)
        fn = dict(tc_copy.get("function") or {})
        raw_args = fn.get("arguments", {})
        if not isinstance(raw_args, str):
            try:
                fn["arguments"] = json.dumps(raw_args)
            except Exception:
                fn["arguments"] = "{}"
        tc_copy["type"] = str(tc_copy.get("type") or "function")
        tc_copy["function"] = fn
        serialized.append(tc_copy)
    return serialized
