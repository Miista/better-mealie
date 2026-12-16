"""
better-mealie: queued twins of the URL, HTML-or-JSON and AI recipe imports.

A queued import is written to disk before the request returns, then runs in the background with
the same code as its original endpoint. It survives restarts (resumed at startup), retries
temporary failures, never saves the same recipe twice, and always ends as a recipe or a failed
report entry with the reason.
"""

import asyncio
import json
import mimetypes
import os
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import HTTPException
from starlette.datastructures import Headers, UploadFile

from mealie.core import exceptions
from mealie.core.config import get_app_dirs, get_app_settings
from mealie.core.root_logger import get_logger
from mealie.schema.recipe import RecipeOut, ScrapeRecipe, ScrapeRecipeData
from mealie.schema.recipe.recipe import RecipeDraft
from mealie.schema.recipe.recipe_organizers import CategoryDraft, TagDraft, ToolDraft
from mealie.schema.recipe.recipe_scraper import ScrapeRecipeAI
from mealie.schema.reports.reports import ReportCategory, ReportCreate, ReportEntryCreate, ReportSummaryStatus
from mealie.services.recipe.ai_recipe_service import AIProviderNotEnabledError, AIRecipeService, DocumentReadError
from mealie.services.recipe.import_workflow.exceptions import NoRecipeDataError
from mealie.services.recipe.mealie_export import InvalidMealieExportError
from mealie.services.recipe.recipe_service import RecipeService

QUEUE_DIR_NAME = "recipe-import-queue"
MAX_ATTEMPTS = 3
RETRY_DELAYS = (30, 120)
"""Seconds to wait before the second and third attempt"""
MAX_RUNNING = 2

PERMANENT_ERRORS: tuple[type[Exception], ...] = (
    NoRecipeDataError,
    DocumentReadError,
    AIProviderNotEnabledError,
    InvalidMealieExportError,
    exceptions.VideoDownloadError,
)
"""Failures a retry can't fix. Anything else (timeouts, rate limits, network errors) is retried."""


class JobKind(StrEnum):
    url = "url"
    html_or_json = "html-or-json"
    ai = "ai"


def queue_dir() -> Path:
    return get_app_dirs().DATA_DIR / QUEUE_DIR_NAME


@dataclass
class QueuedFile:
    path: str
    """Relative to the job directory"""
    filename: str
    content_type: str | None


@dataclass
class Job:
    id: str
    kind: JobKind
    report_id: str
    group_id: str
    household_id: str
    user_id: str
    integration_id: str
    accept_language: str | None
    request: dict
    images: list[QueuedFile] = field(default_factory=list)
    documents: list[QueuedFile] = field(default_factory=list)
    attempts: int = 0
    recipe_id: str | None = None
    """Set just before the recipe is saved, so a resume can tell it already was"""
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    @classmethod
    def load(cls, directory: Path) -> Job:
        data = json.loads((directory / "job.json").read_text())
        data["kind"] = JobKind(data["kind"])
        data["images"] = [QueuedFile(**f) for f in data.get("images", [])]
        data["documents"] = [QueuedFile(**f) for f in data.get("documents", [])]
        return cls(**data)

    def save(self, directory: Path) -> None:
        """Writes job.json durably: a temp file, fsync, then an atomic rename."""
        data = {**self.__dict__, "kind": str(self.kind)}
        data["images"] = [f.__dict__ for f in self.images]
        data["documents"] = [f.__dict__ for f in self.documents]
        tmp = directory / "job.json.tmp"
        with tmp.open("w") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, directory / "job.json")


# ==========================================================================================
# Intake


async def _store_upload(directory: Path, prefix: str, index: int, upload: UploadFile) -> QueuedFile:
    name = Path(upload.filename or f"{prefix}-{index}").name
    relative = f"files/{prefix}-{index}{Path(name).suffix}"
    target = directory / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("wb") as out:
        while chunk := await upload.read(1024 * 1024):
            out.write(chunk)
        out.flush()
        os.fsync(out.fileno())
    return QueuedFile(path=relative, filename=name, content_type=upload.content_type)


async def enqueue(
    *,
    kind: JobKind,
    request: ScrapeRecipe | ScrapeRecipeData | ScrapeRecipeAI,
    repos,
    user,
    household,
    integration_id: str,
    accept_language: str | None,
    images: list[UploadFile] | None = None,
    documents: list[UploadFile] | None = None,
) -> UUID:
    """
    Writes an import to disk, creates its report and starts it in the background. Returns the
    report id. When this returns, the import survives a restart; if it raises, nothing was queued.
    """

    report = repos.group_reports.create(
        ReportCreate(
            name=f"Queued import ({kind})",
            category=ReportCategory.bulk_import,
            status=ReportSummaryStatus.in_progress,
            group_id=household.group_id,
        )
    )

    job_id = str(uuid4())
    staging = queue_dir() / f".incoming-{job_id}"
    staging.mkdir(parents=True)
    try:
        job = Job(
            id=job_id,
            kind=kind,
            report_id=str(report.id),
            group_id=str(household.group_id),
            household_id=str(household.id),
            user_id=str(user.id),
            integration_id=integration_id,
            accept_language=accept_language,
            request=request.model_dump(mode="json"),
        )
        for i, upload in enumerate(images or []):
            job.images.append(await _store_upload(staging, "image", i, upload))
        for i, upload in enumerate(documents or []):
            job.documents.append(await _store_upload(staging, "document", i, upload))
        job.save(staging)
        # the job only exists once its whole directory is in place
        os.replace(staging, queue_dir() / job_id)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        repos.group_reports.delete(report.id)
        raise

    _start(queue_dir() / job_id)
    return report.id


# ==========================================================================================
# Running


_running: set[asyncio.Task] = set()
_semaphore: asyncio.Semaphore | None = None


def _start(directory: Path) -> None:
    task = asyncio.create_task(run_job(directory))
    _running.add(task)
    task.add_done_callback(_running.discard)


def _recording(base: type[RecipeService], directory: Path, job: Job) -> RecipeService:
    """A recipe service whose create_one notes the recipe's id in the job before saving it."""

    class Recording(base):  # type: ignore[valid-type, misc]
        def create_one(self, create_data):
            if isinstance(create_data, RecipeDraft) and create_data.id is None:
                create_data.id = uuid4()
            if getattr(create_data, "id", None) is not None:
                job.recipe_id = str(create_data.id)
                job.save(directory)
            return super().create_one(create_data)

    return Recording  # type: ignore[return-value]


@dataclass
class _Context:
    repos: object
    user: object
    household: object
    group: object
    translator: object
    session: object


def _open_files(directory: Path, files: list[QueuedFile]) -> list[UploadFile]:
    return [
        UploadFile(
            file=(directory / f.path).open("rb"),
            filename=f.filename,
            headers=Headers({"content-type": f.content_type or mimetypes.guess_type(f.filename)[0] or ""}),
        )
        for f in files
    ]


def _apply_extras(ctx: _Context, req, recipe: RecipeDraft, extras) -> None:
    """The same as the URL and HTML imports do with a scraped page's keywords and categories."""
    from mealie.services.scraper.scraped_extras import ScraperContext

    if not extras:
        return
    scraper_ctx = ScraperContext(ctx.repos)
    if req.include_tags:
        recipe.tags = [TagDraft.model_validate(tag) for tag in extras.use_tags(scraper_ctx)]
    if req.include_categories:
        recipe.recipe_category = [CategoryDraft.model_validate(c) for c in extras.use_categories(scraper_ctx)]
    recipe.tools = [ToolDraft.model_validate(tool) for tool in extras.use_tools(scraper_ctx)]


async def _import(ctx: _Context, directory: Path, job: Job) -> RecipeOut:
    """Runs the job with the same code as its original endpoint, and returns the saved recipe."""
    from mealie.services.recipe.mealie_export import parse_mealie_export
    from mealie.services.scraper.scraper import create_from_html
    from mealie.services.scraper.scraper_strategies import RecipeScraperPackage

    if job.kind is JobKind.ai:
        req = ScrapeRecipeAI.model_validate(job.request)
        service = _recording(AIRecipeService, directory, job)(ctx.repos, ctx.user, ctx.household, ctx.translator)
        images = _open_files(directory, job.images)
        documents = _open_files(directory, job.documents)
        try:
            return await service.create_from_ai(
                content=req.content,
                images=images,
                url=req.url,
                documents=documents,
                translate_language=req.translate_language,
                create_new_organizers=req.create_new_organizers,
            )
        finally:
            for upload in images + documents:
                upload.file.close()

    service = _recording(RecipeService, directory, job)(ctx.repos, ctx.user, ctx.household, ctx.translator)

    if job.kind is JobKind.url:
        req_url = ScrapeRecipe.model_validate(job.request)
        recipe, extras = await create_from_html(
            req_url.url,
            ctx.repos,
            ctx.translator,
            include_tags=req_url.include_tags,
            include_categories=req_url.include_categories,
        )
        _apply_extras(ctx, req_url, recipe, extras)
        return service.create_one(recipe)

    req_data = ScrapeRecipeData.model_validate(job.request)
    if (export := parse_mealie_export(req_data.data)) is not None:
        return service.create_from_mealie_export(export, req_data.include_tags, req_data.include_categories)
    if req_data.data.startswith("{"):
        req_data.data = RecipeScraperPackage.ld_json_to_html(req_data.data)
    recipe, extras = await create_from_html(
        req_data.url or "",
        ctx.repos,
        ctx.translator,
        req_data.data,
        include_tags=req_data.include_tags,
        include_categories=req_data.include_categories,
    )
    _apply_extras(ctx, req_data, recipe, extras)
    return service.create_one(recipe)


def _is_permanent(e: Exception) -> bool:
    if isinstance(e, PERMANENT_ERRORS):
        return True
    return isinstance(e, HTTPException) and 400 <= e.status_code < 500


def _describe(e: Exception) -> str:
    if isinstance(e, HTTPException):
        detail = e.detail
        if isinstance(detail, dict):
            detail = detail.get("details") or detail.get("message") or detail
        return f"{detail}"
    cause = e.__cause__ or e
    return f"{type(e).__name__}: {cause}"[:500]


def _finish(ctx: _Context, job: Job, success: bool, message: str, exception: str = "") -> None:
    reports = ctx.repos.group_reports
    report = reports.get_one(UUID(job.report_id))
    if report is None:
        report = reports.create(
            ReportCreate(
                name=f"Queued import ({job.kind})",
                category=ReportCategory.bulk_import,
                status=ReportSummaryStatus.in_progress,
                group_id=UUID(job.group_id),
            )
        )
    entry = ctx.repos.group_report_entries.create(
        ReportEntryCreate(report_id=report.id, success=success, message=message, exception=exception)
    )
    report.status = ReportSummaryStatus.success if success else ReportSummaryStatus.failure
    report.entries = [*report.entries, entry]
    reports.update(report.id, report)


async def _publish_created(ctx: _Context, job: Job, recipe: RecipeOut) -> None:
    """Sends the same "recipe created" notification as the original endpoints."""
    from mealie.services import urls
    from mealie.services.event_bus_service.event_bus_service import EventBusService
    from mealie.services.event_bus_service.event_types import EventOperation, EventRecipeData, EventTypes

    bus = EventBusService(session=ctx.session, translator=ctx.translator)
    message = ctx.translator.t(
        "notifications.generic-created-with-url",
        name=recipe.name,
        url=urls.recipe_url(ctx.group.slug, recipe.slug, get_app_settings().BASE_URL),
    )
    try:
        await asyncio.to_thread(
            bus.dispatch,
            integration_id=job.integration_id,
            group_id=recipe.group_id,
            household_id=recipe.household_id,
            event_type=EventTypes.recipe_created,
            document_data=EventRecipeData(operation=EventOperation.create, recipe_slug=recipe.slug),
            message=message,
        )
    except Exception:
        get_logger().exception(f"Queued import {job.id}: could not send the recipe-created event")


class _Gone(Exception):
    """The job's user, household or group no longer exists."""


def _context(session, job: Job) -> _Context:
    from mealie.lang.providers import get_locale_provider
    from mealie.repos.all_repositories import get_repositories

    group_id, household_id = UUID(job.group_id), UUID(job.household_id)
    repos = get_repositories(session, group_id=group_id, household_id=household_id)
    user = repos.users.get_one(UUID(job.user_id))
    household = repos.households.get_one(household_id)
    group = repos.groups.get_one(group_id)
    if not (user and household and group):
        raise _Gone()
    return _Context(repos, user, household, group, get_locale_provider(job.accept_language), session)


async def run_job(directory: Path, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
    """Runs one queued import to the end: a saved recipe or a failed report entry."""
    from mealie.db.db_setup import session_context

    global _semaphore
    _semaphore = _semaphore or asyncio.Semaphore(MAX_RUNNING)
    logger = get_logger()

    async with _semaphore:
        job = Job.load(directory)

        while True:
            with session_context() as session:
                try:
                    ctx = _context(session, job)
                except _Gone:
                    logger.error(
                        f"Dropping queued import {job.id}: its user, household or group no longer exists. "
                        f"Request: {json.dumps(job.request)[:500]}"
                    )
                    shutil.rmtree(directory, ignore_errors=True)
                    return

                # the recipes repository looks recipes up by slug unless told otherwise
                saved = ctx.repos.recipes.get_one(UUID(job.recipe_id), "id") if job.recipe_id else None
                if saved:
                    # saved before a restart, but not marked done
                    _finish(ctx, job, True, f"Imported recipe {saved.name} (saved before a restart)")
                    shutil.rmtree(directory, ignore_errors=True)
                    return

                if job.attempts >= MAX_ATTEMPTS:
                    _finish(ctx, job, False, f"Gave up after {job.attempts} attempts", "see the server log")
                    shutil.rmtree(directory, ignore_errors=True)
                    return

                job.attempts += 1
                job.recipe_id = None
                job.save(directory)

                try:
                    recipe = await _import(ctx, directory, job)
                except Exception as e:
                    logger.exception(f"Queued import {job.id} failed (attempt {job.attempts} of {MAX_ATTEMPTS})")
                    if _is_permanent(e) or job.attempts >= MAX_ATTEMPTS:
                        _finish(ctx, job, False, "Could not import the recipe", _describe(e))
                        shutil.rmtree(directory, ignore_errors=True)
                        return
                    delay = RETRY_DELAYS[min(job.attempts, len(RETRY_DELAYS)) - 1]
                else:
                    _finish(ctx, job, True, f"Imported recipe {recipe.name}")
                    await _publish_created(ctx, job, recipe)
                    shutil.rmtree(directory, ignore_errors=True)
                    logger.info(f"Queued import {job.id} saved recipe {recipe.slug}")
                    return

            await sleep(delay)


# ==========================================================================================
# Startup


async def resume_queued_imports() -> None:
    """Restarts the imports a restart interrupted, oldest first."""
    directory = queue_dir()
    if not directory.is_dir():
        return

    for leftover in directory.glob(".incoming-*"):
        # never fully written, so its request never returned 202
        shutil.rmtree(leftover, ignore_errors=True)

    jobs = [d for d in directory.iterdir() if d.is_dir() and (d / "job.json").is_file()]
    for job_dir in sorted(jobs, key=lambda d: (d / "job.json").stat().st_mtime):
        get_logger().info(f"Resuming queued import {job_dir.name}")
        _start(job_dir)


def start_resuming_queued_imports() -> None:
    if get_app_settings().WORKERS > 1:
        get_logger().warning("Not resuming queued imports: only supported with a single worker")
        return

    task = asyncio.create_task(resume_queued_imports())
    _running.add(task)
    task.add_done_callback(_running.discard)
