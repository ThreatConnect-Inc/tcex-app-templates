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
    max_done_working_dir_size_bytes: int
    max_job_age_days: int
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

    def _job_request_dirs(self, dirname: str) -> list[Path]:
        """Return the request directories under the given base_path child directory."""
        working_dir = Path(self.settings.base_path) / dirname
        return [d for d in working_dir.glob('*') if d.is_dir()]

    @staticmethod
    def _dir_size(path: Path) -> int:
        """Return the total size, in bytes, of all files under path."""
        return sum(f.stat().st_size for f in path.rglob('*') if f.is_file())

    def _remove_request_dir(self, request_dir: Path):
        """Remove the given job request directory."""
        self.log.info(f'task-event=remove-dir, directory={request_dir.resolve()}')
        shutil.rmtree(request_dir)

    def _trim_by_size(self, dirs: list[Path], max_bytes: int):
        """Remove oldest dirs first until the total size of dirs is under max_bytes."""
        dirs = sorted(dirs, key=lambda d: d.stat().st_mtime)
        total = sum(self._dir_size(d) for d in dirs)
        for request_dir in dirs:
            if total <= max_bytes:
                break
            total -= self._dir_size(request_dir)
            self._remove_request_dir(request_dir)

    def _trim_by_disk_usage(self, dirs: list[Path]):
        """Remove oldest dirs (sorted oldest-first) while disk usage is at/above the threshold."""
        for request_dir in dirs:
            if self._disk_usage < self.task_settings.max_disk_percent_usage:
                break
            self._remove_request_dir(request_dir)

    def _clean_job_dirs(self):
        """Clean done/failed job request directories by age, size, and disk usage."""
        try:
            done_dirs = self._job_request_dirs('done_working_dir')
            failed_dirs = self._job_request_dirs('failed_working_dir')

            # condition 1: remove any done/failed request dir older than max_job_age_days
            max_age_seconds = self._days_to_seconds(self.task_settings.max_job_age_days)
            for request_dir in done_dirs + failed_dirs:
                if time.time() - request_dir.stat().st_mtime > max_age_seconds:
                    self._remove_request_dir(request_dir)
            done_dirs = [d for d in done_dirs if d.exists()]
            failed_dirs = [d for d in failed_dirs if d.exists()]

            # condition 2: cap the total size of done_working_dir
            self._trim_by_size(done_dirs, self.task_settings.max_done_working_dir_size_bytes)

            # condition 3: remove oldest done/failed request dirs while disk usage is over max
            remaining = sorted(
                (d for d in done_dirs + failed_dirs if d.exists()),
                key=lambda d: d.stat().st_mtime,
            )
            self._trim_by_disk_usage(remaining)
        except Exception as ex:
            app_exception(ex, 'failure=failed-cleaning-job-dirs')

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

        # clean done/failed job request directories
        self._clean_job_dirs()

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
            max_done_working_dir_size_bytes=15 * 1024 * 1024 * 1024,  # 15 GB
            max_job_age_days=28,
            max_jobs=500,
            max_notification_age_days=30,
        )
