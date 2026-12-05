"""better-mealie: bulk imports survive a restart (queue file on disk, resumed at startup)."""

import json
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest

from mealie.schema.recipe.recipe import RecipeUrlBulkCreate, RecipeUrlCreate
from mealie.schema.reports.reports import ReportSummaryStatus
from mealie.services.scraper import recipe_bulk_scraper as bulk

GROUP_ID, HOUSEHOLD_ID, USER_ID = uuid4(), uuid4(), uuid4()


class FakeReports:
    def __init__(self):
        self.reports: dict = {}

    def create(self, data):
        report = SimpleNamespace(id=uuid4(), status=data.status, entries=[])
        self.reports[report.id] = report
        return report

    def get_one(self, report_id):
        return self.reports.get(report_id)

    def update(self, report_id, report):
        self.reports[report_id] = report


class FakeEntries:
    def __init__(self):
        self.saved: list = []
        self.fail = False

    def create(self, entry):
        if self.fail:
            raise RuntimeError("database is gone")
        saved = SimpleNamespace(success=entry.success, message=entry.message)
        self.saved.append(saved)
        return saved


class FakeRecipes:
    def __init__(self, imported_urls=()):
        self.imported_urls = set(imported_urls)

    def count_all(self, match_key=None, match_value=None):
        assert match_key == "org_url"
        return int(match_value in self.imported_urls)


def make_repos(imported_urls=()):
    return SimpleNamespace(
        group_reports=FakeReports(),
        group_report_entries=FakeEntries(),
        group_recipes=FakeRecipes(imported_urls),
        users=SimpleNamespace(get_one=lambda i: SimpleNamespace(id=i) if i == USER_ID else None),
        households=SimpleNamespace(get_one=lambda i: SimpleNamespace(id=i) if i == HOUSEHOLD_ID else None),
        groups=SimpleNamespace(get_one=lambda i: SimpleNamespace(id=i) if i == GROUP_ID else None),
    )


class FakeRecipeService:
    created: list = []

    def __init__(self, repos, user, household, translator):
        self.repos, self.user, self.household = repos, user, household
        self.group_recipes = repos.group_recipes
        self.logger = SimpleNamespace(error=lambda *a: None, exception=lambda *a: None)

    def create_one(self, recipe):
        FakeRecipeService.created.append(recipe.name)


@pytest.fixture(autouse=True)
def queue(monkeypatch, tmp_path):
    monkeypatch.setattr(bulk, "queue_dir", lambda: tmp_path)
    monkeypatch.setattr(bulk, "RecipeService", FakeRecipeService)
    FakeRecipeService.created = []
    return tmp_path


@pytest.fixture()
def scraped(monkeypatch, queue):
    """Fakes scraping. Links containing 'bad' fail; each call records whether the queue file existed."""
    calls: list[tuple[str, bool]] = []

    async def fake_create_from_html(url, repos, translator):
        calls.append((url, any(queue.glob("*.json"))))
        if "bad" in url:
            raise ValueError("no recipe here")
        return SimpleNamespace(name=f"recipe from {url}", tags=None, recipe_category=None), None

    monkeypatch.setattr(bulk, "create_from_html", fake_create_from_html)
    return calls


def make_scraper(repos):
    service = FakeRecipeService(repos, SimpleNamespace(id=USER_ID), SimpleNamespace(id=HOUSEHOLD_ID), translator=None)
    return bulk.RecipeBulkScraperService(service, repos, SimpleNamespace(id=GROUP_ID), translator=None)


def bulk_of(*urls):
    return RecipeUrlBulkCreate(imports=[RecipeUrlCreate(url=u) for u in urls])


@pytest.mark.asyncio
async def test_scrape_queues_links_on_disk_until_done(queue, scraped):
    repos = make_repos()
    scraper = make_scraper(repos)
    scraper.get_report_id()

    await scraper.scrape(bulk_of("https://a.example/1", "https://a.example/2"))

    assert sorted(scraped) == [("https://a.example/1", True), ("https://a.example/2", True)]
    assert list(queue.iterdir()) == []
    assert sorted(FakeRecipeService.created) == ["recipe from https://a.example/1", "recipe from https://a.example/2"]
    assert scraper.report.status == ReportSummaryStatus.success


@pytest.mark.asyncio
async def test_failed_link_is_reported_and_queue_cleared(queue, scraped):
    repos = make_repos()
    scraper = make_scraper(repos)
    scraper.get_report_id()

    await scraper.scrape(bulk_of("https://a.example/good", "https://a.example/bad"))

    messages = sorted(e.message for e in repos.group_report_entries.saved)
    assert messages == [
        "Successfully imported recipe recipe from https://a.example/good",
        "failed to scrape url https://a.example/bad",
    ]
    assert scraper.report.status == ReportSummaryStatus.partial
    assert list(queue.iterdir()) == []


@pytest.mark.asyncio
async def test_unexpected_error_leaves_links_queued(queue, scraped):
    repos = make_repos()
    repos.group_report_entries.fail = True
    scraper = make_scraper(repos)
    scraper.get_report_id()

    with pytest.raises(RuntimeError):
        await scraper.scrape(bulk_of("https://a.example/1"))

    (queued,) = queue.glob("*.json")
    assert json.loads(queued.read_text())["imports"]["imports"][0]["url"] == "https://a.example/1"


def write_queue_file(queue, report_id, *urls, user_id=USER_ID):
    path = queue / f"{report_id}.json"
    path.write_text(
        json.dumps(
            {
                "report_id": str(report_id),
                "group_id": str(GROUP_ID),
                "household_id": str(HOUSEHOLD_ID),
                "user_id": str(user_id),
                "imports": bulk_of(*urls).model_dump(mode="json"),
            }
        )
    )
    return path


@pytest.fixture()
def resume_repos(monkeypatch):
    holder = {}

    @contextmanager
    def fake_session_context():
        yield None

    monkeypatch.setattr("mealie.db.db_setup.session_context", fake_session_context)
    monkeypatch.setattr("mealie.repos.all_repositories.get_repositories", lambda *a, **k: holder["repos"])
    monkeypatch.setattr("mealie.lang.providers.get_locale_provider", lambda *a: None)
    return holder


@pytest.mark.asyncio
async def test_resume_runs_interrupted_import_and_skips_done_links(queue, scraped, resume_repos):
    repos = make_repos(imported_urls={"https://a.example/done"})
    resume_repos["repos"] = repos
    report = repos.group_reports.create(SimpleNamespace(status=ReportSummaryStatus.in_progress))
    report.entries = [SimpleNamespace(success=True, message="Successfully imported recipe earlier")]
    write_queue_file(queue, report.id, "https://a.example/done", "https://a.example/new")

    await bulk.resume_bulk_imports()

    assert [url for url, _ in scraped] == ["https://a.example/new"]
    assert FakeRecipeService.created == ["recipe from https://a.example/new"]
    assert [e.success for e in report.entries] == [True, True, True]
    assert report.status == ReportSummaryStatus.success
    assert list(queue.iterdir()) == []


@pytest.mark.asyncio
async def test_resume_drops_import_whose_user_is_gone(queue, scraped, resume_repos):
    resume_repos["repos"] = make_repos()
    write_queue_file(queue, uuid4(), "https://a.example/1", user_id=uuid4())

    await bulk.resume_bulk_imports()

    assert scraped == []
    assert list(queue.iterdir()) == []


@pytest.mark.asyncio
async def test_resume_keeps_import_that_fails_again(queue, scraped, resume_repos):
    repos = make_repos()
    repos.group_report_entries.fail = True
    resume_repos["repos"] = repos
    path = write_queue_file(queue, uuid4(), "https://a.example/1")

    await bulk.resume_bulk_imports()

    assert path.exists()
