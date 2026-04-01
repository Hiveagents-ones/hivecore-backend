"""Unit tests for circuit breaker two-phase (warn + kill) logic."""
import sys
import os

# Add deploy/agent to path so we can import _detect_loop
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../../deploy/agent"))

from claude_runner import _detect_loop


def _tool(name: str, desc: str) -> dict:
    return {"name": name, "desc": desc}


class TestDetectLoopEditAware:
    """Circuit breaker should NOT fire when Edit/Write happens between builds."""

    def test_true_loop_no_edits_warn(self):
        """3x same Bash command with no edits → should warn."""
        window = [
            _tool("Bash", "npm run build"),
            _tool("Bash", "npm run build"),
            _tool("Bash", "npm run build"),
        ]
        severity, reason = _detect_loop(window)
        assert severity == "warn", "Should warn at 3x (no edits between builds)"
        assert "repeated 3x" in reason

    def test_true_loop_no_edits_kill(self):
        """4x same Bash command with no edits → should kill."""
        window = [
            _tool("Bash", "npm run build"),
            _tool("Bash", "npm run build"),
            _tool("Bash", "npm run build"),
            _tool("Bash", "npm run build"),
        ]
        severity, reason = _detect_loop(window)
        assert severity == "kill", "Should kill at 4x (no edits between builds)"
        assert "repeated 4x" in reason

    def test_3x_is_warn_not_kill(self):
        """3x same Bash command → should still be warn, not kill yet."""
        window = [
            _tool("Bash", "npm run build"),
            _tool("Bash", "npm run build"),
            _tool("Bash", "npm run build"),
        ]
        severity, reason = _detect_loop(window)
        assert severity == "warn", "3x should be warn (kill is at 4x)"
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
        severity, _ = _detect_loop(window)
        assert severity == "", "Should NOT trigger: edits between every build"

    def test_build_write_build_no_trigger(self):
        """build → Write → build → Write → build → should NOT trigger."""
        window = [
            _tool("Bash", "npm run build"),
            _tool("Write", "config.js"),
            _tool("Bash", "npm run build"),
            _tool("Write", "postcss.config.js"),
            _tool("Bash", "npm run build"),
        ]
        severity, _ = _detect_loop(window)
        assert severity == "", "Should NOT trigger: writes between builds"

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
        severity, _ = _detect_loop(window)
        assert severity == "", "Should NOT trigger: real fix-verify cycle"

    def test_real_case_task2_continued(self):
        """Continue task-2 window: build → install → build (after Write)."""
        window = [
            _tool("Write", "postcss.config.js"),
            _tool("Bash", "cat postcss.config.js"),
            _tool("Bash", "npm run build 2>&1"),
            _tool("Bash", "npm install tailwindcss"),
            _tool("Bash", "npm run build 2>&1"),
        ]
        severity, _ = _detect_loop(window)
        assert severity == "", "Should NOT trigger: Write resets window"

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
        severity, _ = _detect_loop(window)
        assert severity == "", "Should NOT trigger: Edit at idx 8 resets"

    def test_4_builds_after_last_edit_kills(self):
        """Edit early, then 4 builds without any edit → should kill."""
        window = [
            _tool("Edit", "file.js"),
            _tool("Bash", "npm run build"),
            _tool("Read", "output.log"),
            _tool("Bash", "npm run build"),
            _tool("Read", "output.log"),
            _tool("Bash", "npm run build"),
            _tool("Read", "output.log"),
            _tool("Bash", "npm run build"),
        ]
        severity, reason = _detect_loop(window)
        assert severity == "kill", "Should kill: 4 builds after last edit"
        assert "repeated 4x" in reason

    def test_3_builds_after_last_edit_warns(self):
        """Edit early, then 3 builds without any edit → should warn."""
        window = [
            _tool("Edit", "file.js"),
            _tool("Bash", "npm run build"),
            _tool("Read", "output.log"),
            _tool("Bash", "npm run build"),
            _tool("Read", "output.log"),
            _tool("Bash", "npm run build"),
        ]
        severity, reason = _detect_loop(window)
        assert severity == "warn", "Should warn: 3 builds after last edit"

    def test_benign_tools_not_counted(self):
        """Read, Glob, Grep, TodoWrite should never trigger loop."""
        window = [
            _tool("Read", "file.js"),
            _tool("Read", "file.js"),
            _tool("Read", "file.js"),
            _tool("Read", "file.js"),
        ]
        severity, _ = _detect_loop(window)
        assert severity == "", "Read is benign, should not trigger"

    def test_polling_warn_then_kill(self):
        """TaskOutput polling should warn at 3x and kill at 4x."""
        window_3 = [
            _tool("TaskOutput", "task-123"),
            _tool("TaskOutput", "task-123"),
            _tool("TaskOutput", "task-123"),
        ]
        severity, _ = _detect_loop(window_3)
        assert severity == "warn", "Polling 3x should warn"

        window_4 = [
            _tool("TaskOutput", "task-123"),
            _tool("TaskOutput", "task-123"),
            _tool("TaskOutput", "task-123"),
            _tool("TaskOutput", "task-123"),
        ]
        severity, reason = _detect_loop(window_4)
        assert severity == "kill", "Polling 4x should kill"
        assert "polling" in reason or "repeated" in reason

    def test_install_remove_cycle_still_detected(self):
        """install/remove cycle should still be detected (Pattern 3)."""
        window = [
            _tool("Bash", "npm install"),
            _tool("Bash", "rm -rf node_modules"),
            _tool("Bash", "npm install"),
            _tool("Bash", "rm -rf node_modules"),
        ]
        severity, reason = _detect_loop(window)
        assert severity == "kill", "install/remove cycle should kill"
        assert "install/remove" in reason

    def test_below_threshold_no_trigger(self):
        """Less than 2 items → never trigger."""
        window = [
            _tool("Bash", "npm run build"),
        ]
        severity, _ = _detect_loop(window)
        assert severity == "", "Below threshold, should not trigger"

    def test_empty_window(self):
        severity, _ = _detect_loop([])
        assert severity == ""
