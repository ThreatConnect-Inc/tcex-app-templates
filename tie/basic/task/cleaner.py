"""Cleaner"""

from tcex import TcEx

from core.json_db import JsonDB
from core.model.tcvf.settings_model_base import SettingModelBase
from core.task.cleaner_abc import CleanerABC
from core.task.tasks import Tasks


class Cleaner(CleanerABC):
    """Clean all working directories and DB entries."""

    def __init__(self, settings: SettingModelBase, tcex: TcEx, db: JsonDB, tasks: Tasks):
        """Initialize class properties."""
        super().__init__(settings, tcex, db, tasks)

        # Job requests, batch errors, the batch error index and notifications are registered
        # by the base class. Register the app's own stored models here, each with the
        # function that cleans it.
        # self.register_model(PipeErrorRecord, self._clean_pipe_errors)

    # def _clean_pipe_errors(self):
    #     """Clean pipe errors: whose job is gone, or over 10,000 rows."""
    #     self.remove_orphans(PipeErrorRecord, 'request_id', self.job_dao.model)
    #     self.remove_over_count(PipeErrorRecord, 10_000)
