"""TaskABC.run_if_able — behavior when the app's working directory has been removed.

Unlike tests/tcex_testing/, this file is yours: template updates will not overwrite it
once you have edited it.
"""

from unittest.mock import MagicMock

from core.task.task_abc import TaskABC


def _fake_task(check_pause_file: MagicMock) -> MagicMock:
    """Return a stand-in for a task, so run_if_able can run without building a real one."""
    task = MagicMock()
    task.process = None
    task._check_pause_file = check_pause_file
    return task


class TestRunIfAbleMissingCwd:
    """A removed cwd must request a shutdown instead of failing silently on every tick."""

    def test_missing_cwd_requests_shutdown_and_does_not_launch(self):
        task = _fake_task(MagicMock(side_effect=FileNotFoundError('cwd gone')))

        TaskABC.run_if_able(task)

        task.supervisor.request_shutdown.assert_called_once()
        assert 'cwd gone' in task.supervisor.request_shutdown.call_args.args[0]
        task.launch_preflight_checks.assert_not_called()

    def test_pause_file_check_ok_does_not_request_shutdown(self):
        task = _fake_task(MagicMock())
        task.task_settings.paused = True

        TaskABC.run_if_able(task)

        task.supervisor.request_shutdown.assert_not_called()
