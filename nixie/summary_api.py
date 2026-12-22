"""Owner-only summary generation and explicit review of proposed semantic facts."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, StrictBool

from .agent import NixieAgent
from .promotions import PromotionConflict
from .summaries import SummaryUnavailable, summarize

DocumentID = Annotated[str, Field(min_length=1, max_length=128)]


class SummaryIn(BaseModel, extra="forbid", str_strip_whitespace=True):
    source_ids: list[DocumentID] = Field(min_length=1, max_length=10)
    title: str | None = Field(default=None, min_length=1, max_length=120)
    topic: str | None = Field(default=None, min_length=1, max_length=120)


class ProposalIn(BaseModel, extra="forbid", str_strip_whitespace=True):
    summary_id: DocumentID
    text: str = Field(min_length=1, max_length=2000)
    confidence: float = Field(ge=0, le=1, strict=True, allow_inf_nan=False)
    supersedes_id: DocumentID | None = None


class ConfirmationIn(BaseModel, extra="forbid"):
    confirmed: StrictBool


def summary_routes(agent: NixieAgent) -> APIRouter:
    router = APIRouter()

    def require_integrity() -> None:
        if not agent.store.verify_archive():
            raise HTTPException(409, "Archive integrity check failed")

    @router.post("/archive/summaries")
    async def create_summary(body: SummaryIn) -> dict[str, Any]:
        await asyncio.to_thread(require_integrity)
        try:
            return await summarize(agent.archive, agent.llm, **body.model_dump())
        except KeyError as exc:
            raise HTTPException(404, "Unknown source document") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except SummaryUnavailable as exc:
            raise HTTPException(502, "Summary generation failed. No document was saved.") from exc

    @router.get("/promotions")
    def list_candidates(summary_id: str | None = None, status: str | None = None) -> dict[str, Any]:
        try:
            return {"items": agent.store.promotions(summary_id=summary_id, status=status)}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/promotions")
    def propose(body: ProposalIn) -> dict[str, Any]:
        require_integrity()
        try:
            return agent.store.propose_promotion(**body.model_dump())
        except KeyError as exc:
            raise HTTPException(404, "Unknown summary or predecessor") from exc
        except PromotionConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    def decide(candidate_id: str, action: str) -> dict[str, Any]:
        try:
            return agent.store.decide_promotion(candidate_id, action)
        except KeyError as exc:
            raise HTTPException(404, "Unknown candidate or predecessor") from exc
        except PromotionConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/promotions/{candidate_id}/confirm")
    def confirm(candidate_id: str, body: ConfirmationIn) -> dict[str, Any]:
        if not body.confirmed:
            raise HTTPException(422, "Explicit confirmation required")
        require_integrity()
        return decide(candidate_id, "confirm")

    @router.post("/promotions/{candidate_id}/reject")
    def reject(candidate_id: str) -> dict[str, Any]:
        return decide(candidate_id, "reject")

    @router.post("/promotions/{candidate_id}/undo")
    def undo(candidate_id: str) -> dict[str, Any]:
        return decide(candidate_id, "undo")

    return router
