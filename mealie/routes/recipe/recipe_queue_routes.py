"""
better-mealie: queued twins of POST /recipes/create/url, /create/html-or-json and /create/ai.

Each takes the same request as its original, writes it to disk and returns 202 with a report id
at once; the recipe is then created in the background (see services/scraper/recipe_import_queue).
"""

from typing import Annotated

from fastapi import File, Form, Header, HTTPException, status
from fastapi.datastructures import UploadFile

from mealie.routes._base import controller
from mealie.routes._base.routers import MealieCrudRoute, UserAPIRouter
from mealie.schema.recipe import ScrapeRecipe, ScrapeRecipeData
from mealie.schema.recipe.recipe_scraper import ScrapeRecipeAI
from mealie.schema.response.responses import ErrorResponse
from mealie.services.scraper import recipe_import_queue
from mealie.services.scraper.recipe_import_queue import JobKind

from ._base import BaseRecipeController

router = UserAPIRouter(prefix="/recipes", route_class=MealieCrudRoute)


@controller(router)
class RecipeQueueController(BaseRecipeController):
    async def _enqueue(self, kind: JobKind, request, accept_language: str | None, **files) -> dict:
        report_id = await recipe_import_queue.enqueue(
            kind=kind,
            request=request,
            repos=self.repos,
            user=self.user,
            household=self.household,
            integration_id=self.integration_id,
            accept_language=accept_language,
            **files,
        )
        return {"reportId": report_id}

    @router.post("/create/url/queue", status_code=202)
    async def queue_recipe_url(
        self, req: ScrapeRecipe, accept_language: Annotated[str | None, Header()] = None
    ) -> dict:
        """Queued twin of POST /recipes/create/url: returns a report id, and imports in the background."""
        return await self._enqueue(JobKind.url, req, accept_language)

    @router.post("/create/html-or-json/queue", status_code=202)
    async def queue_recipe_html_or_json(
        self, req: ScrapeRecipeData, accept_language: Annotated[str | None, Header()] = None
    ) -> dict:
        """Queued twin of POST /recipes/create/html-or-json: returns a report id, and imports in the background."""
        return await self._enqueue(JobKind.html_or_json, req, accept_language)

    @router.post("/create/ai/queue", status_code=202)
    async def queue_recipe_ai(
        self,
        content: Annotated[str | None, Form()] = None,
        url: Annotated[str | None, Form()] = None,
        translate_language: Annotated[str | None, Form(alias="translateLanguage")] = None,
        create_new_organizers: Annotated[bool, Form(alias="createNewOrganizers")] = False,
        images: list[UploadFile] = File(default_factory=list),
        documents: list[UploadFile] = File(default_factory=list),
        accept_language: Annotated[str | None, Header()] = None,
    ) -> dict:
        """Queued twin of POST /recipes/create/ai: returns a report id, and imports in the background."""
        images = [image for image in images if image.filename]
        documents = [document for document in documents if document.filename]
        if not (content or url or images or documents):
            # the same check the original makes, so an empty request fails now rather than in the queue
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=ErrorResponse.respond(message=self.t("recipe.import-errors.no-source")),
            )

        req = ScrapeRecipeAI(
            content=content,
            url=url,
            translate_language=translate_language,
            create_new_organizers=create_new_organizers,
        )
        return await self._enqueue(JobKind.ai, req, accept_language, images=images, documents=documents)
