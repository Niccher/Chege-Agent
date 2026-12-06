from collections import Counter, deque
import hashlib
import json
import re
from typing import Any


class StalledExecutionError(RuntimeError):
    """Raised when the agent loop is detected to be hopelessly stalled or looping."""


class ThinkingLoopGuard:
    """Monitors streamed reasoning/thinking text for repetition spirals and runaway budgets.

    Small local reasoning models (e.g. Qwen3-4B) can enter repetitive
    "Wait, ... Let me check again... So the next step is..." loops inside
    their thinking trace. Detecting this early lets RunManager cut the
    runaway stream and retry the step concisely with thinking disabled.
    """

    _HEDGE_RE = re.compile(
        r"\b(?:wait\b|let me check|so the next step|so i need to|but the current workspace|but the user)\b",
        re.IGNORECASE,
    )

    def __init__(
        self,
        max_chars: int = 12000,
        max_seconds: float = 120.0,
        repeat_sentence_threshold: int = 3,
        hedge_window_chars: int = 1200,
        hedge_threshold: int = 7,
    ):
        self.max_chars = max_chars
        self.max_seconds = max_seconds
        self.repeat_sentence_threshold = repeat_sentence_threshold
        self.hedge_window_chars = hedge_window_chars
        self.hedge_threshold = hedge_threshold
        self._buf: list[str] = []
        self._length = 0
        self._last_check_len = 0

    def feed(self, delta: str, elapsed_seconds: float = 0.0) -> str | None:
        """Feed a streamed thinking delta. Returns a reason string if a loop/cap is triggered."""
        if not delta:
            return None
        self._buf.append(delta)
        self._length += len(delta)

        if self._length >= self.max_chars:
            return f"Thinking exceeded {self.max_chars}-character budget"

        if elapsed_seconds >= self.max_seconds and self._length >= 200:
            return f"Thinking exceeded {int(self.max_seconds)}s time budget"

        if self._length < 600 or (self._length - self._last_check_len) < 180:
            return None

        self._last_check_len = self._length
        text = "".join(self._buf)

        # 1. Repeated normalized sentences/lines (classic loop signature)
        segments = [
            re.sub(r"\s+", " ", s).strip().lower()
            for s in re.split(r"(?:\n+|(?<=[.!?])\s+)", text)
        ]
        meaningful = [s for s in segments if len(s) >= 28]
        if meaningful:
            counts = Counter(meaningful)
            top_sentence, top_count = counts.most_common(1)[0]
            if top_count >= self.repeat_sentence_threshold:
                return f"Repetitive thinking loop detected ({top_count}x repeated thought)"

        # 2. High-density second-guessing spiral ("Wait, ... Let me check ... So the next step ...")
        tail = text[-self.hedge_window_chars:]
        if len(tail) >= 600 and len(self._HEDGE_RE.findall(tail)) >= self.hedge_threshold:
            return "Overthinking spiral detected (repeated hesitation phrases)"

        return None


class LoopGuard:
    """
    Monitors tool invocation sequence to detect and abort infinite loops,
    repetitive retries, and stall cycles (AGT-03).
    """

    def __init__(self, warning_threshold: int = 3, stall_threshold: int = 5):
        self.warning_threshold = warning_threshold
        self.stall_threshold = stall_threshold
        self.history: deque[str] = deque(maxlen=20)
        self.call_counts: dict[str, int] = {}
        self.consecutive_errors: int = 0

    def compute_fingerprint(self, tool_name: str, args: dict[str, Any]) -> str:
        try:
            normalized_args = json.dumps(args, sort_keys=True, default=str)
        except Exception:
            normalized_args = str(args)
        raw = f"{tool_name}:{normalized_args}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def record_call(self, tool_name: str, args: dict[str, Any]) -> str | None:
        """
        Record a tool call. Returns a warning message if warning threshold reached,
        or raises StalledExecutionError if stall threshold reached.
        """
        fp = self.compute_fingerprint(tool_name, args)
        self.history.append(fp)
        self.call_counts[fp] = self.call_counts.get(fp, 0) + 1

        # Count consecutive identical calls from history
        consecutive_count = 0
        for past_fp in reversed(self.history):
            if past_fp == fp:
                consecutive_count += 1
            else:
                break

        if consecutive_count >= self.stall_threshold:
            raise StalledExecutionError(
                f"LoopGuard detected {consecutive_count} identical calls to '{tool_name}' with the same arguments. Execution halted."
            )

        # Detect ping-pong cycle: A, B, A, B, A, B
        if len(self.history) >= 6:
            recent = list(self.history)[-6:]
            if recent[0] == recent[2] == recent[4] and recent[1] == recent[3] == recent[5] and recent[0] != recent[1]:
                raise StalledExecutionError(
                    "LoopGuard detected an alternating cycle (ping-pong loop between two operations). Execution halted."
                )

        if consecutive_count == self.warning_threshold:
            return (
                f"SYSTEM WARNING: You have invoked '{tool_name}' with identical arguments {consecutive_count} times consecutively. "
                f"The result will not change. You MUST adopt a different approach or inspect the files to proceed."
            )

        return None

    def record_result(self, is_error: bool) -> None:
        if is_error:
            self.consecutive_errors += 1
            if self.consecutive_errors >= 4:
                raise StalledExecutionError(
                    "LoopGuard detected 4 consecutive tool failures. Halting run to prevent further damage."
                )
        else:
            self.consecutive_errors = 0
