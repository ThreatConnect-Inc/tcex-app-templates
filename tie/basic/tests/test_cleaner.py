"""Cleaner — what is registered, the remove_* helpers, and the default cleaner functions.

Unlike tests/tcex_testing/, this file is yours: template updates will not overwrite it
once you have edited it.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from pydantic import Field

from core.beacon import provide
from core.json_db import Index
from core.model.model_base import ModelBase
from core.model.tie.batch_error_model import BatchErrorModel, JobBatchErrorIndexModel
from core.model.tie.notification_model import NotificationModel
from core.task.cleaner_abc import CleanerABC

from task.cleaner import Cleaner

from harness.base import AppTestCase  # type: ignore[import-not-found]


class StubPipeError(ModelBase):
    """Stands in for an app's own error model."""

    id: str = Index()
    request_id: str
    date_added: datetime = Field(default_factory=lambda: datetime.now(UTC))
    seen_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


def _aged(days: int) -> datetime:
    """A timestamp `days` in the past."""
    return datetime.now(UTC) - timedelta(days=days)


@pytest.mark.unit
class TestCleaner(AppTestCase):
    """Cleaner behaviour. Fixture-backed, no TC credentials required."""

    use_mock = True

    # -- helpers ---------------------------------------------------------------

    def _build(self, cls: type[CleanerABC] = CleanerABC, **app_settings) -> CleanerABC:
        """Build a cleaner."""
        self.set_app_settings(**app_settings)
        settings = self.create_settings()
        provide(settings)
        provide(self.tcex)
        provide(self.db)
        return cls(settings, self.tcex, self.db, MagicMock())

    @staticmethod
    def _run(cleaner: CleanerABC) -> None:
        """Run the cleaner, with disk usage pinned low so working dirs are left alone."""
        with patch.object(CleanerABC, '_disk_usage', new_callable=PropertyMock, return_value=0):
            cleaner.cleaner()

    def _ids(self, model: type) -> set[str]:
        """The ids still stored for a model."""
        return {self.db.get_index_from_path(path) for path in self.db.get_paths(model)}

    def _job(self) -> str:
        """Save a job and return its request_id."""
        now = datetime.now(UTC)
        job = self.create_job_request(now - timedelta(hours=2), now)
        self.db.save(job)
        return job.request_id

    def _batch_error(self, request_id: str, age_days: int = 0) -> BatchErrorModel:
        """Save a batch error added `age_days` ago."""
        error = BatchErrorModel(
            code='0x1001',
            message='m',
            reason='r',
            request_id=request_id,
            date_added=_aged(age_days),
        )
        self.db.save(error)
        return error

    # -- registration ----------------------------------------------------------

    def test_defaults_are_registered_jobs_first(self):
        """Job requests come first so rows that belong to a job see the jobs that are left."""
        cleaner = self._build()

        assert [(e.model, e.cleaner.__name__) for e in cleaner.clean_models] == [
            (cleaner.job_dao.model, '_clean_job_requests'),
            (BatchErrorModel, '_clean_batch_errors'),
            (JobBatchErrorIndexModel, '_clean_batch_error_index'),
            (NotificationModel, '_clean_notifications'),
        ]

    def test_app_level_cleaner_registers_nothing_extra(self):
        """The shipped app-level Cleaner only has the defaults."""
        assert [e.model for e in self._build(Cleaner).clean_models] == [
            e.model for e in self._build().clean_models
        ]

    def test_registered_function_runs_each_time(self):
        """A registered model's function is called once per run, with no arguments."""
        cleaner = self._build()
        custom = MagicMock()
        cleaner.register_model(StubPipeError, custom)

        self._run(cleaner)
        self._run(cleaner)

        assert custom.call_count == 2
        custom.assert_called_with()

    def test_failing_function_does_not_stop_the_others(self):
        """One model's function raising is logged; the models after it are still cleaned."""
        cleaner = self._build()
        cleaner.clean_models.insert(
            0, cleaner.clean_models[0]._replace(cleaner=MagicMock(side_effect=RuntimeError))
        )
        orphan = self._batch_error('no-such-job')

        self._run(cleaner)

        assert orphan.id not in self._ids(BatchErrorModel)

    # -- remove_* helpers ------------------------------------------------------

    def test_remove_older_than_uses_the_named_field(self):
        """Rows older than `days` on `field` go; the other date field is ignored."""
        cleaner = self._build()
        old = StubPipeError(request_id='r', seen_at=_aged(31))
        old_added_only = StubPipeError(request_id='r', date_added=_aged(400))
        kept = StubPipeError(request_id='r')
        for row in (old, old_added_only, kept):
            self.db.save(row)

        cleaner.remove_older_than(StubPipeError, 30, field='seen_at')

        assert self._ids(StubPipeError) == {old_added_only.id, kept.id}

    def test_remove_over_count_keeps_the_newest(self):
        """Only the newest `max_count` rows are kept."""
        cleaner = self._build()
        rows = [StubPipeError(request_id='r') for _ in range(3)]
        for row in rows:
            self.db.save(row)

        cleaner.remove_over_count(StubPipeError, 2)

        assert self._ids(StubPipeError) == {rows[1].id, rows[2].id}

    def test_remove_orphans_removes_rows_whose_parent_is_gone(self):
        """A row pointing at a missing job goes; one pointing at a saved job stays."""
        cleaner = self._build()
        kept = StubPipeError(request_id=self._job())
        orphan = StubPipeError(request_id='no-such-job')
        self.db.save(kept)
        self.db.save(orphan)

        cleaner.remove_orphans(StubPipeError, 'request_id', cleaner.job_dao.model)

        assert self._ids(StubPipeError) == {kept.id}

    # -- default cleaner functions ---------------------------------------------

    def test_batch_errors_lose_orphans_but_not_old_rows(self):
        """BatchErrorModel loses rows with no job; old rows whose job is still there stay."""
        cleaner = self._build()
        request_id = self._job()
        orphan = self._batch_error('no-such-job')
        old = self._batch_error(request_id, 400)
        kept = self._batch_error(request_id)

        self._run(cleaner)

        assert self._ids(BatchErrorModel) == {old.id, kept.id}
        assert orphan.id not in self._ids(BatchErrorModel)

    def test_batch_errors_are_capped_newest_kept(self):
        """BatchErrorModel keeps only the newest max_batch_errors rows."""
        cleaner = self._build(max_batch_errors=2)
        request_id = self._job()
        errors = [self._batch_error(request_id) for _ in range(3)]

        self._run(cleaner)

        assert self._ids(BatchErrorModel) == {errors[1].id, errors[2].id}

    def test_notifications_are_aged_by_their_own_setting(self):
        """Notifications older than max_notification_age_days go."""
        cleaner = self._build()

        def notification(days: int) -> NotificationModel:
            row = NotificationModel(
                category='manual',
                notification_type='t',
                priority='Low',
                message='m',
                date_added=_aged(days),
            )
            self.db.save(row)
            return row

        old = notification(31)
        recent = notification(29)

        self._run(cleaner)

        assert self._ids(NotificationModel) == {recent.id}
        assert old.id not in self._ids(NotificationModel)

    def test_job_cleanup_also_removes_its_error_index(self):
        """Jobs over max_jobs go, and so does each one's batch error index."""
        cleaner = self._build()
        cleaner.task_settings = cleaner.task_settings.model_copy(update={'max_jobs': 1})
        now = datetime.now(UTC)
        jobs = []
        for _ in range(3):
            job = self.create_job_request(now - timedelta(hours=2), now)
            job.status = 'completed'
            job.job_type = 'adhoc'
            job.date_completed = now
            self.db.save(job)
            self.db.save(JobBatchErrorIndexModel(request_id=job.request_id))
            jobs.append(job)

        self._run(cleaner)

        kept = {jobs[-1].request_id}
        assert self._ids(cleaner.job_dao.model) == kept
        assert self._ids(JobBatchErrorIndexModel) == kept
