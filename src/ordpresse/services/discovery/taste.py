"""Compressed LLM user_taste_summary with atomic hypotheses, 90-day Beta time decay, and A/B calibration."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import re
from typing import Any, Literal, Optional

import httpx

from ordpresse.db import Database
from ordpresse.services.discovery.enrichment import profile_candidates_concurrently
from ordpresse.services.discovery.llm_client import LLMCaller, LLMRateLimitError, call_json_llm
from ordpresse.services.discovery.schemas import (
    CalibrationBatchOutput,
    TasteSummaryOutput,
)
from ordpresse.services.discovery.store import (
    get_book_candidate,
    get_discovery_config,
    get_signal_counts,
    get_taste_summary,
    insert_calibration_responses,
    list_calibration_responses,
    list_signals,
    mark_calibrations_compressed,
    save_taste_summary,
    utc_now_iso,
)

logger = logging.getLogger(__name__)

# Shared process-wide lock preventing concurrent taste recomputes across API & background runs
taste_recompute_lock = asyncio.Lock()

MIN_POSITIVE_SIGNALS = 2
INCREMENTAL_SIGNAL_THRESHOLD = 3
TIME_DECAY_WINDOW_DAYS = 90
CALIBRATION_FULL_LIMIT = 30
CORE_SUMMARY_MAX_CHARS = 3200
HYPOTHESIS_MAX_CHARS = 240
MAX_ACTIVE_HYPOTHESES = 12
MAX_REJECTED_HYPOTHESES = 20


def _parse_iso_dt(raw: str | None) -> Optional[datetime]:
    s = (raw or "").strip()
    if not s:
        return None
    if re.match(r"^\d{4}$", s):
        try:
            return datetime(int(s), 6, 15, tzinfo=timezone.utc)
        except ValueError:
            return None
    if re.match(r"^\d{4}-\d{2}$", s):
        try:
            y, m = s.split("-", 1)
            return datetime(int(y), int(m), 15, tzinfo=timezone.utc)
        except ValueError:
            return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        try:
            dt = datetime.strptime(s[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            return dt
        except ValueError:
            return None


def _recency_bucket(date_str: str | None, fallback_iso: str | None, now_dt: datetime) -> str:
    dt = _parse_iso_dt(date_str) or _parse_iso_dt(fallback_iso)
    if dt is None:
        return "historical"
    return "recent_90d" if (now_dt - dt) <= timedelta(days=TIME_DECAY_WINDOW_DAYS) else "historical"


def _normalize_statement(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def _statement_tokens(text: str) -> set[str]:
    return {
        tok
        for tok in re.findall(r"[a-z0-9æøå]+", text.lower())
        if len(tok) >= 2 or tok.isdigit()
    }


def _is_near_duplicate_statement(candidate: str, existing: str) -> bool:
    if _normalize_statement(candidate) == _normalize_statement(existing):
        return True
    a = _statement_tokens(candidate)
    b = _statement_tokens(existing)
    if len(a) < 4 or len(b) < 4:
        return False
    overlap = len(a & b)
    jaccard = overlap / len(a | b)
    containment = overlap / min(len(a), len(b))
    return jaccard >= 0.72 or (overlap >= 5 and containment >= 0.85)


def _merge_hypotheses(
    llm_hypotheses: list[dict[str, Any]],
    existing_hypotheses: list[dict[str, Any]],
    *,
    preserve_inferred: bool = False,
) -> list[dict[str, Any]]:
    confirmed = [dict(h, status="confirmed") for h in existing_hypotheses if h.get("status") == "confirmed"]
    rejected = [dict(h, status="rejected") for h in existing_hypotheses if h.get("status") == "rejected"]
    prior_inferred = [dict(h, status="inferred") for h in existing_hypotheses if h.get("status") == "inferred"] if preserve_inferred else []
    seen_statements = [str(h.get("statement", "")) for h in confirmed + rejected if h.get("statement")]
    used_ids = {str(h["id"]) for h in confirmed + rejected if h.get("id")}

    active: list[dict[str, Any]] = list(confirmed)
    next_idx = 1
    for item in llm_hypotheses + prior_inferred:
        if len(active) >= MAX_ACTIVE_HYPOTHESES:
            break
        stmt = str(item.get("statement") or "").strip()[:HYPOTHESIS_MAX_CHARS]
        if not stmt:
            continue
        if any(_is_near_duplicate_statement(stmt, prev) for prev in seen_statements):
            continue
        pol = str(item.get("polarity") or "nuance").strip().lower()
        if pol not in ("like", "dislike", "nuance"):
            pol = "nuance"
        hid = str(item.get("id") or "").strip()
        if not hid or hid in used_ids:
            while f"h{next_idx}" in used_ids:
                next_idx += 1
            hid = f"h{next_idx}"
        used_ids.add(hid)
        active.append({"id": hid, "statement": stmt, "polarity": pol, "status": "inferred"})
        seen_statements.append(stmt)

    return active + rejected[:MAX_REJECTED_HYPOTHESES]


def _count_total_signals(db: Database) -> int:
    counts = get_signal_counts(db)
    return (
        counts["favorite"]
        + counts["like"]
        + counts["dislike"]
        + counts["dnf"]
        + counts["dismissed"]
        + counts["calibration"]
    )


def count_unprocessed_signals(db: Database) -> int:
    summary = get_taste_summary(db)
    uncompressed_cal = len(list_calibration_responses(db, uncompressed_only=True, limit=200))
    if summary is None:
        return _count_total_signals(db)
    gen_at = summary["generated_at"]
    row = db.cache_conn.execute(
        """
        SELECT COUNT(*) AS c FROM discovery_signals
        WHERE signal_type IN ('favorite', 'like', 'dislike', 'dnf', 'dismissed')
          AND NOT (signal_type = 'dnf' AND dnf_overridden = 1)
          AND updated_at > ?
        """,
        (gen_at,),
    ).fetchone()
    return uncompressed_cal + int(row["c"] or 0)


def is_taste_summary_stale(db: Database) -> bool:
    summary = get_taste_summary(db)
    cfg = get_discovery_config(db, include_secrets=False)
    counts = get_signal_counts(db)
    if summary is None:
        return (counts["favorite"] + counts["like"]) >= MIN_POSITIVE_SIGNALS
    if summary["time_decay_enabled"] != cfg["enable_time_decay_beta"]:
        return True
    return count_unprocessed_signals(db) >= INCREMENTAL_SIGNAL_THRESHOLD


def get_taste_summary_state(db: Database) -> dict[str, Any]:
    cfg = get_discovery_config(db, include_secrets=False)
    summary = get_taste_summary(db)
    counts = get_signal_counts(db)
    uncompressed = len(list_calibration_responses(db, uncompressed_only=True, limit=200))
    return {
        "summary": summary,
        "enable_time_decay_beta": cfg["enable_time_decay_beta"],
        "llm_configured": cfg["llm_configured"],
        "llm_model": cfg["llm_model"],
        "signal_counts": counts,
        "min_positive_required": MIN_POSITIVE_SIGNALS,
        "uncompressed_calibrations": uncompressed,
        "is_stale": is_taste_summary_stale(db),
    }


def _serialize_signal_for_llm(
    db: Database,
    sig: dict[str, Any],
    *,
    include_recency: bool,
    now_dt: datetime,
) -> dict[str, Any]:
    stype = sig["signal_type"]
    label_map = {
        "favorite": "[FAVORIT]",
        "like": "[LIKE]",
        "dislike": "[DISLIKE]",
        "dnf": "[DNF / DISLIKE]",
        "dismissed": "[AFVIST / DISLIKE]",
        "neutral": "[NEUTRAL 3★]",
    }
    entry: dict[str, Any] = {
        "signal": label_map.get(stype, stype),
        "weight": sig["weight"],
    }
    if sig.get("rating"):
        entry["rating"] = sig["rating"]
    if sig.get("review_text"):
        entry["user_review"] = sig["review_text"][:400]
    if sig.get("progress_pct"):
        entry["stopped_at_pct"] = sig["progress_pct"]

    cand = get_book_candidate(db, int(sig["candidate_id"])) if sig.get("candidate_id") else None
    if cand and cand.get("profile"):
        entry["book_profile"] = cand["profile"]
    else:
        entry["book_meta"] = {
            "title": sig.get("title", ""),
            "author": sig.get("author", ""),
        }
    if include_recency:
        entry["recency"] = _recency_bucket(sig.get("signal_date"), sig.get("updated_at"), now_dt)
    return entry


def _build_taste_system_prompt(*, time_decay_enabled: bool, incremental: bool) -> str:
    mode_note = (
        "Du laver en INKREMENTEL opdatering af brugerens eksisterende bog-smagsprofil ud fra nye signaler og A/B-svar.\n"
        if incremental
        else "Du syntetiserer en komprimeret bog-smagsprofil på dansk ud fra brugerens bogprofiler, anmeldelser og A/B-svar.\n"
    )
    decay_block = ""
    if time_decay_enabled:
        decay_block = (
            "\nTIDSVÆGTNING (BETA AKTIVERET):\n"
            "- Signaler og A/B-svar er mærket med 'recent_90d' vs 'historical'.\n"
            "- Kerne-smag (75-80% vægt): Anker bygget på hele historikken — 5★ [FAVORIT]-bøger forbliver ALTID kerne-anker.\n"
            "- Nylig retning (20-25% vægt): Tendenser fra de seneste 90 dage.\n"
            "- Anti-støj-regel: Enkeltstående afvigelser i de seneste 90 dage skal ignoreres; "
            "en ny retning påvirker først profilen ved mindst 2-3 ensrettede signaler.\n"
        )
    return (
        f"{mode_note}"
        "Du er en skarp, nøgtern litteratur-smagsanalytiker. Outputtet skal være PÅ DANSK og beskrive MØNSTRE frem for en liste af titler.\n"
        "SIGNAL-HIERARKI:\n"
        "- [FAVORIT] (5★, vægt 2.0): Permanent kerne-anker.\n"
        "- [LIKE] (4★, vægt 1.0): Klart positivt signal.\n"
        "- [DISLIKE] (1-2★) / [DNF / DISLIKE] / [AFVIST / DISLIKE]: Eksplicitte fravalg og dealbreakers.\n"
        "- [NEUTRAL 3★]: Kun medtaget for kontrast og nuancer via brugerens note.\n"
        "- Behandl 'confirmed_hypotheses' som sandhed, og 'rejected_hypotheses' som mod-eksempler der IKKE må gentages.\n"
        f"{decay_block}\n"
        "STRUKTUR & BUDGET:\n"
        "- 'core_summary': maks. ~400 ord (maks. 3200 tegn) i korte danske afsnit adskilt af tomme linjer (\\n\\n): "
        "kernepræferencer, tempo/prosa/dybde, nuancer fra A/B-kalibrering og tydelige fravalg.\n"
        "- 'hypotheses': 3 til 12 atomare, redigerbare udsagn på dansk (maks. 240 tegn pr. udsagn).\n"
        "- Gentag IKKE allerede bekræftede hypoteser.\n"
        "- Returnér KUN et enkelt gyldigt JSON-objekt:\n"
        "{\n"
        '  "core_summary": "Kort struktureret dansk smagsprofil",\n'
        '  "hypotheses": [\n'
        '    {"id": "h1", "statement": "Atomar hypotese på dansk", "polarity": "like|dislike|nuance", "status": "inferred"}\n'
        "  ]\n"
        "}"
    )


def _select_balanced_signals(
    all_signals: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    favs = [s for s in all_signals if s["signal_type"] == "favorite"]
    likes = [s for s in all_signals if s["signal_type"] == "like"]
    positives: list[dict[str, Any]] = []
    positives.extend(favs[:20])
    positives.extend(likes[:10])
    if len(positives) < 30:
        spare = 30 - len(positives)
        extra_favs = favs[20 : 20 + spare]
        positives.extend(extra_favs)
        spare -= len(extra_favs)
        if spare > 0:
            positives.extend(likes[10 : 10 + spare])

    negatives = [
        s
        for s in all_signals
        if s["signal_type"] in ("dislike", "dnf", "dismissed")
        and not (s["signal_type"] == "dnf" and s.get("dnf_overridden"))
    ][:15]
    neutrals = [
        s for s in all_signals if s["signal_type"] == "neutral" and (s.get("review_text") or "").strip()
    ][:5]
    return positives, negatives + neutrals


async def ensure_signal_profiles(
    db: Database,
    cfg: Optional[dict[str, Any]] = None,
    *,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    llm_caller: Optional[LLMCaller] = None,
) -> int:
    """Pre-profile unprofiled signal books outside the taste recompute lock."""
    cfg = cfg or get_discovery_config(db, include_secrets=True)
    if llm_caller is None and not str(cfg.get("llm_api_key") or "").strip():
        return 0
    all_signals = list_signals(db, include_overridden_dnf=False, limit=500)
    pos_rows, neg_rows = _select_balanced_signals(all_signals)
    to_profile: list[dict[str, Any]] = []
    seen_cids: set[int] = set()
    for s in (pos_rows + neg_rows):
        cid = s.get("candidate_id")
        if not cid or int(cid) in seen_cids:
            continue
        cand = get_book_candidate(db, int(cid))
        if cand and not cand.get("profile"):
            seen_cids.add(int(cid))
            to_profile.append(cand)
    if not to_profile:
        return 0
    await profile_candidates_concurrently(
        db,
        to_profile,
        cfg,
        concurrency=4,
        transport=transport,
        llm_caller=llm_caller,
        fetch_external=True,
    )
    return len(to_profile)


async def synthesize_taste_summary(
    db: Database,
    cfg: Optional[dict[str, Any]] = None,
    *,
    force_full: bool = False,
    pre_profile: bool = True,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    llm_caller: Optional[LLMCaller] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    cfg = cfg or get_discovery_config(db, include_secrets=True)
    if llm_caller is None and not str(cfg.get("llm_api_key") or "").strip():
        return {"status": "not_configured", "updated": False}

    now_dt = now or datetime.now(timezone.utc).replace(microsecond=0)
    now_iso = now_dt.isoformat()
    time_decay = bool(cfg.get("enable_time_decay_beta"))
    existing = get_taste_summary(db)
    all_signals = list_signals(db, include_overridden_dnf=False, limit=500)
    all_positives = [s for s in all_signals if s["signal_type"] in ("favorite", "like")]
    total_cal_count = len(list_calibration_responses(db, uncompressed_only=False, limit=CALIBRATION_FULL_LIMIT))

    if len(all_positives) < (1 if force_full else MIN_POSITIVE_SIGNALS) and total_cal_count == 0:
        return {
            "status": "insufficient_signals",
            "positive_count": len(all_positives),
            "required": MIN_POSITIVE_SIGNALS,
            "updated": False,
        }

    incremental = (
        not force_full
        and existing is not None
        and existing["time_decay_enabled"] == time_decay
        and count_unprocessed_signals(db) >= INCREMENTAL_SIGNAL_THRESHOLD
    )

    existing_hyps = existing["hypotheses"] if existing else []
    confirmed_hyps = [h for h in existing_hyps if h.get("status") == "confirmed"]
    rejected_hyps = [h for h in existing_hyps if h.get("status") == "rejected"]

    if incremental and existing is not None:
        gen_at = existing["generated_at"]
        new_sigs = [s for s in all_signals if str(s.get("updated_at") or "") > gen_at]
        pos_rows, neg_rows = _select_balanced_signals(new_sigs)
        cal_rows = list_calibration_responses(db, uncompressed_only=True, limit=CALIBRATION_FULL_LIMIT)
    else:
        pos_rows, neg_rows = _select_balanced_signals(all_signals)
        # Full recompute: include latest 30 calibration_responses regardless of compressed_at
        cal_rows = list_calibration_responses(db, uncompressed_only=False, limit=CALIBRATION_FULL_LIMIT)

    # Ensure selected signal books have cached Lag B BookProfiles before synthesizing taste summary
    if pre_profile and (llm_caller is not None or str(cfg.get("llm_api_key") or "").strip()):
        to_profile: list[dict[str, Any]] = []
        seen_cids: set[int] = set()
        for s in (pos_rows + neg_rows):
            cid = s.get("candidate_id")
            if not cid or int(cid) in seen_cids:
                continue
            cand = get_book_candidate(db, int(cid))
            if cand and not cand.get("profile"):
                seen_cids.add(int(cid))
                to_profile.append(cand)
        if to_profile:
            try:
                await profile_candidates_concurrently(
                    db,
                    to_profile,
                    cfg,
                    concurrency=4,
                    transport=transport,
                    llm_caller=llm_caller,
                    fetch_external=True,
                )
            except LLMRateLimitError:
                raise
            except Exception as exc:
                logger.warning("Signal BookProfile enrichment warning: %s", exc)

    signal_payload = [
        _serialize_signal_for_llm(db, s, include_recency=time_decay, now_dt=now_dt)
        for s in (pos_rows + neg_rows)
    ]
    cal_payload = [
        {
            "tested_axis": c["tested_axis"],
            "premise_a": c["premise_a"],
            "premise_b": c["premise_b"],
            "choice": c["choice"],
            **({"note": c["optional_note"]} if c.get("optional_note") else {}),
            **({"recency": _recency_bucket(c["created_at"], c["created_at"], now_dt)} if time_decay else {}),
        }
        for c in cal_rows
    ]

    user_obj: dict[str, Any] = {
        "mode": "incremental" if incremental else "full",
        "book_signals": signal_payload,
        "ab_calibrations": cal_payload,
        "confirmed_hypotheses": [h["statement"] for h in confirmed_hyps],
        "rejected_hypotheses_counter_examples": [h["statement"] for h in rejected_hyps],
    }
    if incremental and existing is not None:
        user_obj["existing_core_summary"] = existing["core_summary"]
        user_obj["existing_hypotheses"] = existing_hyps

    raw = await call_json_llm(
        cfg,
        system_prompt=_build_taste_system_prompt(time_decay_enabled=time_decay, incremental=incremental),
        user_prompt=json.dumps(user_obj, ensure_ascii=False),
        temperature=0.2,
        retries=1,
        timeout=90.0,
        max_tokens=6144,
        transport=transport,
        llm_caller=llm_caller,
    )

    raw_summary = str(raw.get("core_summary") or "").strip()[:CORE_SUMMARY_MAX_CHARS]
    raw_hyps = raw.get("hypotheses") if isinstance(raw.get("hypotheses"), list) else []
    sanitized_hyps: list[dict[str, Any]] = []
    for idx, h in enumerate(raw_hyps[:MAX_ACTIVE_HYPOTHESES], start=1):
        if not isinstance(h, dict):
            continue
        stmt = str(h.get("statement") or "").strip()[:HYPOTHESIS_MAX_CHARS]
        if not stmt:
            continue
        pol = str(h.get("polarity") or "nuance").strip().lower()
        if pol not in ("like", "dislike", "nuance"):
            pol = "nuance"
        sanitized_hyps.append({
            "id": str(h.get("id") or f"h{idx}").strip()[:32] or f"h{idx}",
            "statement": stmt,
            "polarity": pol,
            "status": "inferred",
        })

    validated = TasteSummaryOutput.model_validate({
        "core_summary": raw_summary,
        "hypotheses": sanitized_hyps,
    })
    # Re-read latest stored hypotheses so mid-flight confirm/delete actions are never overwritten
    latest_summary = get_taste_summary(db)
    latest_hyps = latest_summary["hypotheses"] if latest_summary else existing_hyps
    merged_hyps = _merge_hypotheses(
        [h.model_dump() for h in validated.hypotheses],
        latest_hyps,
        preserve_inferred=incremental,
    )
    saved = save_taste_summary(
        db,
        core_summary=validated.core_summary.strip(),
        hypotheses=merged_hyps,
        time_decay_enabled=time_decay,
        signals_count_at_gen=_count_total_signals(db),
        generated_at=now_iso,
    )
    mark_calibrations_compressed(db, now_iso)
    return {
        "status": "completed",
        "updated": True,
        "mode": "incremental" if incremental else "full",
        "time_decay_enabled": time_decay,
        "positive_count": len(pos_rows),
        "negative_count": len(neg_rows),
        "calibrations_used": len(cal_rows),
        "summary": saved,
    }


def apply_hypothesis_action(
    db: Database,
    *,
    hypothesis_id: str,
    action: Literal["confirm", "reject", "edit", "delete"],
    statement: Optional[str] = None,
) -> tuple[dict[str, Any], bool]:
    existing = get_taste_summary(db)
    if existing is None:
        raise LookupError("Ingen smagsprofil fundet endnu.")
    hyps = list(existing["hypotheses"])
    found = False
    changed = False
    for idx, h in enumerate(hyps):
        if str(h.get("id")) == hypothesis_id:
            found = True
            if action == "confirm":
                if h.get("status") != "confirmed":
                    h["status"] = "confirmed"
                    changed = True
            elif action == "reject":
                if h.get("status") != "rejected":
                    h["status"] = "rejected"
                    changed = True
            elif action == "edit":
                cleaned = (statement or "").strip()[:HYPOTHESIS_MAX_CHARS]
                if not cleaned:
                    raise ValueError("Hypotesen må ikke være tom.")
                if h.get("statement") != cleaned or h.get("status") != "confirmed":
                    h["statement"] = cleaned
                    h["status"] = "confirmed"
                    changed = True
            elif action == "delete":
                hyps.pop(idx)
                changed = True
            break
    if not found:
        raise LookupError("Hypotese ikke fundet.")
    saved = save_taste_summary(
        db,
        core_summary=existing["core_summary"],
        hypotheses=hyps,
        time_decay_enabled=existing["time_decay_enabled"],
        signals_count_at_gen=existing["signals_count_at_gen"],
        generated_at=existing["generated_at"],
    )
    return saved, changed


async def generate_calibration_questions(
    db: Database,
    cfg: Optional[dict[str, Any]] = None,
    *,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    llm_caller: Optional[LLMCaller] = None,
) -> dict[str, Any]:
    cfg = cfg or get_discovery_config(db, include_secrets=True)
    if llm_caller is None and not str(cfg.get("llm_api_key") or "").strip():
        return {"status": "not_configured", "questions": []}

    summary = get_taste_summary(db)
    already_tested = [
        c["tested_axis"] for c in list_calibration_responses(db, limit=60) if c.get("tested_axis")
    ]
    if summary and summary.get("core_summary"):
        context: dict[str, Any] = {
            "source": "taste_summary",
            "core_summary": summary["core_summary"],
            "hypotheses": [
                {"statement": h["statement"], "polarity": h.get("polarity"), "status": h.get("status")}
                for h in summary.get("hypotheses") or []
            ],
            "already_tested_axes": already_tested,
        }
    else:
        sigs = list_signals(
            db,
            signal_types=["favorite", "like", "dislike", "dnf"],
            include_overridden_dnf=False,
            limit=30,
        )
        context = {
            "source": "signals_fallback",
            "liked_books": [f"{s['title']} — {s['author']}" for s in sigs if s["signal_type"] in ("favorite", "like")][:12],
            "disliked_books": [f"{s['title']} — {s['author']}" for s in sigs if s["signal_type"] in ("dislike", "dnf")][:8],
            "already_tested_axes": already_tested,
        }

    system_prompt = (
        "Du designer korte, skarpe A/B-kalibreringskort på dansk for at finde blinde vinkler i en boglæsers smagsprofil.\n"
        "REGLER:\n"
        "- Generér mellem 3 og 5 A/B-kort.\n"
        "- Hvert kort har to korte, fiktive 2-linjers bog-pitches (A og B), der KUN adskiller sig på ÉN konkret litterær akse "
        "(f.eks. håndværks-/teknologihistorisk fokus vs. familiedrama, episk tidsspand vs. tæt enkelt-karakter, nøgtern prosa vs. lyrisk tone).\n"
        "- Undgå akser der allerede findes i 'already_tested_axes'.\n"
        "- Returnér KUN et gyldigt JSON-objekt:\n"
        "{\n"
        '  "questions": [\n'
        '    {"tested_axis": "Kort navn på akse", "premise_a": "2-linjers bog-pitch A", "premise_b": "2-linjers bog-pitch B"}\n'
        "  ]\n"
        "}"
    )

    raw = await call_json_llm(
        cfg,
        system_prompt=system_prompt,
        user_prompt=json.dumps(context, ensure_ascii=False),
        temperature=0.5,
        retries=1,
        timeout=60.0,
        max_tokens=4096,
        transport=transport,
        llm_caller=llm_caller,
    )
    raw_qs = raw.get("questions") if isinstance(raw.get("questions"), list) else []
    sanitized = []
    for q in raw_qs[:5]:
        if not isinstance(q, dict):
            continue
        axis = str(q.get("tested_axis") or "").strip()[:120]
        pa = str(q.get("premise_a") or "").strip()[:320]
        pb = str(q.get("premise_b") or "").strip()[:320]
        if axis and pa and pb:
            sanitized.append({"tested_axis": axis, "premise_a": pa, "premise_b": pb})
    validated = CalibrationBatchOutput.model_validate({"questions": sanitized})
    return {
        "status": "ok",
        "source": context["source"],
        "questions": [q.model_dump() for q in validated.questions],
    }


def save_calibration_responses(db: Database, items: list[dict[str, Any]]) -> dict[str, Any]:
    ids = insert_calibration_responses(db, items)
    uncompressed = len(list_calibration_responses(db, uncompressed_only=True, limit=200))
    return {
        "saved": len(ids),
        "ids": ids,
        "uncompressed_count": uncompressed,
    }
