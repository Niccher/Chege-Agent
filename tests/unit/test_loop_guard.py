import pytest
from chege_agent.agent.loop_guard import LoopGuard, StalledExecutionError, ThinkingLoopGuard


def test_loop_guard_warning_at_three_repeats():
    guard = LoopGuard(warning_threshold=3, stall_threshold=5)

    assert guard.record_call("read_file", {"path": "src/Main.java"}) is None
    assert guard.record_call("read_file", {"path": "src/Main.java"}) is None

    warning = guard.record_call("read_file", {"path": "src/Main.java"})
    assert warning is not None
    assert "SYSTEM WARNING" in warning
    assert "read_file" in warning


def test_loop_guard_halts_at_five_repeats():
    guard = LoopGuard(warning_threshold=3, stall_threshold=5)

    for _ in range(4):
        guard.record_call("read_file", {"path": "src/Main.java"})

    with pytest.raises(StalledExecutionError) as exc_info:
        guard.record_call("read_file", {"path": "src/Main.java"})

    assert "LoopGuard detected 5 identical calls" in str(exc_info.value)


def test_loop_guard_detects_ping_pong_cycle():
    guard = LoopGuard(warning_threshold=3, stall_threshold=5)

    # Sequence: A, B, A, B, A
    guard.record_call("tool_a", {"x": 1})
    guard.record_call("tool_b", {"x": 2})
    guard.record_call("tool_a", {"x": 1})
    guard.record_call("tool_b", {"x": 2})
    guard.record_call("tool_a", {"x": 1})

    with pytest.raises(StalledExecutionError) as exc_info:
        guard.record_call("tool_b", {"x": 2})

    assert "alternating cycle" in str(exc_info.value)


def test_loop_guard_consecutive_errors():
    guard = LoopGuard()

    guard.record_result(is_error=True)
    guard.record_result(is_error=True)
    guard.record_result(is_error=True)

    with pytest.raises(StalledExecutionError) as exc_info:
        guard.record_result(is_error=True)

    assert "consecutive tool failures" in str(exc_info.value)


def test_loop_guard_non_consecutive_repeats_do_not_halt():
    guard = LoopGuard(warning_threshold=3, stall_threshold=5)

    # Calling read_file distributed across different actions should not stall
    for i in range(6):
        guard.record_call("read_file", {"path": "README.md"})
        guard.record_call("run_command", {"command": f"echo {i}"})
        guard.record_call("list_files", {"directory": f"dir{i}"})


def test_thinking_loop_guard_catches_qwen3_wait_spiral():
    guard = ThinkingLoopGuard()
    chunks = [
        "First, I checked the workspace with list_files, and there is a main.cpp file.\n",
        "Wait, but the user asked for both C and C++ codes. The current workspace only has main.cpp.\n",
        "Wait, let me check again. The list_files showed only main.cpp.\n",
        "Wait, the problem says generate both C and C++ programs. So I need to create main.c as well.\n",
        "Wait, but the user's instruction was to generate both files. But the current workspace only has main.cpp.\n",
        "So I need to create main.c as well. Wait, let me check the existing files again.\n",
        "So the next step is to write main.c. Wait, but the user said when compiled it will output hello world.\n",
        "So the next step is to write main.c. Wait, let me check again if main.c exists.\n",
    ]
    triggered = None
    for c in chunks:
        triggered = guard.feed(c, elapsed_seconds=5.0)
        if triggered:
            break
    assert triggered is not None


def test_thinking_loop_guard_catches_repeated_sentence():
    guard = ThinkingLoopGuard()
    sentence = "So the next step is to create a main.c file with a simple C program.\n"
    triggered = None
    for _ in range(12):
        triggered = guard.feed(sentence, elapsed_seconds=2.0)
        if triggered:
            break
    assert triggered is not None
    assert "Repetitive" in triggered or "Overthinking" in triggered


def test_thinking_loop_guard_allows_normal_concise_reasoning():
    guard = ThinkingLoopGuard()
    normal = (
        "I inspected main.cpp and confirmed it prints Hello World in C++. "
        "Now I will create main.c using write_file so both C and C++ files exist."
    )
    assert guard.feed(normal, elapsed_seconds=1.5) is None


def test_thinking_loop_guard_allows_legitimate_long_non_repetitive_reasoning():
    guard = ThinkingLoopGuard()
    for i in range(55):
        line = f"Step {i}: Analyzing module_{i}.py — function compute_metric_{i} handles input validation and returns normalized float.\n"
        assert guard.feed(line, elapsed_seconds=10.0) is None


def test_thinking_loop_guard_enforces_char_and_time_budgets():
    guard_chars = ThinkingLoopGuard(max_chars=300)
    assert guard_chars.feed("a" * 305, elapsed_seconds=1.0) is not None

    guard_time = ThinkingLoopGuard(max_seconds=30.0)
    assert guard_time.feed("x" * 250, elapsed_seconds=35.0) is not None
