"""Unit tests for circuit breaker edit-aware logic."""
import sys
import os

# Add deploy/agent to path so we can import _detect_loop
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../../deploy/agent"))

from claude_runner import _detect_loop


def _tool(name: str, desc: str) -> dict:
    return {"name": name, "desc": desc}


class TestDetectLoopEditAware:
    """Circuit breaker should NOT fire when Edit/Write happens between builds."""

    def test_true_loop_no_edits(self):
        """3x same Bash command with no edits → should trigger."""
        window = [
            _tool("Bash", "npm run build"),
            _tool("Bash", "npm run build"),
            _tool("Bash", "npm run build"),
        ]
        is_loop, reason = _detect_loop(window)
        assert is_loop, "Should detect true loop (no edits between builds)"
        assert "repeated 3x" in reason

    def test_build_edit_build_edit_build_no_trigger(self):
        """build → Edit → build → Edit → build → should NOT trigger."""
        window = [
            _tool("Bash", "npm run build"),
            _tool("Edit", "postcss.config.js"),
            _tool("Bash", "npm run build"),
            _tool("Edit", "next.config.js"),
            _tool("Bash", "npm run build"),
        ]
        is_loop, _ = _detect_loop(window)
        assert not is_loop, "Should NOT trigger: edits between every build"

    def test_build_write_build_no_trigger(self):
        """build → Write → build → Write → build → should NOT trigger."""
        window = [
            _tool("Bash", "npm run build"),
            _tool("Write", "config.js"),
            _tool("Bash", "npm run build"),
            _tool("Write", "postcss.config.js"),
            _tool("Bash", "npm run build"),
        ]
        is_loop, _ = _detect_loop(window)
        assert not is_loop, "Should NOT trigger: writes between builds"

    def test_real_case_task2(self):
        """Reproduce the exact window from task-2 that was wrongly killed."""
        window = [
            _tool("Bash", "npm run build 2>&1"),
            _tool("Read", "postcss.config.js"),
            _tool("Edit", "postcss.config.js"),
            _tool("Bash", "npm run build 2>&1"),
            _tool("Read", "tailwind.config.js"),
            _tool("Bash", "rm -rf .next && rm cache"),
            _tool("Bash", "ls -la"),
            _tool("Read", "next.config.js"),
            _tool("Write", "postcss.config.js"),
            _tool("Bash", "cat postcss.config.js"),
        ]
        is_loop, _ = _detect_loop(window)
        assert not is_loop, "Should NOT trigger: real fix-verify cycle"

    def test_real_case_task2_continued(self):
        """Continue task-2 window: build → install → build (after Write)."""
        window = [
            _tool("Write", "postcss.config.js"),
            _tool("Bash", "cat postcss.config.js"),
            _tool("Bash", "npm run build 2>&1"),
            _tool("Bash", "npm install tailwindcss"),
            _tool("Bash", "npm run build 2>&1"),
        ]
        is_loop, _ = _detect_loop(window)
        assert not is_loop, "Should NOT trigger: Write resets window"

    def test_real_case_task5(self):
        """Reproduce task-5 window: build → read → edit → build → edit → build."""
        window = [
            _tool("Bash", "npm run build 2>&1"),
            _tool("Read", "_app.tsx"),
            _tool("Glob", "pages/_document.*"),
            _tool("Read", "_document.tsx"),
            _tool("Read", "Header.tsx"),
            _tool("Read", "globals.css"),
            _tool("Bash", "rm -rf .next && npm run build 2>&1"),
            _tool("Read", "next.config.js"),
            _tool("Edit", "next.config.js"),
            _tool("Bash", "rm -rf .next && npm run build 2>&1"),
        ]
        is_loop, _ = _detect_loop(window)
        assert not is_loop, "Should NOT trigger: Edit at idx 8 resets"

    def test_3_builds_after_last_edit_triggers(self):
        """Edit early, then 3 builds without any edit → should trigger."""
        window = [
            _tool("Edit", "file.js"),
            _tool("Bash", "npm run build"),
            _tool("Read", "output.log"),
            _tool("Bash", "npm run build"),
            _tool("Read", "output.log"),
            _tool("Bash", "npm run build"),
        ]
        is_loop, reason = _detect_loop(window)
        assert is_loop, "Should trigger: 3 builds after last edit"
        assert "repeated 3x" in reason

    def test_benign_tools_not_counted(self):
        """Read, Glob, Grep, TodoWrite should never trigger loop."""
        window = [
            _tool("Read", "file.js"),
            _tool("Read", "file.js"),
            _tool("Read", "file.js"),
            _tool("Read", "file.js"),
        ]
        is_loop, _ = _detect_loop(window)
        assert not is_loop, "Read is benign, should not trigger"

    def test_polling_still_detected(self):
        """TaskOutput polling should still be detected."""
        window = [
            _tool("TaskOutput", "task-123"),
            _tool("TaskOutput", "task-123"),
            _tool("TaskOutput", "task-123"),
        ]
        is_loop, reason = _detect_loop(window)
        assert is_loop, "Polling same task should trigger"
        assert "repeated 3x" in reason or "polling" in reason

    def test_install_remove_cycle_still_detected(self):
        """install/remove cycle should still be detected (Pattern 3)."""
        window = [
            _tool("Bash", "npm install"),
            _tool("Bash", "rm -rf node_modules"),
            _tool("Bash", "npm install"),
            _tool("Bash", "rm -rf node_modules"),
        ]
        is_loop, reason = _detect_loop(window)
        assert is_loop, "install/remove cycle should trigger"
        assert "install/remove" in reason

    def test_below_threshold_no_trigger(self):
        """Less than 3 items → never trigger."""
        window = [
            _tool("Bash", "npm run build"),
            _tool("Bash", "npm run build"),
        ]
        is_loop, _ = _detect_loop(window)
        assert not is_loop, "Below threshold, should not trigger"

    def test_empty_window(self):
        is_loop, _ = _detect_loop([])
        assert not is_loop
