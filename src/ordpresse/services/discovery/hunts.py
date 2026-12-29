"""Concept Hunters ('Bog-Jagter') combining concept_score (0.45) and taste_score (0.55)."""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable, Optional

import httpx

from ordpresse.db import Database
from ordpresse.services.discovery.enrichment import (
    fetch_openlibrary_search,
    profile_candidates_concurrently,
    verify_book_candidate_externally,
)
from ordpresse.services.discovery.llm_client import (
    JSONParseError,
    LLMCaller,
    LLMRateLimitError,
    call_json_llm,
    extract_partial_json_array_objects,
)
from ordpresse.services.discovery.schemas import HuntEvalBatchResponse, HuntEvalItem
from ordpresse.services.discovery.store import (
    _is_candidate_blocked,
    get_discovery_config,
    get_excluded_book_keys,
    get_hunt,
    get_taste_summary,
    list_non_signal_candidates,
    normalize_lang_code,
    touch_hunt_last_run,
    upsert_book_candidate,
    upsert_hunt_match,
)

logger = logging.getLogger(__name__)

CONCEPT_GATE = 60.0
BATCH_SIZE = 10
_METADATA_ONLY_TASTE_REASON = "Baseret på metadata (ingen LLM konfigureret)."
_HUNT_STOPWORDS = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "into", "about", "where",
    "when", "what", "which", "while", "books", "book", "novel", "novels", "story",
    "stories", "jeg", "leder", "efter", "gerne", "med", "som", "den", "det", "der",
    "til", "fra", "ved", "ikke", "også", "eller", "men", "bøger", "bog", "roman",
    "romaner", "historie", "historier", "omkring", "focus", "fokus",
})


def _tokenize(text: str) -> set[str]:
    return {
        t
        for t in re.findall(r"[a-z0-9æøå]{3,}", (text or "").lower())
        if t not in _HUNT_STOPWORDS
    }


def _local_overlap_score(hunt: dict[str, Any], cand: dict[str, Any]) -> tuple[float, float, str, str]:
    """Deterministic fallback score when no LLM API key is configured."""
    desc_tokens = _tokenize(hunt.get("description", ""))
    shelf_tokens = _tokenize(" ".join(hunt.get("seed_shelves") or []))
    seed_authors = {a.lower() for a in (hunt.get("seed_authors") or [])}

    cand_text = " ".join([
        cand.get("title") or "",
        cand.get("author") or "",
        str((cand.get("raw_context") or {}).get("description") or ""),
        " ".join((cand.get("raw_context") or {}).get("tags") or []),
        " ".join((cand.get("raw_context") or {}).get("subjects") or []),
        json.dumps(cand.get("profile") or {}, ensure_ascii=False),
    ])
    cand_tokens = _tokenize(cand_text)
    author_low = (cand.get("author") or "").strip().lower()

    concept = 20.0
    hits: list[str] = []
    if author_low and any(sa in author_low for sa in seed_authors):
        concept += 50.0
        hits.append("match på seed-forfatter")
    if desc_tokens:
        ov = len(desc_tokens & cand_tokens)
        concept += min(50.0, ov * 12.0)
        if ov > 0:
            hits.append(f"{ov} nøgleord matcher")
    if shelf_tokens:
        sov = len(shelf_tokens & cand_tokens)
        concept += min(30.0, sov * 12.0)
        if sov > 0:
            hits.append("hylde-overlap")

    concept_score = min(100.0, concept)
    taste_score = 55.0
    evidence = (
        f"Metadata-match ({', '.join(hits)}) — tilføj LLM-nøgle for dyb AI-vurdering."
        if hits
        else "Lavt metadata-overlap."
    )
    return concept_score, taste_score, evidence[:180], _METADATA_ONLY_TASTE_REASON


async def _gather_hunt_candidates(
    db: Database,
    hunt: dict[str, Any],
    cfg: dict[str, Any],
    *,
    max_candidates: int = 20,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    llm_caller: Optional[LLMCaller] = None,
) -> tuple[list[dict[str, Any]], int]:
    excl_gr, excl_norm = get_excluded_book_keys(db)
    blocked_authors = {a.lower() for a in cfg.get("blocked_authors") or []}
    blocked_genres = {g.lower() for g in cfg.get("blocked_genres") or []}
    hunt_langs = {normalize_lang_code(x) for x in (hunt.get("languages") or []) if normalize_lang_code(x)}

    queries: list[str] = []
    for sa in (hunt.get("seed_authors") or [])[:3]:
        queries.append(sa)
    for sh in (hunt.get("seed_shelves") or [])[:2]:
        queries.append(sh)
    if hunt.get("description"):
        desc_terms = [
            tok
            for tok in re.findall(r"[a-zA-ZæøåÆØÅ0-9]{4,}", hunt["description"].lower())
            if tok not in _HUNT_STOPWORDS
        ]
        if desc_terms:
            queries.append(" ".join(dict.fromkeys(desc_terms[:4])))

    kwargs: dict[str, Any] = {"timeout": httpx.Timeout(8.0, connect=5.0), "follow_redirects": True}
    if transport is not None:
        kwargs["transport"] = transport

    rejected_hallucinations = 0
    async with httpx.AsyncClient(**kwargs) as client:
        # Optional LLM extraction of clean search queries (handles Danish descriptions -> English/Danish terms)
        if hunt.get("description") and (llm_caller is not None or str(cfg.get("llm_api_key") or "").strip()):
            try:
                q_raw = await call_json_llm(
                    cfg,
                    system_prompt=(
                        "Udled 2-3 korte søgetermer (1-3 ord hver, primært engelsk for OpenLibrary) "
                        "fra bog-jagtens beskrivelse. Returnér KUN JSON: {\"queries\": [\"term1\", \"term2\"]}"
                    ),
                    user_prompt=hunt["description"],
                    temperature=0.1,
                    retries=0,
                    timeout=30.0,
                    max_tokens=2048,
                    transport=transport,
                    llm_caller=llm_caller,
                )
                llm_qs = q_raw.get("queries")
                if isinstance(llm_qs, list):
                    for lq in llm_qs[:3]:
                        clean_lq = str(lq or "").strip()[:60]
                        if clean_lq and clean_lq not in queries:
                            queries.insert(0, clean_lq)
            except LLMRateLimitError:
                raise
            except Exception:
                pass

        for q in queries[:4]:
            ol_hits = await fetch_openlibrary_search(client, q, limit=6)
            for hit in ol_hits:
                hit["source"] = "hunt"
                upsert_book_candidate(db, hit)

        # LLM-seeded proposals (strictly verified against OpenLibrary/Hardcover)
        if llm_caller is not None or str(cfg.get("llm_api_key") or "").strip():
            system_prompt = (
                "Foreslå op til 12 konkrete, virkelige bøger der passer præcist til følgende bog-jagt.\n"
                "Returnér KUN et enkelt gyldigt JSON-objekt:\n"
                '{"proposals": [{"title": "Bogtitel", "author": "Forfatter", "language": "en|da"}]}'
            )
            user_prompt = json.dumps(
                {
                    "hunt_name": hunt["name"],
                    "description": hunt["description"],
                    "seed_authors": hunt.get("seed_authors") or [],
                    "seed_shelves": hunt.get("seed_shelves") or [],
                    "languages": list(hunt_langs) or ["da", "en"],
                },
                ensure_ascii=False,
            )
            try:
                raw = await call_json_llm(
                    cfg,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    temperature=0.5,
                    retries=1,
                    timeout=60.0,
                    max_tokens=4096,
                    transport=transport,
                    llm_caller=llm_caller,
                )
                proposals = raw.get("proposals") if isinstance(raw.get("proposals"), list) else []
                for prop in proposals[:15]:
                    if not isinstance(prop, dict):
                        continue
                    t = str(prop.get("title") or "").strip()
                    a = str(prop.get("author") or "").strip()
                    if not t or not a:
                        continue
                    ver = await verify_book_candidate_externally(t, a, cfg, client=client)
                    if ver is None:
                        rejected_hallucinations += 1
                        continue
                    ver["source"] = "hunt"
                    if not ver.get("language") and prop.get("language"):
                        ver["language"] = normalize_lang_code(str(prop["language"]))
                    upsert_book_candidate(db, ver)
            except LLMRateLimitError:
                raise
            except Exception as exc:
                logger.warning("Hunt LLM seeding failed for hunt %s: %s", hunt.get("id"), exc)

    # Combine all non-signal candidates so signal rows never crowd out hunt/CF/TBR candidates
    all_cands = list_non_signal_candidates(db, limit=1000)
    eligible: list[tuple[float, dict[str, Any]]] = []
    for c in all_cands:
        gid = c.get("goodreads_id") or ""
        nk = c.get("normalized_key") or ""
        if (gid and gid in excl_gr) or (nk and nk in excl_norm):
            continue
        if _is_candidate_blocked(c, blocked_authors, blocked_genres):
            continue
        if hunt_langs and c.get("language") and normalize_lang_code(c["language"]) not in hunt_langs:
            continue
        c_score, _, _, _ = _local_overlap_score(hunt, c)
        boost = 10.0 if c.get("source") == "hunt" else 0.0
        eligible.append((c_score + boost, c))

    eligible.sort(key=lambda pair: pair[0], reverse=True)
    return [c for _, c in eligible[:max_candidates]], rejected_hallucinations


async def evaluate_hunt_batches(
    hunt: dict[str, Any],
    taste_summary: dict[str, Any],
    candidates: list[dict[str, Any]],
    cfg: dict[str, Any],
    *,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    llm_caller: Optional[LLMCaller] = None,
) -> tuple[dict[int, HuntEvalItem], list[str]]:
    """Evaluate candidates in batches of 10 with BOTH hunt description and user_taste_summary."""
    results_map: dict[int, HuntEvalItem] = {}
    warnings: list[str] = []

    system_prompt = (
        "Du evaluerer bogkandidater mod BÅDE en specifik bog-jagt og brugerens generelle smagsprofil.\n"
        "Returnér KUN et enkelt gyldigt JSON-objekt:\n"
        "{\n"
        '  "results": [\n'
        "    {\n"
        '      "candidate_index": 1,\n'
        '      "reasoning": "Kort vurdering af koncept-match og smags-match (maks 240 tegn)",\n'
        '      "concept_score": 0-100,\n'
        '      "taste_score": 0-100,\n'
        '      "evidence_summary": "1 kort sætning på dansk om hvorfor/hvordan bogen rammer jagten",\n'
        '      "taste_match_reason": "1 kort sætning på dansk om hvorfor bogen passer til smagen"\n'
        "    }\n"
        "  ]\n"
        "}"
    )

    for start in range(0, len(candidates), BATCH_SIZE):
        batch = candidates[start : start + BATCH_SIZE]
        idx_to_cid: dict[int, int] = {}
        payload_cands: list[dict[str, Any]] = []
        for idx, c in enumerate(batch, start=1):
            idx_to_cid[idx] = int(c["id"])
            entry: dict[str, Any] = {
                "candidate_index": idx,
                "title": c.get("title", ""),
                "author": c.get("author", ""),
                "language": c.get("language", ""),
                "pages": c.get("pages") or None,
            }
            if c.get("profile"):
                entry["book_profile"] = c["profile"]
            else:
                ctx = c.get("raw_context") or {}
                if ctx.get("description"):
                    entry["blurb"] = str(ctx["description"])[:400]
                if ctx.get("tags") or ctx.get("subjects"):
                    entry["tags"] = (ctx.get("tags") or ctx.get("subjects") or [])[:8]
            payload_cands.append(entry)

        user_prompt = json.dumps(
            {
                "hunt": {
                    "name": hunt["name"],
                    "description": hunt["description"],
                    "seed_authors": hunt.get("seed_authors") or [],
                    "seed_shelves": hunt.get("seed_shelves") or [],
                },
                "taste_profile": {
                    "core_summary": taste_summary.get("core_summary") or "",
                    "hypotheses": [
                        {"statement": h["statement"], "polarity": h.get("polarity")}
                        for h in (taste_summary.get("hypotheses") or [])
                        if h.get("status") != "rejected"
                    ],
                },
                "candidates": payload_cands,
            },
            ensure_ascii=False,
        )

        def _parse(raw_list: list[Any]) -> dict[int, HuntEvalItem]:
            cleaned: list[dict[str, Any]] = []
            seen: set[int] = set()
            for it in raw_list:
                if not isinstance(it, dict):
                    continue
                try:
                    cidx = int(it.get("candidate_index"))
                except (TypeError, ValueError):
                    continue
                if cidx < 1 or cidx > len(batch) or cidx in seen:
                    continue
                seen.add(cidx)
                try:
                    cs = max(0, min(100, int(round(float(it.get("concept_score", 0))))))
                    ts = max(0, min(100, int(round(float(it.get("taste_score", 0))))))
                except (TypeError, ValueError):
                    continue
                cleaned.append({
                    "candidate_index": cidx,
                    "reasoning": str(it.get("reasoning") or "").strip()[:240],
                    "concept_score": cs,
                    "taste_score": ts,
                    "evidence_summary": str(it.get("evidence_summary") or "").strip()[:180],
                    "taste_match_reason": str(it.get("taste_match_reason") or "").strip()[:160],
                })
            if not cleaned:
                return {}
            validated = HuntEvalBatchResponse.model_validate({"results": cleaned})
            out: dict[int, HuntEvalItem] = {}
            for item in validated.results:
                cid = idx_to_cid.get(item.candidate_index)
                if cid is not None:
                    out[cid] = item
            return out

        parsed: dict[int, HuntEvalItem] = {}
        last_err: Optional[Exception] = None
        last_raw = ""
        for _attempt in range(2):
            try:
                raw = await call_json_llm(
                    cfg,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    temperature=0.1,
                    retries=0,
                    timeout=90.0,
                    max_tokens=6144,
                    transport=transport,
                    llm_caller=llm_caller,
                )
                raw_results = raw.get("results") if isinstance(raw.get("results"), list) else []
                parsed = _parse(raw_results)
                if not parsed:
                    raise ValueError("Jagt-evaluering returnerede 0 gyldige elementer.")
                last_err = None
                break
            except LLMRateLimitError:
                raise
            except Exception as exc:
                last_err = exc
                if isinstance(exc, JSONParseError) and exc.raw_content:
                    last_raw = exc.raw_content

        if not parsed and last_raw:
            salvaged = extract_partial_json_array_objects(last_raw, "results")
            if salvaged:
                parsed = _parse(salvaged)
                if parsed:
                    last_err = None

        if last_err is not None and not parsed:
            warnings.append(f"hunt_batch:{start // BATCH_SIZE + 1}: {last_err}")
        results_map.update(parsed)

    return results_map, warnings


async def run_book_hunt(
    db: Database,
    hunt_id: int,
    *,
    cfg: Optional[dict[str, Any]] = None,
    max_candidates: int = 20,
    force: bool = False,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    llm_caller: Optional[LLMCaller] = None,
    progress_cb: Optional[Callable[[int, str], None]] = None,
) -> dict[str, Any]:
    hunt = get_hunt(db, hunt_id)
    if hunt is None:
        raise LookupError("Bog-jagt blev ikke fundet.")

    cfg = cfg or get_discovery_config(db, include_secrets=True)
    llm_ready = llm_caller is not None or bool(str(cfg.get("llm_api_key") or "").strip())

    if progress_cb:
        progress_cb(20, f"Søger kandidater til '{hunt['name']}'...")
    try:
        candidates, rejected_hallucinations = await _gather_hunt_candidates(
            db,
            hunt,
            cfg,
            max_candidates=max_candidates,
            transport=transport,
            llm_caller=llm_caller,
        )
    except LLMRateLimitError as exc:
        return {
            "status": "rate_limited",
            "hunt_id": hunt_id,
            "mode": "llm",
            "error": str(exc),
            "evaluated": 0,
            "matches_above_gate": 0,
            "rejected_hallucinations": 0,
            "warnings": [str(exc)],
        }

    if not force and candidates:
        if llm_ready:
            already_eval = {
                int(r[0])
                for r in db.cache_conn.execute(
                    "SELECT candidate_id FROM book_hunt_matches WHERE hunt_id = ? AND taste_match_reason != ?",
                    (int(hunt_id), _METADATA_ONLY_TASTE_REASON),
                ).fetchall()
            }
        else:
            already_eval = {
                int(r[0])
                for r in db.cache_conn.execute(
                    "SELECT candidate_id FROM book_hunt_matches WHERE hunt_id = ?",
                    (int(hunt_id),),
                ).fetchall()
            }
        candidates = [c for c in candidates if int(c["id"]) not in already_eval]

    if not candidates:
        touch_hunt_last_run(db, hunt_id)
        return {
            "status": "completed",
            "hunt_id": hunt_id,
            "mode": "llm" if llm_ready else "metadata_only",
            "evaluated": 0,
            "matches_above_gate": 0,
            "rejected_hallucinations": rejected_hallucinations,
        }

    if not llm_ready:
        matches_above = 0
        for c in candidates:
            cs, ts, ev, tm = _local_overlap_score(hunt, c)
            if cs >= CONCEPT_GATE:
                matches_above += 1
            upsert_hunt_match(
                db,
                hunt_id=hunt_id,
                candidate_id=int(c["id"]),
                concept_score=cs,
                taste_score=ts,
                evidence_summary=ev,
                taste_match_reason=tm,
            )
        touch_hunt_last_run(db, hunt_id)
        return {
            "status": "completed",
            "hunt_id": hunt_id,
            "mode": "metadata_only",
            "evaluated": len(candidates),
            "matches_above_gate": matches_above,
            "rejected_hallucinations": 0,
        }

    if progress_cb:
        progress_cb(55, f"Profilerer {len(candidates)} jagtkandidater...")
    try:
        profiled = await profile_candidates_concurrently(
            db, candidates, cfg, concurrency=4, transport=transport, llm_caller=llm_caller
        )
    except LLMRateLimitError as exc:
        logger.warning("Hunt %s profiling stopped on HTTP 429: %s", hunt_id, exc)
        return {
            "status": "rate_limited",
            "hunt_id": hunt_id,
            "mode": "llm",
            "error": str(exc),
            "evaluated": 0,
            "matches_above_gate": 0,
            "rejected_hallucinations": rejected_hallucinations,
            "warnings": [str(exc)],
        }

    taste_summary = get_taste_summary(db) or {"core_summary": "", "hypotheses": []}
    if progress_cb:
        progress_cb(80, "Evaluerer koncept- og smagsmatch...")
    try:
        eval_map, warnings = await evaluate_hunt_batches(
            hunt, taste_summary, profiled, cfg, transport=transport, llm_caller=llm_caller
        )
    except LLMRateLimitError as exc:
        logger.warning("Hunt %s evaluation stopped on HTTP 429: %s", hunt_id, exc)
        return {
            "status": "rate_limited",
            "hunt_id": hunt_id,
            "mode": "llm",
            "error": str(exc),
            "evaluated": 0,
            "matches_above_gate": 0,
            "rejected_hallucinations": rejected_hallucinations,
            "warnings": [str(exc)],
        }

    if not eval_map and warnings:
        logger.warning("Hunt %s returned 0 evaluations with warnings; returning partial_error.", hunt_id)
        return {
            "status": "partial_error",
            "hunt_id": hunt_id,
            "mode": "llm",
            "evaluated": 0,
            "matches_above_gate": 0,
            "rejected_hallucinations": rejected_hallucinations,
            "warnings": warnings[:10],
        }

    matches_above = 0
    for cid, item in eval_map.items():
        if item.concept_score >= CONCEPT_GATE:
            matches_above += 1
        upsert_hunt_match(
            db,
            hunt_id=hunt_id,
            candidate_id=cid,
            concept_score=float(item.concept_score),
            taste_score=float(item.taste_score),
            reasoning=item.reasoning,
            evidence_summary=item.evidence_summary,
            taste_match_reason=item.taste_match_reason,
        )
    touch_hunt_last_run(db, hunt_id)
    if progress_cb:
        progress_cb(100, f"Færdig — {matches_above} stærke matches!")
    return {
        "status": "completed",
        "hunt_id": hunt_id,
        "mode": "llm",
        "evaluated": len(eval_map),
        "matches_above_gate": matches_above,
        "rejected_hallucinations": rejected_hallucinations,
        "warnings": warnings[:10],
    }
