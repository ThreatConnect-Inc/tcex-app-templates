"""Cleaner base class.

Every stored model the cleaner keeps bounded is registered with `register_model`, together
with the function that cleans it. The `remove_*` helpers cover the common rules (age, row
count, rows whose parent is gone) for those functions to call. The optional app-level
`task/cleaner.py` subclasses it to register the app's own models.
"""

import shutil
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import cached_property
from pathlib import Path
from typing import NamedTuple

from tcex import TcEx

from core.dao.job_dao import JobRequestDAO
from core.json_db import JsonDB, where
from core.json_db.dao import JsonDBDAO
from core.json_db.json_db import SortOrder
from core.model.tcvf.settings_model_base import SettingModelBase
from core.model.tie.batch_error_model import BatchErrorModel, JobBatchErrorIndexModel
from core.model.tie.notification_model import NotificationModel
from core.model.tie.task_setting_model import TaskSettingModel
from core.service.error_handling import app_exception
from core.task.task_abc import TaskABC
from core.task.tasks import Tasks


class TaskSettingCustomModel(TaskSettingModel):
    """Custom model for cleaner task settings."""

    max_disk_percent_usage: int
    max_jobs: int
    max_notification_age_days: int


class CleanModel(NamedTuple):
    """A stored model and the function that cleans it."""

    model: type
    cleaner: Callable[[], None]


class CleanerABC(TaskABC):
    """Clean all working directories and DB entries.

    Models are cleaned in registration order, each in isolation: one that raises is logged
    and the rest still run. Registered by default: job requests, batch errors, the per-job
    batch error index, and notifications. Job requests go first so the models whose rows
    belong to a job see the jobs that are left. Subclasses call `register_model` to add the
    app's own stored models.
    """

    def __init__(self, settings: SettingModelBase, tcex: TcEx, db: JsonDB, tasks: Tasks):
        """Initialize class properties."""
        super().__init__(settings, tcex, db)
        self.tasks = tasks
        self.process = None
        self.job_dao = JobRequestDAO(self.db, self.settings)
        self.clean_models: list[CleanModel] = []
        self.register_model(self.job_dao.model, self._clean_job_requests)
        self.register_model(BatchErrorModel, self._clean_batch_errors)
        self.register_model(JobBatchErrorIndexModel, self._clean_batch_error_index)
        self.register_model(NotificationModel, self._clean_notifications)

    def register_model(self, model: type, cleaner: Callable[[], None]):
        """Register a stored model and the function (no arguments) that cleans it.

        `model` names the model in the log if the function raises.
        """
        self.clean_models.append(CleanModel(model, cleaner))

    # -- helpers for cleaner functions -------------------------------------------------------

    def remove_older_than(self, model: type, days: int, field: str = 'date_added'):
        """Remove rows whose `field` (a datetime) is more than `days` days old.

        Rows without the field are kept.
        """
        cutoff = self._naive_utc(datetime.now(UTC) - timedelta(days=days))

        def is_expired(entity) -> bool:
            value = getattr(entity, field, None)
            return value is not None and self._naive_utc(value) < cutoff

        for entity in self.db.load_all(model, where=is_expired):
            self.db.delete(entity)

    def remove_over_count(self, model: type, max_count: int):
        """Keep the newest `max_count` rows and remove the rest."""
        for path in self.db.get_paths(model, sort_order=SortOrder.DESC)[max_count:]:
            try:
                path.unlink(missing_ok=True)
            except OSError as ex:
                app_exception(ex, f'failure=failed-capping-model, path={path}')

    def remove_orphans(self, model: type, field: str, parent_model: type):
        """Remove rows whose `field` holds the id of a `parent_model` row that is gone.

        Loads every row of `model`. Run it before `remove_over_count`, so the count only
        keeps rows that still have a parent.
        """
        parent_ids = [self.db.get_index_from_path(path) for path in self.db.get_paths(parent_model)]
        model_dao = JsonDBDAO(self.db, model)
        for entity in model_dao.get_all(where={field: where.not_(where.is_in(parent_ids))}):
            model_dao.delete(entity)

    @staticmethod
    def _naive_utc(value: datetime) -> datetime:
        """Return a datetime as naive UTC.

        date_added is saved without a timezone, so it loads back naive (UTC); comparing it
        to an aware datetime raises TypeError.
        """
        return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value

    # -- default cleaner functions -----------------------------------------------------------

    def _clean_job_requests(self):
        """Clean finished job requests over max_jobs.

        Keeping running and retrying jobs and the latest scheduled job per pipeline is
        handled by `get_jobs_to_clean`. Each job's batch error index is removed by
        `_clean_batch_error_index`.
        """
        for job in self.job_dao.get_jobs_to_clean(self.task_settings.max_jobs):
            self.log.debug(f'task-event=clean-job-request, job={job}')
            self.job_dao.delete(job)

    def _clean_batch_errors(self):
        """Clean batch errors: whose job is gone, or over the cap.

        No age rule: a batch error lives as long as its job, and goes as an orphan once
        `_clean_job_requests` removes the job. Orphans go before the cap, so the cap keeps the
        newest rows that still have a job.
        """
        self.remove_orphans(BatchErrorModel, 'request_id', self.job_dao.model)
        # Read live off settings, not task_settings — task_settings is a @cached_property and
        # the cleaner is a long-lived singleton, so baking a settings value in there would
        # freeze it at first access (same bug class as Scheduler.frequency).
        self.remove_over_count(BatchErrorModel, self.settings.app_settings.max_batch_errors)

    def _clean_batch_error_index(self):
        """Clean the per-job batch error index of jobs that are gone."""
        self.remove_orphans(JobBatchErrorIndexModel, 'request_id', self.job_dao.model)

    def _clean_notifications(self):
        """Clean notifications older than max_notification_age_days."""
        self.remove_older_than(NotificationModel, self.task_settings.max_notification_age_days)

    # -- task --------------------------------------------------------------------------------

    @staticmethod
    def _days_to_seconds(days: int) -> int:
        """Convert days to seconds."""
        return days * 24 * 60 * 60

    def _remove_file(self, fqfn: Path):
        """Remove the provide file."""
        try:
            self.log.trace(f'action=file-remove, filename={fqfn}, mtime={fqfn.stat().st_mtime}')
            fqfn.unlink()
        except Exception as ex:
            app_exception(ex, f'failure=failed-removing-file, filename={fqfn.name}')

    def _clean_directories(self, seconds: int):
        """Clean files in the common directories."""
        try:
            # iterate over all contents in "out" directory matching dirs ending with "_working_dir"
            # TODO: In TCVE apps it didnt iterate over nested dirs.
            working_dirs = [
                wd
                for pipeline_dir in Path(self.settings.base_path).glob('*')
                for wd in pipeline_dir.glob('*_working_dir*')
            ]

            for working_dir in working_dirs:
                # skip files
                if not working_dir.is_dir():
                    continue

                # iterate over contents in the working directory
                # processing/deleting request directories (timestamp#request_id)
                for request_dir in working_dir.iterdir():
                    # skip files
                    if not request_dir.is_dir():
                        continue

                    # get the age of the request directory
                    dir_age = time.time() - request_dir.stat().st_mtime
                    if dir_age > seconds:
                        self.log.info(
                            'task-event=remove-dir, '
                            f'directory={request_dir.resolve()}, '
                            f'dir-age={dir_age}, '
                            f'max-ttl={seconds}'
                        )
                        shutil.rmtree(request_dir)
        except Exception as ex:
            app_exception(ex, 'failure=failed-cleaning-files')

    @property
    def _disk_usage(self) -> int:
        """Return True if the disk usage has been exceeded."""
        # percent_used = used / total * 100 = percent used
        stat = shutil.disk_usage(self.settings.base_path)
        return int(stat.used / stat.total * 100)

    def launch(self):
        """Launch the task."""
        self.process = self.process_metadata()
        self.process.start()
        self.log.info(f'task-event={self.task_settings.name}, pid={self.process.pid}')

    def launch_preflight_checks(self):
        """Run pre-flight check before launching task."""
        self.launch()

    def cleaner(self):
        """Run the general cleaner task."""
        # clean db
        for entry in self.clean_models:
            try:
                entry.cleaner()
            except Exception as ex:
                app_exception(ex, f'failure=failed-cleaning-model, model={entry.model.__name__}')

        # only launch cleaner if disk usage is greater than defined percentage
        # remove directories until disk usage is less than defined percentage or 2 days
        for days in reversed(range(2, 90)):  # TODO make a setting
            percent_used = self._disk_usage
            seconds = self._days_to_seconds(days)
            if percent_used >= self.task_settings.max_disk_percent_usage:
                self.log.info(
                    f'task-event=launch-preflight-check, action={self.task_settings.name}, '
                    f'base-path={self.settings.base_path}, days={days}, '
                    f'percent-used={percent_used}%'
                )
                self._clean_directories(seconds)
            else:
                self.log.trace(
                    f'task-event=launch-preflight-check-skip, action={self.task_settings.name}, '
                    f'max-disk-percent-usage={self.task_settings.max_disk_percent_usage}, '
                    f'reason=disk-usage-under-max-percent, percent-used={percent_used}, '
                )
                break

    def run(self):
        """Run the task."""
        for task in self.tasks.all():
            task.cleaner()

    @cached_property
    def task_settings(self) -> 'TaskSettingCustomModel':
        """Return the task settings."""
        return TaskSettingCustomModel(
            description='Cleans the filesystem and the database.',
            max_execution_minutes=30,
            name='Cleaner',
            schedule_period=2,
            schedule_unit='hours',
            max_disk_percent_usage=60,
            max_jobs=500,
            max_notification_age_days=30,
        )
