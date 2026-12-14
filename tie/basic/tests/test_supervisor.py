"""Supervisor.tick — behavior when the app's working directory has been removed.

Unlike tests/tcex_testing/, this file is yours: template updates will not overwrite it
once you have edited it.
"""

from unittest.mock import MagicMock, patch

from core.supervisor.supervisor import Supervisor


class TestSupervisorTickMissingCwd:
    """A removed cwd must request a shutdown instead of failing silently on every tick."""

    def test_missing_cwd_requests_shutdown(self):
        """Request shutdown and skip the staleness checks."""
        supervisor = MagicMock()

        with patch('core.supervisor.supervisor.Path.cwd', side_effect=FileNotFoundError('gone')):
            Supervisor.tick(supervisor)

        supervisor.request_shutdown.assert_called_once()
        assert 'gone' in supervisor.request_shutdown.call_args.args[0]
        assert supervisor.request_shutdown.call_args.kwargs['send_notification'] is False
        supervisor.job_dao.get_known_pipelines.assert_not_called()

    def test_cwd_ok_does_not_request_shutdown(self):
        """Do not request shutdown when the cwd exists."""
        supervisor = MagicMock()
        supervisor.job_dao.get_known_pipelines.return_value = []

        Supervisor.tick(supervisor)

        supervisor.request_shutdown.assert_not_called()
