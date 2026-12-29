"""Candidate funnel, hallucination-verified LLM seeding, and blind 3x10 precision reranker."""

from __future__ import annotations

import json
import logging
import math
import random
import statistics
from typing import Any, Callable, Optional

import httpx

from ordpresse.db import Database
from ordpresse.services.discovery.enrichment import (
    ensure_author_profile,
    fetch_goodreads_book_context,
    fetch_openlibrary_search,
    profile_candidates_concurrently,
    score_author_fit,
    verify_book_candidate_externally,
)
from ordpresse.services.discovery.llm_client import (
    JSONParseError,
    LLMCaller,
    LLMRateLimitError,
    call_json_llm,
    extract_partial_json_array_objects,
)
from ordpresse.services.discovery.schemas import RerankBatchResponse, RerankItem
from ordpresse.services.discovery.store import (
    _is_candidate_blocked,
    delete_stale_tbr_recommendations,
    get_discovery_config,
    get_excluded_book_keys,
    get_taste_summary,
    list_book_candidates,
    list_signals,
    replace_or_upsert_recommendations,
    upsert_book_candidate,
)
from ordpresse.services.discovery.taste import (
    is_taste_summary_stale,
    synthesize_taste_summary,
    taste_recompute_lock,
)

logger = logging.getLogger(__name__)

SAFE_TARGET = 21
WILDCARD_TARGET = 9
BATCH_SIZE = 10
WILDCARD_MIN_SCORE = 70


def _distribute_batches(
    safe_items: list[dict[str, Any]],
    wildcard_items: list[dict[str, Any]],
    *,
    rng: random.Random,
) -> list[list[dict[str, Any]]]:
    """Distribute up to 21 safe + 9 wildcards into up to 3 shuffled batches of max 10 (7 safe + 3 wildcards)."""
    total = len(safe_items) + len(wildcard_items)
    if total == 0:
        return []
    num_batches = min(3, max(1, int(math.ceil(total / BATCH_SIZE))))
    batches: list[list[dict[str, Any]]] = [[] for _ in range(num_batches)]
    for idx, item in enumerate(safe_items):
        batches[idx % num_batches].append(item)
    for idx, item in enumerate(wildcard_items):
        batches[idx % num_batches].append(item)
    non_empty: list[list[dict[str, Any]]] = []
    for b in batches:
        if not b:
            continue
        rng.shuffle(b)
        non_empty.append(b[:BATCH_SIZE])
    return non_empty


def _build_blind_book_payload(cand: dict[str, Any], candidate_index: int) -> dict[str, Any]:
    """Strictly blind candidate payload: NO source, wildcard flag, or internal DB id."""
    payload: dict[str, Any] = {
        "candidate_index": candidate_index,
        "title": cand.get("title", ""),
        "author": cand.get("author", ""),
        "language": cand.get("language", ""),
        "pages": cand.get("pages") or None,
        "pub_year": cand.get("pub_year") or None,
    }
    profile = cand.get("profile")
    if profile:
        payload["book_profile"] = profile
    else:
        raw_ctx = cand.get("raw_context") or {}
        if raw_ctx.get("description"):
            payload["blurb"] = str(raw_ctx["description"])[:400]
        if raw_ctx.get("tags") or raw_ctx.get("subjects"):
            payload["tags"] = (raw_ctx.get("tags") or raw_ctx.get("subjects") or [])[:8]
    return payload


def _build_rerank_system_prompt(feed_type: str = "for_you") -> str:
    mode_hint = (
        "Du rangerer brugerens egen Want-to-Read-liste (TBR), så brugeren kan se hvilken bog der matcher smagen bedst lige nu."
        if feed_type == "tbr"
        else "Du vurderer hver kandidat (#1 til #N) mod brugerens litterære smagsprofil."
    )
    return (
        f"Du er en præcis dansk boganbefalings-reranker. {mode_hint}\n"
        "Returnér KUN et enkelt gyldigt JSON-objekt:\n"
        "{\n"
        '  "results": [\n'
        "    {\n"
        '      "candidate_index": 1,\n'
        '      "reasoning": "1-2 korte sætninger FØR scoren om hvordan bogen matcher/afviger fra smagen",\n'
        '      "rerank_score": 0-100,\n'
        '      "match_reason": "1 skarp sætning på dansk til brugeren (maks 160 tegn)"\n'
        "    }\n"
        "  ]\n"
        "}\n"
        "Vurdér hver kandidat uafhængigt på skalaen 0-100 og giv skarp modvægt ved tydelige dealbreakers."
    )


async def rerank_batches_blind(
    taste_summary: dict[str, Any],
    batches: list[list[dict[str, Any]]],
    cfg: dict[str, Any],
    *,
    feed_type: str = "for_you",
    transport: Optional[httpx.AsyncBaseTransport] = None,
    llm_caller: Optional[LLMCaller] = None,
) -> tuple[list[dict[int, RerankItem]], list[str]]:
    """Blindly rerank batches of up to 10 books with reasoning-before-score and truncation salvage."""
    active_hyps = [
        {"statement": h["statement"], "polarity": h.get("polarity"), "status": h.get("status")}
        for h in (taste_summary.get("hypotheses") or [])
        if h.get("status") != "rejected"
    ]
    rejected_hyps = [
        h["statement"]
        for h in (taste_summary.get("hypotheses") or [])
        if h.get("status") == "rejected"
    ]
    taste_context = {
        "core_summary": taste_summary.get("core_summary") or "",
        "active_hypotheses": active_hyps,
        "avoid_counter_examples": rejected_hyps,
    }

    batch_results: list[dict[int, RerankItem]] = []
    warnings: list[str] = []

    for b_idx, batch in enumerate(batches):
        if not batch:
            batch_results.append({})
            continue
        index_to_cid: dict[int, int] = {}
        blind_cands: list[dict[str, Any]] = []
        for idx, entry in enumerate(batch, start=1):
            index_to_cid[idx] = int(entry["id"])
            blind_cands.append(_build_blind_book_payload(entry, idx))

        user_prompt = json.dumps(
            {"taste_profile": taste_context, "candidates": blind_cands},
            ensure_ascii=False,
        )

        def _parse_valid_items(raw_results: list[Any]) -> dict[int, RerankItem]:
            cleaned: list[dict[str, Any]] = []
            seen: set[int] = set()
            for it in raw_results:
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
                    score_int = max(0, min(100, int(round(float(it.get("rerank_score", 0))))))
                except (TypeError, ValueError):
                    continue
                cleaned.append({
                    "candidate_index": cidx,
                    "reasoning": str(it.get("reasoning") or "").strip()[:240],
                    "rerank_score": score_int,
                    "match_reason": str(it.get("match_reason") or "").strip()[:160],
                })
            if not cleaned:
                return {}
            validated = RerankBatchResponse.model_validate({"results": cleaned})
            out: dict[int, RerankItem] = {}
            for item in validated.results:
                cid = index_to_cid.get(item.candidate_index)
                if cid is not None and cid not in out:
                    out[cid] = item
            return out

        parsed_map: dict[int, RerankItem] = {}
        last_err: Optional[Exception] = None
        last_raw = ""
        for attempt in range(2):
            try:
                raw = await call_json_llm(
                    cfg,
                    system_prompt=_build_rerank_system_prompt(feed_type),
                    user_prompt=user_prompt,
                    temperature=0.1,
                    retries=0,
                    timeout=90.0,
                    max_tokens=6144,
                    transport=transport,
                    llm_caller=llm_caller,
                )
                raw_results = raw.get("results") if isinstance(raw.get("results"), list) else []
                parsed_map = _parse_valid_items(raw_results)
                if not parsed_map:
                    raise ValueError("Reranker returnerede 0 gyldige elementer.")
                last_err = None
                break
            except LLMRateLimitError:
                raise
            except Exception as exc:
                last_err = exc
                if isinstance(exc, JSONParseError) and exc.raw_content:
                    last_raw = exc.raw_content
                logger.warning("Discovery rerank batch %d attempt %d failed: %s", b_idx + 1, attempt + 1, exc)

        if not parsed_map and last_raw:
            salvaged = extract_partial_json_array_objects(last_raw, "results")
            if salvaged:
                parsed_map = _parse_valid_items(salvaged)
                if parsed_map:
                    warnings.append(f"batch:{b_idx + 1}: salvaged {len(parsed_map)}/{len(batch)}")
                    last_err = None

        if last_err is not None and not parsed_map:
            warnings.append(f"batch:{b_idx + 1}: {last_err}")

        batch_results.append(parsed_map)
    return batch_results, warnings


async def generate_llm_seed_candidates(
    taste_summary: dict[str, Any],
    excluded_titles: list[str],
    cfg: dict[str, Any],
    *,
    count: int = 16,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    llm_caller: Optional[LLMCaller] = None,
) -> tuple[list[dict[str, Any]], int]:
    """Propose non-mainstream books via LLM and strictly verify every title externally (100% anti-hallucination)."""
    if llm_caller is None and not str(cfg.get("llm_api_key") or "").strip():
        return [], 0

    system_prompt = (
        f"Foreslå {count} konkrete, virkelige, ikke-mainstream bøger (gerne en blanding af engelsk og dansk), "
        "der kan overraske en kræsen læser positivt ud fra smagsprofilen.\n"
        "Returnér KUN et enkelt gyldigt JSON-objekt:\n"
        '{"proposals": [{"title": "Bogtitel", "author": "Forfatter", "language": "en|da", "rationale": "kort"}]}'
    )
    user_prompt = json.dumps(
        {
            "core_summary": taste_summary.get("core_summary") or "",
            "hypotheses": [
                h["statement"] for h in (taste_summary.get("hypotheses") or []) if h.get("status") != "rejected"
            ],
            "exclude_titles": excluded_titles[:40],
        },
        ensure_ascii=False,
    )

    try:
        raw = await call_json_llm(
            cfg,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=0.6,
            retries=1,
            timeout=60.0,
            max_tokens=4096,
            transport=transport,
            llm_caller=llm_caller,
        )
    except LLMRateLimitError:
        raise
    except Exception as exc:
        logger.warning("LLM seed candidate generation failed: %s", exc)
        return [], 0

    proposals = raw.get("proposals") if isinstance(raw.get("proposals"), list) else []
    verified: list[dict[str, Any]] = []
    rejected_count = 0

    kwargs: dict[str, Any] = {"timeout": httpx.Timeout(8.0, connect=5.0), "follow_redirects": True}
    if transport is not None:
        kwargs["transport"] = transport
    async with httpx.AsyncClient(**kwargs) as client:
        for prop in proposals[:20]:
            if not isinstance(prop, dict):
                continue
            title = str(prop.get("title") or "").strip()
            author = str(prop.get("author") or "").strip()
            if not title or not author:
                continue
            ver = await verify_book_candidate_externally(title, author, cfg, client=client)
            if ver is None:
                rejected_count += 1
                continue
            ver["source"] = "llm_seed"
            if not ver.get("language") and prop.get("language"):
                ver["language"] = str(prop["language"]).strip().lower()
            verified.append(ver)
    return verified, rejected_count


def _metadata_baseline_score(cand: dict[str, Any], preferred_authors: set[str]) -> tuple[float, str]:
    score = 50.0
    reasons: list[str] = []
    author_low = (cand.get("author") or "").strip().lower()
    if author_low and any(pa in author_low for pa in preferred_authors):
        score += 20.0
        reasons.append("forfatter du allerede kan lide")
    if cand.get("pages") and 150 <= int(cand["pages"]) <= 650:
        score += 5.0
    if cand.get("language") in ("da", "en"):
        score += 5.0
    if cand.get("cover_url"):
        score += 3.0
    if cand.get("source") == "tbr":
        reasons.append("fra din Want-to-Read-liste")
    elif cand.get("source") == "cf":
        reasons.append("beslægtet med dine højt ratede bøger")
    reason_txt = (
        f"Metadata-forslag ({', '.join(reasons)}) — tilføj LLM-API-nøgle for AI-reranking."
        if reasons
        else "Metadata-forslag — tilføj LLM-API-nøgle for AI-reranking."
    )
    return min(95.0, score), reason_txt[:160]


async def gather_for_you_candidates(
    db: Database,
    cfg: dict[str, Any],
    taste_summary: Optional[dict[str, Any]],
    *,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    llm_caller: Optional[LLMCaller] = None,
    progress_cb: Optional[Callable[[int, str], None]] = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Gather safe CF/local candidates (up to 21) and verified LLM wildcards (up to 9)."""
    excl_gr, excl_norm = get_excluded_book_keys(db)
    blocked_authors = {a.lower() for a in cfg.get("blocked_authors") or []}
    blocked_genres = {g.lower() for g in cfg.get("blocked_genres") or []}

    def _eligible(cand: dict[str, Any]) -> bool:
        gid = cand.get("goodreads_id") or ""
        nk = cand.get("normalized_key") or ""
        if (gid and gid in excl_gr) or (nk and nk in excl_norm):
            return False
        if _is_candidate_blocked(cand, blocked_authors, blocked_genres):
            return False
        return True

    # Pull similar books from user's top 4-5 star Goodreads books (best effort)
    signals = list_signals(db, signal_types=["favorite", "like"], limit=10)
    kwargs: dict[str, Any] = {"timeout": httpx.Timeout(8.0, connect=5.0), "follow_redirects": True}
    if transport is not None:
        kwargs["transport"] = transport
    async with httpx.AsyncClient(**kwargs) as client:
        for sig in signals[:4]:
            gid = sig.get("goodreads_id") or ""
            if gid and gid.isdigit():
                gr_ctx = await fetch_goodreads_book_context(client, gid)
                for sim in gr_ctx.get("similar_books") or []:
                    upsert_book_candidate(
                        db,
                        {
                            "goodreads_id": sim.get("goodreads_id", ""),
                            "title": sim.get("title", ""),
                            "author": sim.get("author", ""),
                            "source": "cf",
                        },
                    )
            elif sig.get("author"):
                ol_hits = await fetch_openlibrary_search(client, sig["author"], limit=4)
                for hit in ol_hits:
                    upsert_book_candidate(db, hit)

    # Verified LLM wildcards (cadence-gated: skip seeding when enough fresh wildcards already exist)
    existing_seeds = [c for c in list_book_candidates(db, source="llm_seed", limit=40) if _eligible(c)]
    rejected_hallucinations = 0
    if (
        taste_summary
        and len(existing_seeds) < WILDCARD_TARGET
        and (llm_caller is not None or str(cfg.get("llm_api_key") or "").strip())
    ):
        if progress_cb:
            progress_cb(25, "Genererer & verificerer wildcard-kandidater...")
        excl_titles = [s["title"] for s in list_signals(db, limit=60) if s.get("title")]
        verified_seeds, rejected_hallucinations = await generate_llm_seed_candidates(
            taste_summary, excl_titles, cfg, transport=transport, llm_caller=llm_caller
        )
        for ver in verified_seeds:
            upsert_book_candidate(db, ver)

    all_cf = [c for c in list_book_candidates(db, source="cf", limit=80) if _eligible(c)]
    all_seeds = [c for c in list_book_candidates(db, source="llm_seed", limit=40) if _eligible(c)]

    # Trin 0: AuthorProfile filtering/priority ONLY when candidates exceed SAFE_TARGET (cap new LLM calls to 6)
    if (llm_caller is not None or str(cfg.get("llm_api_key") or "").strip()) and len(all_cf) > SAFE_TARGET:
        if progress_cb:
            progress_cb(40, "Filtrerer forfatterprofiler (Trin 0)...")
        author_scores: dict[str, float] = {}
        seen_authors: set[str] = set()
        new_author_calls = 0
        from ordpresse.services.discovery.store import get_author_profile

        async with httpx.AsyncClient(**kwargs) as client:
            for c in all_cf[:40]:
                author = c.get("author") or ""
                if author and author.lower() not in seen_authors:
                    seen_authors.add(author.lower())
                    is_cached = get_author_profile(db, author) is not None
                    if not is_cached and new_author_calls >= 6:
                        author_scores[author.lower()] = 0.0
                        continue
                    try:
                        ap = await ensure_author_profile(
                            db, author, cfg, client=client, transport=transport, llm_caller=llm_caller
                        )
                        if not is_cached:
                            new_author_calls += 1
                        author_scores[author.lower()] = score_author_fit(ap, taste_summary)
                    except LLMRateLimitError:
                        logger.warning("Trin-0 AuthorProfile afbrudt pga. HTTP 429; fortsætter med cached profiler.")
                        break
        filtered_cf = [c for c in all_cf if author_scores.get((c.get("author") or "").lower(), 0.0) >= 0.0]
        if len(filtered_cf) >= SAFE_TARGET:
            all_cf = filtered_cf
        all_cf.sort(key=lambda c: author_scores.get((c.get("author") or "").lower(), 0.0), reverse=True)

    safe_pool = all_cf[:SAFE_TARGET]
    safe_ids = {c["id"] for c in safe_pool}
    wildcard_pool = [c for c in all_seeds if c["id"] not in safe_ids][:WILDCARD_TARGET]

    return safe_pool, wildcard_pool, rejected_hallucinations


async def run_discovery_pipeline(
    db: Database,
    *,
    feed_type: str = "for_you",
    cfg: Optional[dict[str, Any]] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    llm_caller: Optional[LLMCaller] = None,
    seed: Optional[int] = None,
    progress_cb: Optional[Callable[[int, str], None]] = None,
) -> dict[str, Any]:
    """Run candidate funnel + Lag B profiling + blind 3x10 reranker (with graceful non-LLM fallback)."""
    cfg = cfg or get_discovery_config(db, include_secrets=True)
    llm_ready = llm_caller is not None or bool(str(cfg.get("llm_api_key") or "").strip())

    excl_gr, excl_norm = get_excluded_book_keys(db)
    blocked_authors = {a.lower() for a in cfg.get("blocked_authors") or []}
    blocked_genres = {g.lower() for g in cfg.get("blocked_genres") or []}

    def _eligible(cand: dict[str, Any]) -> bool:
        gid = cand.get("goodreads_id") or ""
        nk = cand.get("normalized_key") or ""
        if (gid and gid in excl_gr) or (nk and nk in excl_norm):
            return False
        if _is_candidate_blocked(cand, blocked_authors, blocked_genres):
            return False
        return True

    all_eligible_tbr_ids: set[int] = set()
    if feed_type == "tbr":
        all_tbr = [c for c in list_book_candidates(db, source="tbr", limit=150) if _eligible(c)]
        all_eligible_tbr_ids = {int(c["id"]) for c in all_tbr}
        if llm_ready:
            ranked_tbr_ids = {
                int(r[0])
                for r in db.cache_conn.execute(
                    "SELECT candidate_id FROM book_recommendations WHERE feed_type = 'tbr' AND match_reason NOT LIKE 'Metadata-forslag%'"
                ).fetchall()
            }
        else:
            ranked_tbr_ids = {
                int(r[0])
                for r in db.cache_conn.execute(
                    "SELECT candidate_id FROM book_recommendations WHERE feed_type = 'tbr'"
                ).fetchall()
            }
        unranked_tbr = [c for c in all_tbr if int(c["id"]) not in ranked_tbr_ids]
        already_ranked_tbr = [c for c in all_tbr if int(c["id"]) in ranked_tbr_ids]
        # Prioritize unranked TBR books so >30 TBR lists progress cleanly over runs without wiping older ones
        safe_pool = (unranked_tbr + already_ranked_tbr)[:30]
        wildcard_pool: list[dict[str, Any]] = []
        rejected_hallucinations = 0
        delete_stale_tbr_recommendations(db, all_eligible_tbr_ids)
    else:
        taste_summary = get_taste_summary(db)
        if llm_ready and is_taste_summary_stale(db):
            if progress_cb:
                progress_cb(15, "Opdaterer komprimeret smagsprofil...")
            try:
                if not taste_recompute_lock.locked():
                    async with taste_recompute_lock:
                        await synthesize_taste_summary(
                            db, cfg, pre_profile=False, transport=transport, llm_caller=llm_caller
                        )
                taste_summary = get_taste_summary(db)
            except LLMRateLimitError as exc:
                logger.warning("Taste synthesis during discovery run rate-limited: %s", exc)
                return {
                    "status": "rate_limited",
                    "feed_type": feed_type,
                    "mode": "llm",
                    "error": str(exc),
                    "batches": 0,
                    "ranked": 0,
                    "wildcards_selected": 0,
                    "wildcards_rescued": 0,
                    "rejected_hallucinations": 0,
                    "warnings": [str(exc)],
                }
            except Exception as exc:
                logger.warning("Taste synthesis during discovery run failed: %s", exc)
        try:
            safe_pool, wildcard_pool, rejected_hallucinations = await gather_for_you_candidates(
                db, cfg, taste_summary, transport=transport, llm_caller=llm_caller, progress_cb=progress_cb
            )
        except LLMRateLimitError as exc:
            logger.warning("Candidate generation stopped on HTTP 429: %s", exc)
            return {
                "status": "rate_limited",
                "feed_type": feed_type,
                "mode": "llm",
                "error": str(exc),
                "batches": 0,
                "ranked": 0,
                "wildcards_selected": 0,
                "wildcards_rescued": 0,
                "rejected_hallucinations": 0,
                "warnings": [str(exc)],
            }

    if not safe_pool and not wildcard_pool:
        return {
            "status": "no_candidates",
            "feed_type": feed_type,
            "mode": "llm" if llm_ready else "metadata_only",
            "ranked": 0,
            "wildcards_rescued": 0,
            "rejected_hallucinations": rejected_hallucinations,
        }

    # Graceful degradation without LLM API key
    if not llm_ready:
        pref_authors = {
            (s.get("author") or "").strip().lower()
            for s in list_signals(db, signal_types=["favorite", "like"], limit=30)
            if s.get("author")
        }
        rows = []
        for cand in safe_pool + wildcard_pool:
            score, reason = _metadata_baseline_score(cand, pref_authors)
            rows.append({
                "candidate_id": cand["id"],
                "rerank_score": score,
                "reasoning": "",
                "match_reason": reason,
                "is_wildcard_rescue": False,
            })
        replace_or_upsert_recommendations(db, feed_type, rows, replace=(feed_type != "tbr"))
        return {
            "status": "completed",
            "feed_type": feed_type,
            "mode": "metadata_only",
            "ranked": len(rows),
            "wildcards_rescued": 0,
            "rejected_hallucinations": 0,
        }

    taste_summary = get_taste_summary(db)
    if taste_summary is None:
        # Attempt single-call synthesis if signals exist (no 30-book pre-profiling!), else fast-fail on 429
        try:
            if not taste_recompute_lock.locked():
                async with taste_recompute_lock:
                    await synthesize_taste_summary(
                        db, cfg, force_full=True, pre_profile=False, transport=transport, llm_caller=llm_caller
                    )
            taste_summary = get_taste_summary(db)
        except LLMRateLimitError as exc:
            logger.warning("Initial taste synthesis stopped on HTTP 429: %s", exc)
            return {
                "status": "rate_limited",
                "feed_type": feed_type,
                "mode": "llm",
                "error": str(exc),
                "batches": 0,
                "ranked": 0,
                "wildcards_selected": len(wildcard_pool),
                "wildcards_rescued": 0,
                "rejected_hallucinations": rejected_hallucinations,
                "warnings": [str(exc)],
            }
        except Exception:
            taste_summary = None
    if taste_summary is None:
        taste_summary = {
            "core_summary": "Endnu ingen fuld smagsprofil — brug generelle litterære kvalitetsvurderinger.",
            "hypotheses": [],
        }

    # Lag B: ensure BookProfile in batches (up to 10 books per LLM call) with 429 fast-fail
    if progress_cb:
        progress_cb(55, f"Profilerer {len(safe_pool) + len(wildcard_pool)} bogkandidater...")
    try:
        profiled_safe = await profile_candidates_concurrently(
            db, safe_pool, cfg, concurrency=4, transport=transport, llm_caller=llm_caller
        )
        profiled_wild = await profile_candidates_concurrently(
            db, wildcard_pool, cfg, concurrency=4, transport=transport, llm_caller=llm_caller
        )
    except LLMRateLimitError as exc:
        logger.warning("Discovery profiling stopped on HTTP 429: %s", exc)
        return {
            "status": "rate_limited",
            "feed_type": feed_type,
            "mode": "llm",
            "error": str(exc),
            "batches": 0,
            "ranked": 0,
            "wildcards_selected": len(wildcard_pool),
            "wildcards_rescued": 0,
            "rejected_hallucinations": rejected_hallucinations,
            "warnings": [str(exc)],
        }
    wildcard_ids = {c["id"] for c in profiled_wild}

    # Blind 3x10 reranking
    if progress_cb:
        progress_cb(75, "Kører blind 3×10 præcisions-reranker...")
    rng = random.Random(seed)
    batches = _distribute_batches(profiled_safe, profiled_wild, rng=rng)
    try:
        batch_outputs, warnings = await rerank_batches_blind(
            taste_summary,
            batches,
            cfg,
            feed_type=feed_type,
            transport=transport,
            llm_caller=llm_caller,
        )
    except LLMRateLimitError as exc:
        logger.warning("Discovery rerank stopped on HTTP 429: %s", exc)
        return {
            "status": "rate_limited",
            "feed_type": feed_type,
            "mode": "llm",
            "error": str(exc),
            "batches": len(batches),
            "ranked": 0,
            "wildcards_selected": len(profiled_wild),
            "wildcards_rescued": 0,
            "rejected_hallucinations": rejected_hallucinations,
            "warnings": [str(exc)],
        }

    rec_rows: list[dict[str, Any]] = []
    wildcards_rescued = 0
    for batch, out_map in zip(batches, batch_outputs):
        safe_scores = [
            out_map[c["id"]].rerank_score
            for c in batch
            if c["id"] not in wildcard_ids and c["id"] in out_map
        ]
        safe_median = float(statistics.median(safe_scores)) if safe_scores else float(WILDCARD_MIN_SCORE)

        for c in batch:
            cid = int(c["id"])
            item = out_map.get(cid)
            if item is None:
                continue
            is_wild = cid in wildcard_ids
            if is_wild:
                rescued = (item.rerank_score >= safe_median) and (item.rerank_score >= WILDCARD_MIN_SCORE)
                if not rescued:
                    continue
                wildcards_rescued += 1
                rec_rows.append({
                    "candidate_id": cid,
                    "rerank_score": float(item.rerank_score),
                    "reasoning": item.reasoning,
                    "match_reason": item.match_reason,
                    "is_wildcard_rescue": True,
                })
            else:
                rec_rows.append({
                    "candidate_id": cid,
                    "rerank_score": float(item.rerank_score),
                    "reasoning": item.reasoning,
                    "match_reason": item.match_reason,
                    "is_wildcard_rescue": False,
                })

    # Prevent transient LLM failures from wiping existing recommendations
    if not rec_rows and warnings:
        logger.warning("Discovery rerank returned 0 rows with warnings; preserving existing '%s' feed.", feed_type)
        return {
            "status": "partial_error",
            "feed_type": feed_type,
            "mode": "llm",
            "batches": len(batches),
            "ranked": 0,
            "wildcards_selected": len(profiled_wild),
            "wildcards_rescued": 0,
            "rejected_hallucinations": rejected_hallucinations,
            "warnings": warnings[:10],
        }

    replace_or_upsert_recommendations(db, feed_type, rec_rows, replace=(feed_type != "tbr"))
    if progress_cb:
        progress_cb(100, f"Færdig — {len(rec_rows)} anbefalinger rangeret!")
    return {
        "status": "completed",
        "feed_type": feed_type,
        "mode": "llm",
        "batches": len(batches),
        "ranked": len(rec_rows),
        "wildcards_selected": len(profiled_wild),
        "wildcards_rescued": wildcards_rescued,
        "rejected_hallucinations": rejected_hallucinations,
        "warnings": warnings[:10],
    }
