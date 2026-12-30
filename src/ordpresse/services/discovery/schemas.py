"""Pydantic schemas for the Opdag AI-driven book recommendation engine."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator


class AuthorProfile(BaseModel):
    writing_style: str = Field(max_length=160)
    typical_themes: list[str] = Field(min_length=1, max_length=6)
    research_depth: Literal["low", "medium", "high"]
    melodrama_risk: Literal["low", "medium", "high"]
    short_summary: str = Field(max_length=320)


class BookProfile(BaseModel):
    primary_driver: Literal["plot", "character", "ideas_craft", "worldbuilding", "atmosphere"]
    realism_level: Literal[
        "grounded_historical",
        "contemporary_realistic",
        "hard_speculative",
        "soft_speculative",
        "fantastical",
    ]
    pacing: Literal["slow_burn", "steady", "fast"]
    prose_style: str = Field(max_length=120, description="Kort karakteristik af sprog, tone og dybde")
    primary_themes: list[str] = Field(min_length=2, max_length=6)
    strengths: list[str] = Field(min_length=1, max_length=4, description="2-4 konkrete grunde til at læsere elsker bogen")
    common_criticisms: list[str] = Field(
        min_length=1,
        max_length=4,
        description="2-4 typiske grunde til at læsere står af (fra 2-3★ mønstre)",
    )
    summary_of_appeal: str = Field(max_length=350, description="1-2 nøgterne sætninger om bogens kerne og appel")


class TasteHypothesis(BaseModel):
    id: str = Field(description="Kort stabilt slug-id, f.eks. 'h1'")
    statement: str = Field(max_length=240, description="Konkret, atomar smags-hypotese på dansk")
    polarity: Literal["like", "dislike", "nuance"]
    status: Literal["inferred", "confirmed", "rejected"] = "inferred"


class TasteSummaryOutput(BaseModel):
    core_summary: str = Field(max_length=3200, description="Maks. ~400 ord på dansk om læsesmag og mønstre")
    hypotheses: list[TasteHypothesis] = Field(min_length=0, max_length=12)


class CalibrationQuestion(BaseModel):
    tested_axis: str = Field(max_length=120)
    premise_a: str = Field(max_length=320)
    premise_b: str = Field(max_length=320)


class CalibrationBatchOutput(BaseModel):
    questions: list[CalibrationQuestion] = Field(min_length=3, max_length=5)


class RerankItem(BaseModel):
    candidate_index: int = Field(ge=1, le=10)
    reasoning: str = Field(max_length=240, description="1-2 sætninger før scoren")
    rerank_score: int = Field(ge=0, le=100)
    match_reason: str = Field(max_length=160, description="1 skarp sætning på dansk til brugeren")
    already_read_or_duplicate: bool = False


class RerankBatchResponse(BaseModel):
    results: list[RerankItem]


class HuntEvalItem(BaseModel):
    candidate_index: int = Field(ge=1, le=10)
    reasoning: str = Field(max_length=240)
    concept_score: int = Field(ge=0, le=100)
    taste_score: int = Field(ge=0, le=100)
    evidence_summary: str = Field(max_length=180)
    taste_match_reason: str = Field(max_length=160)


class HuntEvalBatchResponse(BaseModel):
    results: list[HuntEvalItem]


class SeededBookProposal(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    author: str = Field(min_length=1, max_length=160)
    language: str = "en"
    rationale: str = ""


# ---------------------------------------------------------------------
# API Request Payloads
# ---------------------------------------------------------------------


class DiscoveryConfigPatchPayload(BaseModel):
    llm_api_base_url: Optional[str] = None
    llm_api_key: Optional[str] = None
    clear_llm_api_key: bool = False
    llm_model: Optional[str] = None
    hardcover_api_token: Optional[str] = None
    clear_hardcover_token: bool = False
    enable_time_decay_beta: Optional[bool] = None
    blocked_authors: Optional[list[str]] = None
    blocked_genres: Optional[list[str]] = None
    preferred_languages: Optional[list[str]] = None
    auto_fetch_enabled: Optional[bool] = None
    auto_fetch_min_score: Optional[float] = Field(default=None, ge=50.0, le=100.0)
    auto_fetch_max_per_run: Optional[int] = Field(default=None, ge=1, le=10)
    auto_fetch_feeds: Optional[list[Literal["for_you", "tbr", "hunt"]]] = None
    auto_fetch_format: Optional[Literal["epub", "epub_or_pdf"]] = None


class HypothesisActionPayload(BaseModel):
    id: str = Field(..., min_length=1, max_length=64)
    action: Literal["confirm", "reject", "edit", "delete"]
    statement: Optional[str] = Field(default=None, max_length=240)


class TasteSummaryPatchPayload(BaseModel):
    enable_time_decay_beta: Optional[bool] = None
    recompute: bool = False
    hypothesis: Optional[HypothesisActionPayload] = None


class CalibrationRespondItem(BaseModel):
    tested_axis: str = Field(..., min_length=1, max_length=120)
    premise_a: str = Field(..., min_length=1, max_length=320)
    premise_b: str = Field(..., min_length=1, max_length=320)
    choice: Literal["A", "B", "both", "neither"]
    optional_note: Optional[str] = Field(default=None, max_length=240)


class CalibrationRespondBatch(BaseModel):
    responses: list[CalibrationRespondItem] = Field(..., min_length=1, max_length=10)


class HuntCreatePayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    description: str = Field(..., min_length=3, max_length=1000)
    seed_authors: list[str] = Field(default_factory=list)
    seed_shelves: list[str] = Field(default_factory=list)
    languages: Optional[list[str]] = None


class HuntPatchPayload(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=80)
    description: Optional[str] = Field(default=None, min_length=3, max_length=1000)
    seed_authors: Optional[list[str]] = None
    seed_shelves: Optional[list[str]] = None
    languages: Optional[list[str]] = None


class SignalPatchPayload(BaseModel):
    dnf_overridden: bool


class SignalKeyPatchPayload(BaseModel):
    signal_key: str = Field(..., min_length=1, max_length=300)
    dnf_overridden: bool


class CandidateMarkReadPayload(BaseModel):
    rating: Optional[int] = Field(default=None, ge=1, le=5)
    date_mode: Literal["unknown", "today", "year", "month", "date", "range"] = "unknown"
    year: Optional[int] = Field(default=None, ge=1900, le=2100)
    month: Optional[int] = Field(default=None, ge=1, le=12)
    started_at: Optional[str] = None
    finished_at: Optional[str] = None


class GoodreadsRatingsLookupPayload(BaseModel):
    candidate_ids: list[int] = Field(..., min_length=1, max_length=25)
    force: bool = False

    @field_validator("candidate_ids")
    @classmethod
    def _validate_positive_unique_ids(cls, value: list[int]) -> list[int]:
        out: list[int] = []
        seen: set[int] = set()
        for cid in value:
            if cid <= 0:
                raise ValueError("candidate_ids skal være positive heltal.")
            if cid not in seen:
                seen.add(cid)
                out.append(cid)
        if not out:
            raise ValueError("Mindst ét gyldigt candidate_id kræves.")
        return out
