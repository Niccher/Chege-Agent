import ipaddress
import json
from typing import AsyncIterator
from urllib.parse import urlparse
import httpx
from chege_agent.core.logging import get_logger
from chege_agent.security.scrubber import scrub_secrets
from chege_agent.providers.base import (
    ChatChunk,
    InternalMessage,
    ModelInfo,
    ModelOptions,
    Provider,
    model_supports_vision,
    sanitize_tool_call_sequence,
    serialize_openai_tool_calls,
)

logger = get_logger("provider.openai")


class OpenAICompatProvider(Provider):
    """
    OpenAI-compatible async client supporting OpenAI, OpenRouter, LM Studio,
    vLLM, llama.cpp server, and Groq (MDL-01).
    """

    def __init__(
        self,
        base_url: str = "https://api.openai.com/v1",
        api_key: str | None = None,
        timeout: float = 120.0,
        provider_id: str = "openai_compat",
        max_tokens: int | None = None,
    ):
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or "none"
        self.timeout = float(timeout or 120.0)
        self.provider_id = provider_id
        self.max_tokens = max_tokens

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key and self.api_key != "none":
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    async def list_models(self) -> list[ModelInfo]:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(f"{self.base_url}/models", headers=self._headers())
                if resp.status_code != 200:
                    return []
                data = resp.json()
                models: list[ModelInfo] = []
                for m in data.get("data", []):
                    mid = m.get("id", "")
                    models.append(
                        ModelInfo(
                            id=mid,
                            name=mid,
                            provider=self.provider_id,
                            context_length=16384,
                            supports_tools=True,
                        )
                    )
                return models
        except Exception as e:
            logger.warning(f"Failed to query OpenAI-compatible /models: {e}")
            return []

    def _is_remote_cloud_endpoint(self) -> bool:
        if (self.provider_id or "").lower() in ("llama_cpp", "ollama"):
            return False
        try:
            parsed = urlparse(self.base_url)
            scheme = (parsed.scheme or "").lower()
            host = (parsed.hostname or "").lower()
        except Exception:
            return False
        if scheme != "https" or not host or "." not in host:
            return False
        local_hosts = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "host.docker.internal"}
        if host in local_hosts or host.endswith((".local", ".internal", ".localhost")):
            return False
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local:
                return False
        except ValueError:
            pass
        return True

    async def stream_chat(
        self,
        model: str,
        messages: list[InternalMessage],
        tools: list[dict],
        options: ModelOptions,
    ) -> AsyncIterator[ChatChunk]:
        if self._is_remote_cloud_endpoint() and (not self.api_key or self.api_key == "none"):
            raise RuntimeError(
                f"Authentication required for '{self.provider_id}': no API key is configured. "
                "Add your API key in Settings -> Models & Providers, or switch to a local provider (Ollama / llama.cpp)."
            )

        vision_ok = model_supports_vision(model)
        safe_messages = sanitize_tool_call_sequence(messages)
        formatted_messages = []
        for m in safe_messages:
            content_str = m.content if m.content is not None else ""
            if vision_ok and m.images and m.role == "user":
                parts: list[dict] = [{"type": "text", "text": content_str}]
                for img in m.images:
                    if isinstance(img, dict) and img.get("data"):
                        mime = img.get("mime_type") or "image/png"
                        parts.append({
                            "type": "image_url",
                            "image_url": {"url": f"data:{mime};base64,{img['data']}"},
                        })
                msg: dict = {"role": m.role, "content": parts}
            else:
                msg = {"role": m.role, "content": content_str}
            if m.tool_calls:
                msg["tool_calls"] = serialize_openai_tool_calls(m.tool_calls)
            if m.role == "tool" and m.tool_call_id:
                msg["tool_call_id"] = m.tool_call_id  # AGT-02: preserve tool_call_id
            formatted_messages.append(msg)

        payload: dict = {
            "model": model,
            "messages": formatted_messages,
            "temperature": options.temperature,
            "top_p": options.top_p,
            "stream": True,
        }

        if tools:
            payload["tools"] = tools
        if self.max_tokens:
            payload["max_tokens"] = int(self.max_tokens)

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                async with client.stream(
                    "POST",
                    f"{self.base_url}/chat/completions",
                    headers=self._headers(),
                    json=payload,
                ) as response:
                    if response.status_code != 200:
                        err_body = await response.aread()
                        err_text = scrub_secrets(err_body.decode("utf-8", errors="replace"))
                        if response.status_code == 401:
                            raise RuntimeError(
                                f"Authentication failed (401) for '{self.provider_id}' ({self.base_url}): "
                                f"your API key is missing, invalid, or expired — update it in Settings -> Models & Providers "
                                f"or switch to a local provider. Raw error: {err_text}"
                            )
                        raise RuntimeError(
                            f"Provider API error ({response.status_code}) from {self.base_url}: {err_text}"
                        )

                    tool_calls_acc: dict[int, dict] = {}

                    async for line in response.aiter_lines():
                        if not line or not line.startswith("data: "):
                            continue
                        data_str = line[6:].strip()
                        if data_str == "[DONE]":
                            break

                        try:
                            chunk_obj = json.loads(data_str)
                            usage = chunk_obj.get("usage") or {}
                            prompt_tokens = int(usage.get("prompt_tokens") or 0)
                            completion_tokens = int(usage.get("completion_tokens") or 0)
                            choices = chunk_obj.get("choices", [])
                            if not choices:
                                if prompt_tokens or completion_tokens:
                                    yield ChatChunk(
                                        delta_content="",
                                        prompt_tokens=prompt_tokens,
                                        completion_tokens=completion_tokens,
                                    )
                                continue
                            choice = choices[0]
                            delta = choice.get("delta", {})
                            content_piece = delta.get("content", "")
                            thinking_piece = delta.get("reasoning_content", "") or delta.get("thinking", "")
                            delta_tool_calls = delta.get("tool_calls", [])
                            finish_reason = choice.get("finish_reason")

                            # Accumulate streaming tool call deltas by index
                            if delta_tool_calls:
                                for tc in delta_tool_calls:
                                    idx = tc.get("index", 0)
                                    if idx not in tool_calls_acc:
                                        tool_calls_acc[idx] = {
                                            "id": tc.get("id") or f"call_{idx}",
                                            "type": "function",
                                            "function": {
                                                "name": tc.get("function", {}).get("name", ""),
                                                "arguments": "",
                                            },
                                        }
                                    cur = tool_calls_acc[idx]
                                    if tc.get("id"):
                                        cur["id"] = tc["id"]
                                    fn = tc.get("function", {})
                                    if fn.get("name"):
                                        cur["function"]["name"] = fn["name"]
                                    if fn.get("arguments"):
                                        cur["function"]["arguments"] += fn["arguments"]

                            yielded_calls = []
                            if finish_reason == "tool_calls" or (finish_reason and tool_calls_acc):
                                yielded_calls = [tool_calls_acc[k] for k in sorted(tool_calls_acc.keys())]
                                tool_calls_acc = {}

                            yield ChatChunk(
                                delta_content=content_piece or "",
                                delta_thinking=thinking_piece or "",
                                tool_calls=yielded_calls,
                                finish_reason=finish_reason,
                                prompt_tokens=prompt_tokens,
                                completion_tokens=completion_tokens,
                            )
                        except Exception:
                            continue

                    # If stream terminated with accumulated tool calls not yet yielded
                    if tool_calls_acc:
                        remaining_calls = [tool_calls_acc[k] for k in sorted(tool_calls_acc.keys())]
                        yield ChatChunk(
                            delta_content="",
                            tool_calls=remaining_calls,
                            finish_reason="tool_calls",
                        )
        except Exception as e:
            logger.error(f"Error in OpenAI-compatible stream_chat ({self.base_url}) [{type(e).__name__}]: {e}")
            raise

