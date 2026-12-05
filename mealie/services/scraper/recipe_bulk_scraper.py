import asyncio
import json
import os
from pathlib import Path
from uuid import UUID

from pydantic import UUID4

from mealie.core.config import get_app_dirs, get_app_settings
from mealie.core.root_logger import get_logger
from mealie.lang.providers import Translator
from mealie.repos.repository_factory import AllRepositories
from mealie.schema.recipe.recipe import RecipeUrlBulkCreate, RecipeUrlCreate
from mealie.schema.recipe.recipe_organizers import ToolDraft
from mealie.schema.reports.reports import (
    ReportCategory,
    ReportCreate,
    ReportEntryCreate,
    ReportEntryOut,
    ReportSummaryStatus,
)
from mealie.schema.user.user import GroupOut
from mealie.services._base_service import BaseService
from mealie.services.recipe.recipe_service import RecipeService
from mealie.services.scraper.scraped_extras import ScraperContext
from mealie.services.scraper.scraper import create_from_html

QUEUE_DIR_NAME = "bulk-import-queue"
"""
better-mealie: every bulk import is written here before its links are scraped and removed once
they all are, so a restart part-way through (an image update, a crash) doesn't lose the links.
"""


def queue_dir() -> Path:
    return get_app_dirs().DATA_DIR / QUEUE_DIR_NAME


class RecipeBulkScraperService(BaseService):
    report_entries: list[ReportEntryOut]
    """Entries this run saved, each as soon as its link was done"""

    def __init__(self, service: RecipeService, repos: AllRepositories, group: GroupOut, translator: Translator) -> None:
        self.service = service
        self.repos = repos
        self.group = group
        self.report = None
        self.report_entries = []
        self.prior_entries: list[ReportEntryOut] = []
        """Entries saved before a restart, when resuming"""
        self.queue_file: Path | None = None
        self.translator = translator

        super().__init__()

    def get_report_id(self) -> UUID4:
        import_report = ReportCreate(
            name="Bulk Import",
            category=ReportCategory.bulk_import,
            status=ReportSummaryStatus.in_progress,
            group_id=self.group.id,
        )

        self.report = self.repos.group_reports.create(import_report)
        return self.report.id

    def _save_entry(self, success: bool, message: str, exception: str = "") -> None:
        entry = ReportEntryCreate(report_id=self.report.id, success=success, message=message, exception=exception)
        self.report_entries.append(self.repos.group_report_entries.create(entry))

    def _add_error_entry(self, message: str, exception: str = "") -> None:
        self._save_entry(False, message, exception)

    def _finish_report(self) -> None:
        entries = self.prior_entries + self.report_entries
        is_success = all(entry.success for entry in entries)
        is_failure = not any(entry.success for entry in entries)

        if is_success:
            self.report.status = ReportSummaryStatus.success

        if is_failure:
            self.report.status = ReportSummaryStatus.failure

        if not is_success and not is_failure:
            self.report.status = ReportSummaryStatus.partial

        self.report.entries = entries
        self.repos.group_reports.update(self.report.id, self.report)

    def _write_queue_file(self, urls: RecipeUrlBulkCreate) -> None:
        """Writes the import to disk, durably, so resume_bulk_imports can run it again after a restart."""

        path = queue_dir() / f"{self.report.id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "report_id": str(self.report.id),
            "group_id": str(self.group.id),
            "household_id": str(self.service.household.id),
            "user_id": str(self.service.user.id),
            "imports": urls.model_dump(mode="json"),
        }

        tmp = path.with_suffix(".tmp")
        with tmp.open("w") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        self.queue_file = path

    def _already_imported(self, url: str) -> bool:
        return self.service.group_recipes.count_all(match_key="org_url", match_value=url) > 0

    async def _scrape_one(self, item: RecipeUrlCreate, resumed: bool) -> None:
        url = item.url

        if resumed and self._already_imported(url):
            # saved before the restart, but its entry may not have been
            self._save_entry(True, f"Skipped {url}: it was imported before a restart")
            return

        try:
            recipe, extras = await create_from_html(url, self.repos, self.translator)
            if extras:
                ctx = ScraperContext(self.repos)
                recipe.tools = [ToolDraft.model_validate(tool) for tool in extras.use_tools(ctx)]
        except Exception as e:
            self.service.logger.error(f"failed to scrape url during bulk url import {url}")
            self.service.logger.exception(e)
            self._add_error_entry(f"failed to scrape url {url}", str(e))
            return

        if item.tags:
            recipe.tags = item.tags

        if item.categories:
            recipe.recipe_category = item.categories

        # saved as soon as it's scraped, so a restart only repeats the links that weren't done yet
        try:
            self.service.create_one(recipe)
        except Exception as e:
            self.service.logger.error(f"Failed to save recipe to database during bulk url import {url}")
            self.service.logger.exception(e)
            self._add_error_entry(f"Failed to save recipe to database during bulk url import {url}", str(e))
            return

        self._save_entry(True, f"Successfully imported recipe {recipe.name}")

    async def scrape(self, urls: RecipeUrlBulkCreate, resumed: bool = False) -> None:
        if self.report is None:
            self.get_report_id()

        if not resumed:
            self._write_queue_file(urls)

        sem = asyncio.Semaphore(3)

        async def _do(item: RecipeUrlCreate) -> None:
            async with sem:
                await self._scrape_one(item, resumed)

        # an unexpected error propagates and leaves the queue file, so the links run again next start
        await asyncio.gather(*(_do(item) for item in urls.imports))
        self._finish_report()

        if self.queue_file:
            self.queue_file.unlink(missing_ok=True)


async def resume_bulk_imports() -> None:
    """Runs the bulk imports a restart interrupted, oldest first."""

    logger = get_logger()
    directory = queue_dir()
    if not directory.is_dir():
        return

    for path in sorted(directory.glob("*.json"), key=lambda p: p.stat().st_mtime):
        try:
            await _resume_bulk_import(path)
        except Exception:
            logger.exception(f"Could not resume bulk import {path.name}; it stays queued for the next start")


async def _resume_bulk_import(path: Path) -> None:
    from mealie.db.db_setup import session_context
    from mealie.lang.providers import get_locale_provider
    from mealie.repos.all_repositories import get_repositories

    logger = get_logger()
    data = json.loads(path.read_text())
    urls = RecipeUrlBulkCreate.model_validate(data["imports"])

    with session_context() as session:
        group_id, household_id = UUID(data["group_id"]), UUID(data["household_id"])
        repos = get_repositories(session, group_id=group_id, household_id=household_id)
        user = repos.users.get_one(UUID(data["user_id"]))
        household = repos.households.get_one(household_id)
        group = repos.groups.get_one(group_id)
        if not (user and household and group):
            logger.error(
                f"Dropping bulk import {path.name}: its user, household or group no longer exists. "
                f"Links: {', '.join(item.url for item in urls.imports)}"
            )
            path.unlink(missing_ok=True)
            return

        # the request's language is gone; it only words the report's messages
        translator = get_locale_provider("en-US")
        scraper = RecipeBulkScraperService(RecipeService(repos, user, household, translator), repos, group, translator)
        scraper.queue_file = path
        scraper.report = repos.group_reports.get_one(UUID(data["report_id"]))
        if scraper.report:
            scraper.prior_entries = list(scraper.report.entries)

        logger.info(f"Resuming bulk import {path.stem} with {len(urls.imports)} link(s)")
        await scraper.scrape(urls, resumed=True)


_resume_tasks: set[asyncio.Task] = set()


def start_resuming_bulk_imports() -> None:
    """Called at startup. Resumes in the background, so a long queue doesn't hold up the app."""

    if get_app_settings().WORKERS > 1:
        # every worker would resume the same imports and save each recipe more than once
        get_logger().warning("Not resuming interrupted bulk imports: only supported with a single worker")
        return

    task = asyncio.create_task(resume_bulk_imports())
    _resume_tasks.add(task)
    task.add_done_callback(_resume_tasks.discard)
