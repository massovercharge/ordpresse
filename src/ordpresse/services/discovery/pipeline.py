"""Candidate funnel, hallucination-verified LLM seeding, and blind 3x10 precision reranker."""

from __future__ import annotations

import asyncio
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
    fetch_hardcover_search,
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
    LANGUAGE_LABELS_DA,
    _is_candidate_blocked,
    canonical_author_lastname,
    canonical_work_keys,
    delete_recommendation_for_candidate,
    delete_stale_tbr_recommendations,
    get_discovery_config,
    get_exclusion_index,
    get_ranked_candidate_ids,
    get_ranked_candidate_titles,
    get_taste_summary,
    is_candidate_excluded,
    is_candidate_language_allowed,
    list_book_candidates,
    list_signals,
    normalize_author_key,
    normalize_preferred_languages,
    purge_low_score_recommendations,
    replace_or_upsert_recommendations,
    update_candidate_context_and_profile,
    upsert_book_candidate,
    utc_now_iso,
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
FOR_YOU_MIN_SCORE = 55
MAX_PER_AUTHOR_PER_RUN = 2
LLM_SEED_COUNT = 22


def _dedupe_candidates(
    candidates: list[dict[str, Any]],
    *,
    seen_hc: Optional[set[str]] = None,
    seen_ol: Optional[set[str]] = None,
    seen_gr: Optional[set[str]] = None,
    seen_canon: Optional[set[str]] = None,
    preferred_languages: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    """Deduplicate editions/translations preferring configured preferred_languages in priority order."""
    hc_set = seen_hc if seen_hc is not None else set()
    ol_set = seen_ol if seen_ol is not None else set()
    gr_set = seen_gr if seen_gr is not None else set()
    ck_set = seen_canon if seen_canon is not None else set()
    pref_order = normalize_preferred_languages(preferred_languages)
    pref_rank = {code: idx for idx, code in enumerate(pref_order)}
    ordered = sorted(
        candidates,
        key=lambda c: pref_rank.get(str(c.get("language") or "").lower(), len(pref_rank)),
    )
    out: list[dict[str, Any]] = []
    for c in ordered:
        hc_id = str(c.get("hardcover_id") or "").strip()
        ol_key = str(c.get("openlibrary_key") or "").strip()
        gr_id = str(c.get("goodreads_id") or "").strip()
        c_keys = canonical_work_keys(str(c.get("title") or ""), str(c.get("author") or ""))
        if (
            (hc_id and hc_id in hc_set)
            or (ol_key and ol_key in ol_set)
            or (gr_id and gr_id in gr_set)
            or (c_keys and (c_keys & ck_set))
        ):
            continue
        if hc_id:
            hc_set.add(hc_id)
        if ol_key:
            ol_set.add(ol_key)
        if gr_id:
            gr_set.add(gr_id)
        if c_keys:
            ck_set.update(c_keys)
        out.append(c)
    return out


def _select_diverse_pool(
    candidates: list[dict[str, Any]],
    target: int,
    *,
    max_per_author: int = MAX_PER_AUTHOR_PER_RUN,
    allow_overflow: bool = True,
) -> list[dict[str, Any]]:
    """Prefer at most max_per_author books per author, optionally filling any shortfall from overflow."""
    if target <= 0 or not candidates:
        return []
    selected: list[dict[str, Any]] = []
    overflow: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for cand in candidates:
        akey = normalize_author_key(cand.get("author") or "")
        if not akey or counts.get(akey, 0) < max_per_author:
            selected.append(cand)
            if akey:
                counts[akey] = counts.get(akey, 0) + 1
            if len(selected) >= target:
                break
        else:
            overflow.append(cand)
    if allow_overflow and len(selected) < target and overflow:
        selected.extend(overflow[: target - len(selected)])
    return selected[:target]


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


def _format_lang_list_da(langs: list[str]) -> str:
    labels = [LANGUAGE_LABELS_DA.get(code, code) for code in normalize_preferred_languages(langs)]
    if len(labels) == 1:
        return labels[0]
    return f"{', '.join(labels[:-1])} eller {labels[-1]}"


def _build_rerank_system_prompt(
    feed_type: str = "for_you",
    preferred_languages: Optional[list[str]] = None,
) -> str:
    if feed_type == "tbr":
        mode_hint = (
            "Du rangerer brugerens egen Want-to-Read-liste (TBR), så brugeren kan se hvilken bog der matcher smagen bedst lige nu."
        )
        extra_rules = ""
    else:
        pref_label = _format_lang_list_da(preferred_languages or ["da", "en"])
        mode_hint = "Du vurderer hver kandidat (#1 til #N) mod brugerens litterære smagsprofil."
        extra_rules = (
            "\nVIGTIGE REGLER FOR DUPLIKATER & LÆSTE BØGER:\n"
            '- Sæt "already_read_or_duplicate": true hvis bogen er SAMME VÆRK (uanset sprog, oversættelse, udgave eller samlebind) som en titel i "already_read_books", '
            f"ELLER hvis den er en duplikat/oversættelse af en anden kandidat i samme batch (behold kun en udgave på {pref_label}).\n"
            f"- Giv lav score (<40) til udgaver på andre sprog end {pref_label}, samt til børne-/billedbøger eller uvedkommende samlinger."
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
        '      "match_reason": "1 skarp sætning på dansk til brugeren (maks 160 tegn)",\n'
        '      "already_read_or_duplicate": false\n'
        "    }\n"
        "  ]\n"
        "}\n"
        "Vurdér hver kandidat uafhængigt på skalaen 0-100 og giv skarp modvægt ved tydelige dealbreakers."
        f"{extra_rules}"
    )


async def rerank_batches_blind(
    taste_summary: dict[str, Any],
    batches: list[list[dict[str, Any]]],
    cfg: dict[str, Any],
    *,
    feed_type: str = "for_you",
    already_read_books: Optional[list[dict[str, str]]] = None,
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

        user_payload: dict[str, Any] = {"taste_profile": taste_context, "candidates": blind_cands}
        if feed_type == "for_you" and already_read_books:
            batch_lastnames = {
                ln
                for ln in (canonical_author_lastname(str(e.get("author") or "")) for e in batch)
                if ln
            }
            same_author_read: list[dict[str, str]] = []
            other_read: list[dict[str, str]] = []
            for b in already_read_books:
                if not b.get("title"):
                    continue
                b_ln = canonical_author_lastname(str(b.get("author") or ""))
                if b_ln and b_ln in batch_lastnames:
                    same_author_read.append(b)
                else:
                    other_read.append(b)
            prioritized = (same_author_read + other_read)[:100]
            user_payload["already_read_books"] = [
                f"{b['title']} — {b['author']}" if b.get("author") else b["title"]
                for b in prioritized
            ]
        user_prompt = json.dumps(user_payload, ensure_ascii=False)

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
                    "already_read_or_duplicate": bool(it.get("already_read_or_duplicate", False)),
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
                    system_prompt=_build_rerank_system_prompt(
                        feed_type,
                        preferred_languages=cfg.get("preferred_languages"),
                    ),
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
    count: int = LLM_SEED_COUNT,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    llm_caller: Optional[LLMCaller] = None,
) -> tuple[list[dict[str, Any]], int]:
    """Propose non-mainstream books via LLM and strictly verify every title externally (100% anti-hallucination)."""
    if llm_caller is None and not str(cfg.get("llm_api_key") or "").strip():
        return [], 0

    dedup_excl: list[str] = []
    seen_excl: set[str] = set()
    for t in excluded_titles or []:
        clean_t = str(t or "").strip()
        if not clean_t:
            continue
        low_t = clean_t.lower()
        if low_t not in seen_excl:
            seen_excl.add(low_t)
            dedup_excl.append(clean_t)

    pref_langs = normalize_preferred_languages(cfg.get("preferred_languages"))
    pref_langs_set = set(pref_langs)
    pref_label = _format_lang_list_da(pref_langs)
    pref_pipe = "|".join(pref_langs)
    system_prompt = (
        f"Foreslå {count} konkrete, virkelige, ikke-mainstream bøger KUN på {pref_label}, "
        "der kan overraske en kræsen læser positivt ud fra smagsprofilen.\n"
        "Foreslå ALDRIG oversættelser eller alternative udgaver af bøger i exclude_titles.\n"
        "Returnér KUN et enkelt gyldigt JSON-objekt:\n"
        f'{{"proposals": [{{"title": "Bogtitel", "author": "Forfatter", "language": "{pref_pipe}", "rationale": "kort"}}]}}'
    )
    user_prompt = json.dumps(
        {
            "core_summary": taste_summary.get("core_summary") or "",
            "hypotheses": [
                h["statement"] for h in (taste_summary.get("hypotheses") or []) if h.get("status") != "rejected"
            ],
            "exclude_titles": dedup_excl[:120],
        },
        ensure_ascii=False,
    )

    proposals: list[Any] = []
    try:
        raw = await call_json_llm(
            cfg,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=0.6,
            retries=1,
            timeout=90.0,
            max_tokens=6144,
            transport=transport,
            llm_caller=llm_caller,
        )
        proposals = raw.get("proposals") if isinstance(raw.get("proposals"), list) else []
    except LLMRateLimitError:
        raise
    except JSONParseError as exc:
        if exc.raw_content:
            salvaged = extract_partial_json_array_objects(exc.raw_content, "proposals")
            if salvaged:
                logger.info("Salvaged %d LLM seed proposals from truncated JSON.", len(salvaged))
                proposals = salvaged
        if not proposals:
            logger.warning("LLM seed candidate generation failed: %s", exc)
            return [], 0
    except Exception as exc:
        logger.warning("LLM seed candidate generation failed: %s", exc)
        return [], 0

    candidates_to_verify: list[dict[str, Any]] = []
    for prop in proposals[:28]:
        if not isinstance(prop, dict):
            continue
        title = str(prop.get("title") or "").strip()
        author = str(prop.get("author") or "").strip()
        if not title or not author:
            continue
        candidates_to_verify.append({
            "title": title,
            "author": author,
            "language": str(prop.get("language") or "").strip().lower(),
        })

    if not candidates_to_verify:
        return [], 0

    verified: list[dict[str, Any]] = []
    rejected_count = 0
    sem = asyncio.Semaphore(5)

    kwargs: dict[str, Any] = {"timeout": httpx.Timeout(8.0, connect=5.0), "follow_redirects": True}
    if transport is not None:
        kwargs["transport"] = transport
    async with httpx.AsyncClient(**kwargs) as client:
        async def _verify_one(prop: dict[str, Any]) -> Optional[dict[str, Any]]:
            async with sem:
                ver = await verify_book_candidate_externally(
                    prop["title"], prop["author"], cfg, client=client
                )
                if ver is None:
                    return None
                ver["source"] = "llm_seed"
                if not ver.get("language") and prop["language"]:
                    ver["language"] = prop["language"]
                return ver

        results = await asyncio.gather(*(_verify_one(p) for p in candidates_to_verify))

    seen_verified: set[tuple[str, str]] = set()
    for ver in results:
        if ver is None:
            rejected_count += 1
            continue
        dedup_key = (
            str(ver.get("title") or "").strip().lower(),
            str(ver.get("author") or "").strip().lower(),
        )
        if dedup_key in seen_verified:
            continue
        seen_verified.add(dedup_key)
        if not is_candidate_language_allowed(ver, pref_langs_set):
            rejected_count += 1
            continue
        verified.append(ver)
    return verified, rejected_count


def _metadata_baseline_score(
    cand: dict[str, Any],
    preferred_authors: set[str],
    preferred_languages: Optional[list[str]] = None,
) -> tuple[float, str]:
    score = 50.0
    reasons: list[str] = []
    author_low = (cand.get("author") or "").strip().lower()
    if author_low and any(pa in author_low for pa in preferred_authors):
        score += 20.0
        reasons.append("forfatter du allerede kan lide")
    if cand.get("pages") and 150 <= int(cand["pages"]) <= 650:
        score += 5.0
    pref_set = set(normalize_preferred_languages(preferred_languages))
    if cand.get("language") in pref_set:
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
    ranked_ids: Optional[set[int]] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    llm_caller: Optional[LLMCaller] = None,
    progress_cb: Optional[Callable[[int, str], None]] = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Gather diverse safe CF/local candidates (up to 21) and verified LLM wildcards (up to 9)."""
    eff_ranked_ids = set(ranked_ids or ())
    excl_index = get_exclusion_index(db)
    blocked_authors = {a.lower() for a in cfg.get("blocked_authors") or []}
    blocked_genres = {g.lower() for g in cfg.get("blocked_genres") or []}
    pref_langs_set = set(normalize_preferred_languages(cfg.get("preferred_languages")))
    hc_token = str(cfg.get("hardcover_api_token") or "").strip()

    def _is_soft_excluded(cand: dict[str, Any]) -> bool:
        raw_ctx = cand.get("raw_context") or {}
        return bool(raw_ctx.get("already_read_excluded_at") or raw_ctx.get("low_score_excluded_at"))

    def _eligible(cand: dict[str, Any]) -> bool:
        if is_candidate_excluded(cand, excl_index):
            return False
        if _is_soft_excluded(cand):
            return False
        if _is_candidate_blocked(cand, blocked_authors, blocked_genres):
            return False
        if not is_candidate_language_allowed(cand, pref_langs_set):
            return False
        return True

    # Count existing CF candidates per author so underrepresented authors are fetched first
    existing_cf_author_counts: dict[str, int] = {}
    for c in list_book_candidates(db, source="cf", limit=150):
        if _eligible(c):
            ak = normalize_author_key(c.get("author") or "")
            if ak:
                existing_cf_author_counts[ak] = existing_cf_author_counts.get(ak, 0) + 1

    # Pull similar books across up to 8 UNIQUE favorite/like authors (prefer numeric goodreads_id per author)
    signals = list_signals(db, signal_types=["favorite", "like"], limit=30)
    by_author: dict[str, dict[str, Any]] = {}
    for sig in signals:
        raw_author = str(sig.get("author") or "").strip()
        if raw_author.lower() in ("unknown", "unknown author"):
            raw_author = ""
        ak = normalize_author_key(raw_author)
        key = ak or f"gid:{sig.get('goodreads_id') or sig.get('title') or id(sig)}"
        cur = by_author.get(key)
        gid = str(sig.get("goodreads_id") or "")
        if cur is None:
            by_author[key] = sig
        elif not str(cur.get("goodreads_id") or "").isdigit() and gid.isdigit():
            by_author[key] = sig

    selected_signals = sorted(
        by_author.values(),
        key=lambda s: existing_cf_author_counts.get(normalize_author_key(s.get("author") or ""), 0),
    )[:8]

    kwargs: dict[str, Any] = {"timeout": httpx.Timeout(8.0, connect=5.0), "follow_redirects": True}
    if transport is not None:
        kwargs["transport"] = transport
    sem_cf = asyncio.Semaphore(4)
    collected_cf: list[dict[str, Any]] = []
    async with httpx.AsyncClient(**kwargs) as client:
        async def _gather_one(sig: dict[str, Any]) -> list[dict[str, Any]]:
            found: list[dict[str, Any]] = []
            async with sem_cf:
                gid = str(sig.get("goodreads_id") or "")
                gr_added = 0
                if gid and gid.isdigit():
                    gr_ctx = await fetch_goodreads_book_context(client, gid)
                    for sim in gr_ctx.get("similar_books") or []:
                        found.append({
                            "goodreads_id": sim.get("goodreads_id", ""),
                            "title": sim.get("title", ""),
                            "author": sim.get("author", ""),
                            "source": "cf",
                        })
                        gr_added += 1
                author_name = str(sig.get("author") or "").strip()
                if gr_added < 3 and author_name and author_name.lower() not in ("unknown", "unknown author"):
                    if hc_token:
                        hc_hits = await fetch_hardcover_search(
                            client, hc_token, author_name, author=author_name, limit=6
                        )
                        found.extend(hc_hits)
                    ol_hits = await fetch_openlibrary_search(
                        client,
                        author_name,
                        author=author_name,
                        limit=10,
                        preferred_languages=cfg.get("preferred_languages"),
                    )
                    found.extend(ol_hits)
            return found

        if selected_signals:
            batches_cf = await asyncio.gather(*(_gather_one(s) for s in selected_signals))
            for b in batches_cf:
                collected_cf.extend(b)

    for hit in collected_cf:
        if hit.get("title") and is_candidate_language_allowed(hit, pref_langs_set):
            upsert_book_candidate(db, hit)

    pref_langs_list = normalize_preferred_languages(cfg.get("preferred_languages"))
    all_cf_raw = list_book_candidates(db, source="cf", limit=150)
    all_cf = [c for c in all_cf_raw if _eligible(c)]
    unranked_cf = _dedupe_candidates(
        [c for c in all_cf if int(c["id"]) not in eff_ranked_ids],
        preferred_languages=pref_langs_list,
    )
    already_ranked_cf = _dedupe_candidates(
        [c for c in all_cf if int(c["id"]) in eff_ranked_ids],
        preferred_languages=pref_langs_list,
    )

    def _seed_is_evaluated(cand: dict[str, Any]) -> bool:
        if int(cand["id"]) in eff_ranked_ids:
            return True
        raw_ctx = cand.get("raw_context") or {}
        return bool(raw_ctx.get("wildcard_rejected_at"))

    all_seeds_raw = list_book_candidates(db, source="llm_seed", limit=120)
    all_seeds = [c for c in all_seeds_raw if _eligible(c)]
    unranked_seeds = _dedupe_candidates(
        [c for c in all_seeds if not _seed_is_evaluated(c)],
        preferred_languages=pref_langs_list,
    )
    already_ranked_seeds = _dedupe_candidates(
        [c for c in all_seeds if _seed_is_evaluated(c)],
        preferred_languages=pref_langs_list,
    )

    # Verified LLM wildcards: generate whenever unranked seeds are low OR total unranked pool cannot fill 3x10
    rejected_hallucinations = 0
    if (
        taste_summary
        and (len(unranked_seeds) < WILDCARD_TARGET or (len(unranked_cf) + len(unranked_seeds) < SAFE_TARGET + WILDCARD_TARGET))
        and (llm_caller is not None or str(cfg.get("llm_api_key") or "").strip())
    ):
        if progress_cb:
            progress_cb(25, "Genererer & verificerer wildcard-kandidater...")
        soft_excl_titles = [
            c["title"]
            for c in (all_seeds_raw + all_cf_raw)
            if c.get("title") and _is_soft_excluded(c)
        ][:40]
        excl_titles = (
            [b["title"] for b in excl_index["read_books"][:100] if b.get("title")]
            + get_ranked_candidate_titles(db, "for_you", limit=80)
            + [c["title"] for c in already_ranked_seeds if c.get("title")]
            + [c["title"] for c in unranked_seeds if c.get("title")]
            + soft_excl_titles
        )
        verified_seeds, rejected_hallucinations = await generate_llm_seed_candidates(
            taste_summary, excl_titles, cfg, transport=transport, llm_caller=llm_caller
        )
        for ver in verified_seeds:
            upsert_book_candidate(db, ver)
        if verified_seeds:
            all_seeds = [c for c in list_book_candidates(db, source="llm_seed", limit=120) if _eligible(c)]
            unranked_seeds = _dedupe_candidates(
                [c for c in all_seeds if not _seed_is_evaluated(c)],
                preferred_languages=pref_langs_list,
            )
            already_ranked_seeds = _dedupe_candidates(
                [c for c in all_seeds if _seed_is_evaluated(c)],
                preferred_languages=pref_langs_list,
            )

    # Trin 0: AuthorProfile filtering/priority ONLY when CF candidates exceed SAFE_TARGET (cap new LLM calls to 6)
    cf_work_pool = unranked_cf if unranked_cf else already_ranked_cf
    if (llm_caller is not None or str(cfg.get("llm_api_key") or "").strip()) and len(cf_work_pool) > SAFE_TARGET:
        if progress_cb:
            progress_cb(40, "Filtrerer forfatterprofiler (Trin 0)...")
        author_scores: dict[str, float] = {}
        seen_authors: set[str] = set()
        new_author_calls = 0
        from ordpresse.services.discovery.store import get_author_profile

        async with httpx.AsyncClient(**kwargs) as client:
            for c in cf_work_pool[:40]:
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
        filtered_cf = [c for c in cf_work_pool if author_scores.get((c.get("author") or "").lower(), 0.0) >= 0.0]
        if len(filtered_cf) >= SAFE_TARGET:
            cf_work_pool = filtered_cf
        cf_work_pool.sort(key=lambda c: author_scores.get((c.get("author") or "").lower(), 0.0), reverse=True)
        if unranked_cf:
            unranked_cf = cf_work_pool
        else:
            already_ranked_cf = cf_work_pool

    safe_pool = _select_diverse_pool(
        unranked_cf, SAFE_TARGET, max_per_author=MAX_PER_AUTHOR_PER_RUN, allow_overflow=False
    )
    safe_ids = {int(c["id"]) for c in safe_pool}
    seen_hc = {str(c.get("hardcover_id") or "").strip() for c in safe_pool if c.get("hardcover_id")}
    seen_ol = {str(c.get("openlibrary_key") or "").strip() for c in safe_pool if c.get("openlibrary_key")}
    seen_gr = {str(c.get("goodreads_id") or "").strip() for c in safe_pool if c.get("goodreads_id")}
    seen_canon: set[str] = set()
    for c in safe_pool:
        seen_canon.update(canonical_work_keys(str(c.get("title") or ""), str(c.get("author") or "")))

    avail_unranked_seeds = _dedupe_candidates(
        [c for c in unranked_seeds if int(c["id"]) not in safe_ids],
        seen_hc=seen_hc,
        seen_ol=seen_ol,
        seen_gr=seen_gr,
        seen_canon=seen_canon,
        preferred_languages=pref_langs_list,
    )
    wildcard_pool = _select_diverse_pool(avail_unranked_seeds, WILDCARD_TARGET, max_per_author=MAX_PER_AUTHOR_PER_RUN)
    wild_ids = {int(c["id"]) for c in wildcard_pool}

    # Overflow fill: prefer diverse extra verified seeds before same-author CF overflow
    if len(safe_pool) < SAFE_TARGET and len(avail_unranked_seeds) > len(wildcard_pool):
        extra_seeds = [c for c in avail_unranked_seeds if int(c["id"]) not in wild_ids]
        promoted = _select_diverse_pool(
            extra_seeds, SAFE_TARGET - len(safe_pool), max_per_author=MAX_PER_AUTHOR_PER_RUN
        )
        safe_pool.extend(promoted)
        safe_ids.update(int(c["id"]) for c in promoted)

    # Final CF overflow fill only if safe_pool still has room after diverse CF + extra seeds
    if len(safe_pool) < SAFE_TARGET:
        cf_overflow = [c for c in unranked_cf if int(c["id"]) not in safe_ids]
        if cf_overflow:
            safe_pool.extend(cf_overflow[: SAFE_TARGET - len(safe_pool)])

    # Fallback when every eligible candidate has already been ranked
    if not safe_pool and not wildcard_pool:
        safe_pool = _select_diverse_pool(already_ranked_cf, SAFE_TARGET, max_per_author=MAX_PER_AUTHOR_PER_RUN)
        safe_ids = {int(c["id"]) for c in safe_pool}
        fb_seen_hc = {str(c.get("hardcover_id") or "").strip() for c in safe_pool if c.get("hardcover_id")}
        fb_seen_ol = {str(c.get("openlibrary_key") or "").strip() for c in safe_pool if c.get("openlibrary_key")}
        fb_seen_gr = {str(c.get("goodreads_id") or "").strip() for c in safe_pool if c.get("goodreads_id")}
        fb_seen_canon: set[str] = set()
        for c in safe_pool:
            fb_seen_canon.update(canonical_work_keys(str(c.get("title") or ""), str(c.get("author") or "")))
        dedup_fb_seeds = _dedupe_candidates(
            [c for c in already_ranked_seeds if int(c["id"]) not in safe_ids],
            seen_hc=fb_seen_hc,
            seen_ol=fb_seen_ol,
            seen_gr=fb_seen_gr,
            seen_canon=fb_seen_canon,
            preferred_languages=pref_langs_list,
        )
        wildcard_pool = _select_diverse_pool(
            dedup_fb_seeds,
            WILDCARD_TARGET,
            max_per_author=MAX_PER_AUTHOR_PER_RUN,
        )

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

    excl_index = get_exclusion_index(db)
    blocked_authors = {a.lower() for a in cfg.get("blocked_authors") or []}
    blocked_genres = {g.lower() for g in cfg.get("blocked_genres") or []}

    def _eligible(cand: dict[str, Any]) -> bool:
        if is_candidate_excluded(cand, excl_index):
            return False
        if _is_candidate_blocked(cand, blocked_authors, blocked_genres):
            return False
        return True

    all_eligible_tbr_ids: set[int] = set()
    if feed_type == "tbr":
        all_tbr = [c for c in list_book_candidates(db, source="tbr", limit=150) if _eligible(c)]
        all_eligible_tbr_ids = {int(c["id"]) for c in all_tbr}
        ranked_tbr_ids = get_ranked_candidate_ids(db, "tbr", llm_only=llm_ready)
        pref_langs_cfg = cfg.get("preferred_languages")
        unranked_tbr = _dedupe_candidates(
            [c for c in all_tbr if int(c["id"]) not in ranked_tbr_ids],
            preferred_languages=pref_langs_cfg,
        )
        already_ranked_tbr = _dedupe_candidates(
            [c for c in all_tbr if int(c["id"]) in ranked_tbr_ids],
            preferred_languages=pref_langs_cfg,
        )
        # Prioritize unranked TBR books so >30 TBR lists progress cleanly over runs without wiping older ones
        safe_pool = (unranked_tbr + already_ranked_tbr)[:30]
        wildcard_pool: list[dict[str, Any]] = []
        rejected_hallucinations = 0
        delete_stale_tbr_recommendations(db, all_eligible_tbr_ids)
    else:
        ranked_for_you_ids = get_ranked_candidate_ids(db, "for_you", llm_only=llm_ready)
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
                db,
                cfg,
                taste_summary,
                ranked_ids=ranked_for_you_ids,
                transport=transport,
                llm_caller=llm_caller,
                progress_cb=progress_cb,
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
            score, reason = _metadata_baseline_score(
                cand, pref_authors, preferred_languages=cfg.get("preferred_languages")
            )
            rows.append({
                "candidate_id": cand["id"],
                "rerank_score": score,
                "reasoning": "",
                "match_reason": reason,
                "is_wildcard_rescue": False,
            })
        replace_or_upsert_recommendations(db, feed_type, rows, replace=False)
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
            already_read_books=excl_index["read_books"] if feed_type == "for_you" else None,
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
    rejected_wildcard_ids: list[int] = []
    already_read_ids: list[int] = []
    low_score_ids: list[tuple[int, float]] = []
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
            if feed_type == "for_you" and item.already_read_or_duplicate:
                already_read_ids.append(cid)
                continue
            is_wild = cid in wildcard_ids
            if is_wild:
                rescued = (item.rerank_score >= safe_median) and (item.rerank_score >= WILDCARD_MIN_SCORE)
                if not rescued:
                    rejected_wildcard_ids.append(cid)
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
                if feed_type == "for_you" and item.rerank_score < FOR_YOU_MIN_SCORE:
                    low_score_ids.append((cid, float(item.rerank_score)))
                    continue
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

    now_ts_iso = utc_now_iso()
    for r_cid in already_read_ids:
        update_candidate_context_and_profile(
            db, r_cid, raw_context={"already_read_excluded_at": now_ts_iso}
        )
        delete_recommendation_for_candidate(db, feed_type, r_cid)
    for l_cid, l_score in low_score_ids:
        update_candidate_context_and_profile(
            db, l_cid, raw_context={"low_score_excluded_at": now_ts_iso, "last_rerank_score": l_score}
        )
        delete_recommendation_for_candidate(db, feed_type, l_cid)
    for r_cid in rejected_wildcard_ids:
        update_candidate_context_and_profile(
            db, r_cid, raw_context={"wildcard_rejected_at": now_ts_iso}
        )

    if feed_type == "for_you":
        purge_low_score_recommendations(db, "for_you", FOR_YOU_MIN_SCORE)
    replace_or_upsert_recommendations(db, feed_type, rec_rows, replace=False)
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
