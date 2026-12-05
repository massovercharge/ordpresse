"""Global token bucket rate limiter and fair-share queue coordinator for ODS scraping."""

import asyncio
from collections import deque
import logging
import os
import threading
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set

logger = logging.getLogger(__name__)


class ScrapeCoordinator:
    def __init__(self) -> None:
        self.max_per_hour: int = int(os.getenv("ORDPRESSE_MAX_HOURLY_REQUESTS", "200"))
        self.burst_capacity: int = max(1, int(os.getenv("ORDPRESSE_BURST_TOKENS", "10")))
        self.refill_interval: float = 3600.0 / max(1, self.max_per_hour)  # 18.0s at 200/hr
        self.tokens: float = float(self.burst_capacity)
        self.last_refill: float = time.monotonic()
        self.__lock: Optional[asyncio.Lock] = None
        self._state_lock = threading.Lock()

        # Active builds tracking: build_id -> list of remaining missing words/items
        self.missing_by_build: Dict[str, List[str]] = {}
        self.missing_items_by_build: Dict[str, List[dict]] = {}
        self.resolved_words: Dict[str, Set[str]] = {}
        self.skip_remaining_flags: Set[str] = set()
        self.word_resolved_events: Dict[str, asyncio.Event] = {}

        # Build mode tracking: "server", "bookmarklet", "wait_choice", "skip"
        self.build_modes: Dict[str, str] = {}
        self.mode_events: Dict[str, asyncio.Event] = {}
        self.resolved_order: Dict[str, List[str]] = {}
        self._event_loops: Dict[str, asyncio.AbstractEventLoop] = {}

        # Round-robin queue of build_ids actively waiting for a server scrape token
        self._rr_queue: deque[str] = deque()
        self._active_server_waiters: Set[str] = set()

    @property
    def _lock(self) -> asyncio.Lock:
        if self.__lock is None:
            self.__lock = asyncio.Lock()
        return self.__lock

    @_lock.setter
    def _lock(self, val: Optional[asyncio.Lock]) -> None:
        self.__lock = val

    def _signal_event_threadsafe(self, build_id: str, evt_map: Dict[str, asyncio.Event]) -> None:
        evt = evt_map.get(build_id)
        if evt is None:
            return
        target_loop = self._event_loops.get(build_id)
        if target_loop is not None and target_loop.is_running():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is not target_loop:
                target_loop.call_soon_threadsafe(evt.set)
                return
        evt.set()

    def register_build(
        self,
        build_id: str,
        missing_words: List[Any],
        initial_mode: str = "server",
        items: Optional[List[dict]] = None,
    ) -> None:
        """Register a build with its list of missing words/items and execution mode."""
        clean_items: List[dict] = []
        if items:
            clean_items = [dict(it) for it in items]
        elif missing_words and isinstance(missing_words[0], dict):
            clean_items = [dict(it) for it in missing_words]
        else:
            for w in missing_words:
                if isinstance(w, dict):
                    clean_items.append(dict(w))
                elif isinstance(w, str) and w.strip():
                    clean_items.append({"word": w.strip(), "target": "ods", "priority": 1})

        # Ensure priority ordering: Priority 1 first, then Priority 2
        # Exclude Priority 3
        clean_items = [it for it in clean_items if it.get("priority", 1) in (1, 2)]
        clean_items.sort(key=lambda it: (it.get("priority", 1), 0 if it.get("target") == "ods" else 1))

        # Deduplicate by word lowercase while preserving order
        dedup_items: List[dict] = []
        seen_words = set()
        for it in clean_items:
            w_str = it.get("word", "").strip()
            if w_str and w_str.lower() not in seen_words:
                seen_words.add(w_str.lower())
                item_entry = {
                    "word": w_str,
                    "target": it.get("target", "ods"),
                    "priority": it.get("priority", 1),
                }
                if it.get("fallback_word"):
                    item_entry["fallback_word"] = str(it["fallback_word"]).strip()
                dedup_items.append(item_entry)

        with self._state_lock:
            self.missing_items_by_build[build_id] = dedup_items
            self.missing_by_build[build_id] = [it["word"] for it in dedup_items]
            self.resolved_words[build_id] = set()
            self.word_resolved_events[build_id] = asyncio.Event()
            if build_id not in self.build_modes:
                self.build_modes[build_id] = initial_mode
            self.mode_events[build_id] = asyncio.Event()
            try:
                self._event_loops[build_id] = asyncio.get_running_loop()
            except RuntimeError:
                pass

    def set_build_mode(self, build_id: str, mode: str) -> None:
        """Update scrape mode for a build (e.g. switch from 'bookmarklet' to 'server')."""
        with self._state_lock:
            self.build_modes[build_id] = mode
            if mode == "skip":
                self.skip_remaining_flags.add(build_id)
            if mode != "server":
                self._active_server_waiters.discard(build_id)
                self._rr_queue = deque(b for b in self._rr_queue if b != build_id)
            self._signal_event_threadsafe(build_id, self.mode_events)
            self._signal_event_threadsafe(build_id, self.word_resolved_events)

    def get_build_mode(self, build_id: str) -> str:
        """Get current scrape mode for build."""
        with self._state_lock:
            return self.build_modes.get(build_id, "server")

    def unregister_build(self, build_id: str) -> None:
        """Clean up all tracking structures for a completed/cancelled build."""
        with self._state_lock:
            self.missing_by_build.pop(build_id, None)
            self.missing_items_by_build.pop(build_id, None)
            self.resolved_words.pop(build_id, None)
            self.resolved_order.pop(build_id, None)
            self.skip_remaining_flags.discard(build_id)
            self.word_resolved_events.pop(build_id, None)
            self.build_modes.pop(build_id, None)
            self.mode_events.pop(build_id, None)
            self._event_loops.pop(build_id, None)
            self._active_server_waiters.discard(build_id)
            self._rr_queue = deque(b for b in self._rr_queue if b != build_id)

    def get_pending_items(self, build_id: str) -> List[dict]:
        """Return the list of items (with word, target, priority) still awaiting resolution."""
        with self._state_lock:
            all_items = list(self.missing_items_by_build.get(build_id, []))
            done = set(self.resolved_words.get(build_id, set()))
        done_lower = {w.lower() for w in done}
        return [it for it in all_items if it["word"] not in done and it["word"].lower() not in done_lower]

    def get_pending_words(self, build_id: str) -> List[str]:
        """Return the list of words still awaiting resolution for a specific build."""
        return [it["word"] for it in self.get_pending_items(build_id)]

    def get_resolved_count(self, build_id: str) -> int:
        """Return the number of unique words resolved so far for a specific build."""
        with self._state_lock:
            return len(self.resolved_words.get(build_id, set()))

    def get_recently_resolved(self, build_id: str, limit: int = 2) -> List[str]:
        """Return the last `limit` unique words resolved for this build."""
        with self._state_lock:
            words = list(self.resolved_order.get(build_id, []))
        recent: List[str] = []
        for w in reversed(words):
            if w not in recent:
                recent.append(w)
            if len(recent) >= limit:
                break
        return list(reversed(recent))

    def mark_word_resolved(self, word: str, build_id: Optional[str] = None) -> None:
        """Mark a word as resolved across builds (or for a specific build) and wake waiting loops."""
        w_clean = word.strip()
        w_low = w_clean.lower()
        with self._state_lock:
            target_bids = (
                [build_id]
                if build_id and build_id in self.missing_by_build
                else list(self.missing_by_build.keys())
            )
            for bid in target_bids:
                words = self.missing_by_build.get(bid, [])
                matched = False
                for candidate in words:
                    if candidate.lower() == w_low:
                        self.resolved_words.setdefault(bid, set()).add(candidate)
                        self.resolved_order.setdefault(bid, []).append(candidate)
                        matched = True
                if not matched and bid == build_id:
                    self.resolved_words.setdefault(bid, set()).add(w_clean)
                    self.resolved_order.setdefault(bid, []).append(w_clean)
                self._signal_event_threadsafe(bid, self.word_resolved_events)

            if build_id and build_id not in target_bids:
                self.resolved_words.setdefault(build_id, set()).add(w_clean)
                self.resolved_order.setdefault(build_id, []).append(w_clean)
                self._signal_event_threadsafe(build_id, self.word_resolved_events)

    def trigger_skip_remaining(self, build_id: str) -> None:
        """Signal that a build should skip any remaining scrape queue and proceed directly to compilation."""
        with self._state_lock:
            self.skip_remaining_flags.add(build_id)
            self.build_modes[build_id] = "skip"
            self._active_server_waiters.discard(build_id)
            self._rr_queue = deque(b for b in self._rr_queue if b != build_id)
            self._signal_event_threadsafe(build_id, self.mode_events)
            self._signal_event_threadsafe(build_id, self.word_resolved_events)

    def should_skip_remaining(self, build_id: str) -> bool:
        """Check if user requested to skip the remaining queue for this build."""
        with self._state_lock:
            return build_id in self.skip_remaining_flags

    def _refill(self) -> None:
        now = time.monotonic()
        elapsed = now - self.last_refill
        added = elapsed / self.refill_interval
        if added > 0:
            self.tokens = min(float(self.burst_capacity), self.tokens + added)
            self.last_refill = now

    async def acquire_token_or_peer_resolve(
        self,
        build_id: str,
        word: str,
        on_wait_callback: Optional[Callable[[float, int], Awaitable[None]]] = None,
        is_cancelled: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """
        Returns True if the server should scrape `word` now.
        Returns False if `word` was already resolved by the peer bookmarklet OR the user clicked skip.
        """
        w_low = word.strip().lower()
        try:
            running_loop = asyncio.get_running_loop()
            with self._state_lock:
                self._event_loops[build_id] = running_loop
        except RuntimeError:
            pass

        try:
            while True:
                if is_cancelled and is_cancelled():
                    raise RuntimeError("Byggeprocessen blev afbrudt af brugeren.")

                if self.should_skip_remaining(build_id):
                    return False

                with self._state_lock:
                    resolved = set(self.resolved_words.get(build_id, set()))
                if word in resolved or any(r.lower() == w_low for r in resolved):
                    return False

                mode = self.get_build_mode(build_id)

                # If mode is bookmarklet or wait_choice, DO NOT scrape from server!
                if mode in ("bookmarklet", "wait_choice"):
                    with self._state_lock:
                        self._active_server_waiters.discard(build_id)
                    evt = self.word_resolved_events.get(build_id)
                    mode_evt = self.mode_events.get(build_id)
                    if evt:
                        evt.clear()
                    if mode_evt:
                        mode_evt.clear()

                    # Re-check after clearing events to avoid lost wakeups
                    if is_cancelled and is_cancelled():
                        raise RuntimeError("Byggeprocessen blev afbrudt af brugeren.")
                    if self.should_skip_remaining(build_id):
                        return False
                    with self._state_lock:
                        resolved_now = set(self.resolved_words.get(build_id, set()))
                    if word in resolved_now or any(r.lower() == w_low for r in resolved_now):
                        return False
                    if self.get_build_mode(build_id) not in ("bookmarklet", "wait_choice"):
                        continue

                    pending_count = len(self.get_pending_words(build_id))
                    if on_wait_callback:
                        try:
                            res = on_wait_callback(0.0, pending_count)
                            if asyncio.iscoroutine(res):
                                await res
                        except Exception as cb_err:
                            if is_cancelled and is_cancelled():
                                raise RuntimeError("Byggeprocessen blev afbrudt af brugeren.") from cb_err
                            logger.debug(f"on_wait_callback exception: {cb_err}")

                    if (evt and evt.is_set()) or (mode_evt and mode_evt.is_set()):
                        continue

                    waiters = []
                    if evt:
                        waiters.append(asyncio.create_task(evt.wait()))
                    if mode_evt:
                        waiters.append(asyncio.create_task(mode_evt.wait()))

                    if waiters:
                        done, pending = await asyncio.wait(
                            waiters,
                            timeout=1.5,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for t in pending:
                            t.cancel()
                    else:
                        await asyncio.sleep(1.0)
                    continue

                # mode == "server": acquire token via polite token bucket
                wait_seconds = 0.0
                can_scrape = False

                with self._state_lock:
                    self._active_server_waiters.add(build_id)
                    if build_id not in self._rr_queue:
                        self._rr_queue.append(build_id)

                async with self._lock:
                    self._refill()
                    with self._state_lock:
                        while self._rr_queue and (
                            self.build_modes.get(self._rr_queue[0], "server") != "server"
                            or self._rr_queue[0] not in self._active_server_waiters
                        ):
                            self._rr_queue.popleft()
                        head_bid = self._rr_queue[0] if self._rr_queue else build_id

                    if self.tokens >= 1.0:
                        if head_bid == build_id:
                            with self._state_lock:
                                if self._rr_queue and self._rr_queue[0] == build_id:
                                    self._rr_queue.popleft()
                                self._active_server_waiters.discard(build_id)
                            self.tokens -= 1.0
                            can_scrape = True
                        else:
                            wait_seconds = min(0.2, self.refill_interval)
                    else:
                        wait_seconds = (1.0 - self.tokens) * self.refill_interval

                if can_scrape:
                    return True

                evt = self.word_resolved_events.get(build_id)
                mode_evt = self.mode_events.get(build_id)
                if evt:
                    evt.clear()
                if mode_evt:
                    mode_evt.clear()

                pending_count = len(self.get_pending_words(build_id))
                if on_wait_callback:
                    try:
                        res = on_wait_callback(wait_seconds, pending_count)
                        if asyncio.iscoroutine(res):
                            await res
                    except Exception as cb_err:
                        if is_cancelled and is_cancelled():
                            raise RuntimeError("Byggeprocessen blev afbrudt af brugeren.") from cb_err
                        logger.debug(f"on_wait_callback exception: {cb_err}")

                # If tokens became available during callback (e.g. test hook), retry immediately
                if self.tokens >= 1.0 or (evt and evt.is_set()) or (mode_evt and mode_evt.is_set()):
                    continue

                waiters = []
                if evt:
                    waiters.append(asyncio.create_task(evt.wait()))
                if mode_evt:
                    waiters.append(asyncio.create_task(mode_evt.wait()))

                if waiters:
                    done, pending = await asyncio.wait(
                        waiters,
                        timeout=min(wait_seconds, 2.0),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for t in pending:
                        t.cancel()
                else:
                    await asyncio.sleep(min(wait_seconds, 2.0))
        finally:
            with self._state_lock:
                self._active_server_waiters.discard(build_id)


coordinator = ScrapeCoordinator()
