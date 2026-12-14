# /// script
# requires-python = ">=3.13"
# dependencies = ["huggingface-hub==0.36.0", "toml==0.10.2"]
# ///
"""Offline checks for native agent deadline enforcement, including clock jumps."""

import subprocess
from unittest.mock import MagicMock, patch

from guarded_run import run_agent_command


def scenario(times, waits, returncode, *, timeout_expected, killed):
    process = MagicMock()
    process.__enter__.return_value = process
    process.wait.side_effect = waits
    process.poll.return_value = returncode
    with patch("guarded_run.subprocess.Popen", return_value=process), patch("guarded_run.time.time", side_effect=times):
        try:
            value = run_agent_command(["fixture"], env={}, output=None, timeout_sec=10)
        except subprocess.TimeoutExpired:
            assert timeout_expected
        else:
            assert not timeout_expected
            assert value == returncode
    assert process.kill.called == killed


def main():
    scenario([100, 101, 102], [0], 0, timeout_expected=False, killed=False)
    scenario([100, 101, 102], [7], 7, timeout_expected=False, killed=False)
    # Ordinary wait expiration is polled until the deadline, then killed.
    scenario([100, 101, 110], [subprocess.TimeoutExpired("fixture", 1), 0], None,
             timeout_expected=True, killed=True)
    # A host suspension/clock jump must count against the wall budget.
    scenario([100, 1000], [0], None, timeout_expected=True, killed=True)
    # Even a successful exit cannot be accepted after the observed deadline.
    scenario([100, 101, 1000], [0], 0, timeout_expected=True, killed=False)
    print("Passed: normal/nonzero exits, timeout cleanup, clock jump, late completion rejection")


if __name__ == "__main__":
    main()
