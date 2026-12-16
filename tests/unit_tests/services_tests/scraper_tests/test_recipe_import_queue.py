"""better-mealie: queued imports (written to disk, run in the background, resumed after a restart)."""

import io
import json
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from starlette.datastructures import Headers, UploadFile

from mealie.schema.recipe import ScrapeRecipe
from mealie.schema.recipe.recipe import RecipeDraft
from mealie.schema.recipe.recipe_scraper import ScrapeRecipeAI
from mealie.schema.reports.reports import ReportSummaryStatus
from mealie.services.recipe.import_workflow.exceptions import NoRecipeDataError
from mealie.services.scraper import recipe_import_queue as q

GROUP_ID, HOUSEHOLD_ID, USER_ID = uuid4(), uuid4(), uuid4()


class FakeReports:
    def __init__(self):
        self.reports: dict = {}
        self.deleted: list = []

    def create(self, data):
        report = SimpleNamespace(id=uuid4(), status=data.status, entries=[])
        self.reports[report.id] = report
        return report

    def get_one(self, report_id):
        return self.reports.get(report_id)

    def update(self, report_id, report):
        self.reports[report_id] = report

    def delete(self, report_id):
        self.deleted.append(report_id)
        self.reports.pop(report_id, None)


class FakeEntries:
    def create(self, entry):
        return SimpleNamespace(success=entry.success, message=entry.message, exception=entry.exception)


class FakeRecipes:
    def __init__(self, existing=()):
        self.existing = {r.id: r for r in existing}

    def get_one(self, value, key=None):
        # like the real repository: without a key, recipes are looked up by slug
        if key != "id":
            return None
        return self.existing.get(value)


def make_repos(existing_recipes=()):
    return SimpleNamespace(
        group_reports=FakeReports(),
        group_report_entries=FakeEntries(),
        recipes=FakeRecipes(existing_recipes),
    )


@pytest.fixture(autouse=True)
def queue(monkeypatch, tmp_path):
    monkeypatch.setattr(q, "queue_dir", lambda: tmp_path)
    monkeypatch.setattr(q, "_semaphore", None)

    @contextmanager
    def fake_session_context():
        yield None

    monkeypatch.setattr("mealie.db.db_setup.session_context", fake_session_context)
    return tmp_path


@pytest.fixture()
def started(monkeypatch):
    """Records the jobs enqueue/resume start, instead of running them."""
    calls: list = []
    monkeypatch.setattr(q, "_start", lambda directory: calls.append(directory))
    return calls


@pytest.fixture()
def ctx(monkeypatch):
    """Every run gets the same fake context; set ctx.gone to simulate a deleted user."""
    context = q._Context(
        repos=make_repos(),
        user=SimpleNamespace(id=USER_ID),
        household=SimpleNamespace(id=HOUSEHOLD_ID, group_id=GROUP_ID),
        group=SimpleNamespace(id=GROUP_ID, slug="home"),
        translator=None,
        session=None,
    )
    state = SimpleNamespace(context=context, gone=False)

    def fake_context(session, job):
        if state.gone:
            raise q._Gone()
        return state.context

    monkeypatch.setattr(q, "_context", fake_context)
    published: list = []

    async def fake_publish(c, job, recipe):
        published.append(recipe.slug)

    monkeypatch.setattr(q, "_publish_created", fake_publish)
    state.published = published
    return state


def make_upload(name: str, data: bytes, content_type: str) -> UploadFile:
    return UploadFile(file=io.BytesIO(data), filename=name, headers=Headers({"content-type": content_type}))


async def enqueue(repos, kind=q.JobKind.url, request=None, **files):
    return await q.enqueue(
        kind=kind,
        request=request or ScrapeRecipe(url="https://a.example/recipe"),
        repos=repos,
        user=SimpleNamespace(id=USER_ID),
        household=SimpleNamespace(id=HOUSEHOLD_ID, group_id=GROUP_ID),
        integration_id="generic",
        accept_language="da-DK",
        **files,
    )


def only_job(queue):
    (job_dir,) = [d for d in queue.iterdir() if d.is_dir()]
    return job_dir


def fake_import(monkeypatch, outcomes: list):
    """Each attempt takes the next outcome: an exception to raise, or a recipe name to return."""
    calls: list = []

    async def _import(c, directory, job):
        calls.append(job.attempts)
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(name=outcome, slug=outcome.lower().replace(" ", "-"))

    monkeypatch.setattr(q, "_import", _import)
    return calls


async def no_sleep(seconds):
    no_sleep.waits.append(seconds)


no_sleep.waits = []


# ==========================================================================================
# Intake


@pytest.mark.asyncio
async def test_enqueue_writes_job_and_files_before_returning(queue, started):
    repos = make_repos()
    report_id = await enqueue(
        repos,
        kind=q.JobKind.ai,
        request=ScrapeRecipeAI(content="pasted", translate_language="Danish"),
        images=[make_upload("IMG_0001.HEIC", b"heic-bytes", "image/heic")],
    )

    job_dir = only_job(queue)
    job = q.Job.load(job_dir)
    assert started == [job_dir]
    assert job.report_id == str(report_id)
    assert job.accept_language == "da-DK"
    assert ScrapeRecipeAI.model_validate(job.request).translate_language == "Danish"
    assert job.images[0].filename == "IMG_0001.HEIC"
    assert job.images[0].content_type == "image/heic"
    assert (job_dir / job.images[0].path).read_bytes() == b"heic-bytes"
    assert repos.group_reports.get_one(report_id).status == ReportSummaryStatus.in_progress


@pytest.mark.asyncio
async def test_enqueue_failure_leaves_nothing_behind(queue, started, monkeypatch):
    repos = make_repos()

    def broken_save(self, directory):
        raise OSError("disk full")

    monkeypatch.setattr(q.Job, "save", broken_save)

    with pytest.raises(OSError):
        await enqueue(repos)

    assert list(queue.iterdir()) == []
    assert started == []
    assert len(repos.group_reports.deleted) == 1


# ==========================================================================================
# Running


@pytest.mark.asyncio
async def test_job_success(queue, started, ctx, monkeypatch):
    report_id = await enqueue(ctx.context.repos)
    fake_import(monkeypatch, ["Dan Dan Noodles"])

    await q.run_job(only_job(queue), sleep=no_sleep)

    report = ctx.context.repos.group_reports.get_one(report_id)
    assert report.status == ReportSummaryStatus.success
    assert [e.message for e in report.entries] == ["Imported recipe Dan Dan Noodles"]
    assert ctx.published == ["dan-dan-noodles"]
    assert list(queue.iterdir()) == []


@pytest.mark.asyncio
async def test_temporary_failure_is_retried(queue, started, ctx, monkeypatch):
    report_id = await enqueue(ctx.context.repos)
    no_sleep.waits = []
    calls = fake_import(monkeypatch, [TimeoutError("stuck"), RuntimeError("rate limited"), "Hummus"])

    await q.run_job(only_job(queue), sleep=no_sleep)

    assert calls == [1, 2, 3]
    assert no_sleep.waits == list(q.RETRY_DELAYS)
    assert ctx.context.repos.group_reports.get_one(report_id).status == ReportSummaryStatus.success


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [NoRecipeDataError("No recipe was found"), HTTPException(400, {"details": "BAD_RECIPE_DATA"})],
    ids=["no-recipe", "bad-recipe-data"],
)
async def test_permanent_failure_is_not_retried(queue, started, ctx, monkeypatch, error):
    report_id = await enqueue(ctx.context.repos)
    calls = fake_import(monkeypatch, [error])

    await q.run_job(only_job(queue), sleep=no_sleep)

    report = ctx.context.repos.group_reports.get_one(report_id)
    assert calls == [1]
    assert report.status == ReportSummaryStatus.failure
    assert report.entries[0].exception
    assert list(queue.iterdir()) == []


@pytest.mark.asyncio
async def test_gives_up_after_max_attempts(queue, started, ctx, monkeypatch):
    report_id = await enqueue(ctx.context.repos)
    calls = fake_import(monkeypatch, [TimeoutError("stuck")] * q.MAX_ATTEMPTS)

    await q.run_job(only_job(queue), sleep=no_sleep)

    report = ctx.context.repos.group_reports.get_one(report_id)
    assert calls == [1, 2, 3]
    assert report.status == ReportSummaryStatus.failure
    assert "TimeoutError" in report.entries[0].exception


@pytest.mark.asyncio
async def test_resume_skips_recipe_saved_before_restart(queue, started, ctx, monkeypatch):
    saved = SimpleNamespace(id=uuid4(), name="Hummus")
    ctx.context.repos.recipes = FakeRecipes([saved])
    report_id = await enqueue(ctx.context.repos)
    job_dir = only_job(queue)
    job = q.Job.load(job_dir)
    job.attempts, job.recipe_id = 1, str(saved.id)
    job.save(job_dir)
    calls = fake_import(monkeypatch, [])

    await q.run_job(job_dir, sleep=no_sleep)

    report = ctx.context.repos.group_reports.get_one(report_id)
    assert calls == []
    assert report.status == ReportSummaryStatus.success
    assert "saved before a restart" in report.entries[0].message


@pytest.mark.asyncio
async def test_resume_retries_when_recorded_recipe_was_never_saved(queue, started, ctx, monkeypatch):
    await enqueue(ctx.context.repos)
    job_dir = only_job(queue)
    job = q.Job.load(job_dir)
    job.attempts, job.recipe_id = 1, str(uuid4())
    job.save(job_dir)
    calls = fake_import(monkeypatch, ["Hummus"])

    await q.run_job(job_dir, sleep=no_sleep)

    assert calls == [2]


@pytest.mark.asyncio
async def test_crash_loop_stops_after_max_attempts(queue, started, ctx, monkeypatch):
    report_id = await enqueue(ctx.context.repos)
    job_dir = only_job(queue)
    job = q.Job.load(job_dir)
    job.attempts = q.MAX_ATTEMPTS
    job.save(job_dir)
    calls = fake_import(monkeypatch, [])

    await q.run_job(job_dir, sleep=no_sleep)

    assert calls == []
    assert ctx.context.repos.group_reports.get_one(report_id).status == ReportSummaryStatus.failure


@pytest.mark.asyncio
async def test_job_of_deleted_user_is_dropped(queue, started, ctx, monkeypatch):
    await enqueue(ctx.context.repos)
    ctx.gone = True
    calls = fake_import(monkeypatch, [])

    await q.run_job(only_job(queue), sleep=no_sleep)

    assert calls == []
    assert list(queue.iterdir()) == []


@pytest.mark.asyncio
async def test_resume_starts_jobs_and_removes_half_written_ones(queue, started, ctx):
    await enqueue(ctx.context.repos)
    job_dir = only_job(queue)
    started.clear()
    (queue / ".incoming-abc").mkdir()

    await q.resume_queued_imports()

    assert started == [job_dir]
    assert not (queue / ".incoming-abc").exists()


def test_recording_service_notes_recipe_id_before_saving(queue):
    saved_with_job_state: list = []
    job_dir = queue / "job"
    job_dir.mkdir()
    job = q.Job(
        id="j",
        kind=q.JobKind.url,
        report_id=str(uuid4()),
        group_id=str(GROUP_ID),
        household_id=str(HOUSEHOLD_ID),
        user_id=str(USER_ID),
        integration_id="generic",
        accept_language=None,
        request={"url": "https://a.example"},
    )
    job.save(job_dir)

    class Base:
        def __init__(self, *args):
            pass

        def create_one(self, create_data):
            saved_with_job_state.append(json.loads((job_dir / "job.json").read_text())["recipe_id"])
            return create_data

    draft = RecipeDraft(name="Hummus")
    recipe = q._recording(Base, job_dir, job)().create_one(draft)

    assert recipe.id is not None
    assert saved_with_job_state == [str(recipe.id)]
