/**
 * Opdag (AI-driven Book Recommendation Engine, Concept Hunters, Smagsprofil & A/B Calibration)
 */

(function () {
    const LANG_LABELS = {
        da: 'Dansk',
        en: 'Engelsk',
        no: 'Norsk',
        sv: 'Svensk',
        de: 'Tysk',
        fr: 'Fransk',
        es: 'Spansk',
    };

    const state = {
        activeMode: 'for_you', // 'for_you' | 'tbr' | 'hunt'
        activeHuntId: null,
        hunts: [],
        items: [],
        calibrationQuestions: [],
        calibrationChoices: {},
        preferredLanguages: ['da', 'en'],
        autoFetchEnabled: false,
        autoFetchMinScore: 85,
        pollToken: 0,
        ratingHydrationToken: 0,
        ratingInFlight: new Set(),
        ratingRateLimitedUntil: 0,
        markReadRating: null,
        markReadDateMode: 'unknown',
    };

    function _formatCompactRatingsCount(count) {
        const n = Number(count || 0);
        if (!Number.isFinite(n) || n <= 0) return '';
        if (n >= 1000000) {
            return `${(n / 1000000).toFixed(1).replace('.', ',')} mio.`;
        }
        if (n >= 10000) {
            return `${Math.round(n / 1000)}k`;
        }
        if (n >= 1000) {
            return `${(n / 1000).toFixed(1).replace('.', ',')}k`;
        }
        return String(Math.round(n));
    }

    function _safeGoodreadsBookUrl(url) {
        const cleaned = typeof safeHttpUrl === 'function' ? safeHttpUrl(url || '') : String(url || '');
        if (!cleaned) return '';
        return /^https:\/\/www\.goodreads\.com\/book\/show\/\d+$/.test(cleaned) ? cleaned : '';
    }

    function _renderGoodreadsRatingInner(item) {
        if (!item) return '';
        const rating = Number(item.goodreads_rating);
        if (!Number.isFinite(rating) || rating <= 0 || rating > 5) return '';
        const ratingStr = rating.toFixed(2).replace('.', ',');
        const cnt = Number(item.goodreads_ratings_count || 0);
        const hasCnt = Number.isFinite(cnt) && cnt > 0;
        const compactCnt = hasCnt ? _formatCompactRatingsCount(cnt) : '';
        const fullCnt = hasCnt ? Math.round(cnt).toLocaleString('da-DK') : '';
        const tip = hasCnt
            ? `Goodreads-rating: ${ratingStr} / 5 (${fullCnt} bedømmelser)`
            : `Goodreads-rating: ${ratingStr} / 5`;
        const label = compactCnt ? `★ ${ratingStr} (${compactCnt})` : `★ ${ratingStr}`;
        const safeUrl = _safeGoodreadsBookUrl(item.goodreads_url || '');
        const cls = 'px-1.5 py-0.5 bg-[#D4A359]/15 text-[#E6BC73] border border-[#D4A359]/35 rounded font-medium tabular-nums inline-flex items-center gap-0.5';
        if (safeUrl) {
            return `<a href="${escapeHtml(safeUrl)}" target="_blank" rel="noopener noreferrer" data-tip="${escapeHtml(tip)}" class="${cls} hover:bg-[#D4A359]/25">${escapeHtml(label)}</a>`;
        }
        return `<span data-tip="${escapeHtml(tip)}" class="${cls}">${escapeHtml(label)}</span>`;
    }

    function _renderGoodreadsRatingSlot(item) {
        const inner = _renderGoodreadsRatingInner(item);
        const cid = escapeHtml(item && item.id);
        return `<span data-gr-rating-slot="${cid}" class="${inner ? 'contents' : 'hidden'}">${inner}</span>`;
    }

    async function _hydrateMissingGoodreadsRatings(items, token) {
        if (!Array.isArray(items) || !items.length) return;
        if (Date.now() < state.ratingRateLimitedUntil) return;
        const missing = [];
        const seen = new Set();
        for (const it of items) {
            if (!it) continue;
            const cid = Number(it.id);
            if (!Number.isInteger(cid) || cid <= 0 || seen.has(cid)) continue;
            if (it.goodreads_rating != null && Number(it.goodreads_rating) > 0) continue;
            if (it.goodreads_rating_checked) continue;
            if (state.ratingInFlight.has(cid)) continue;
            seen.add(cid);
            missing.push(cid);
        }
        if (!missing.length) return;

        for (let i = 0; i < missing.length; i += 10) {
            if (token !== state.ratingHydrationToken) return;
            if (Date.now() < state.ratingRateLimitedUntil) return;
            const chunk = missing.slice(i, i + 10);
            chunk.forEach(cid => state.ratingInFlight.add(cid));
            try {
                const res = await fetch('/api/discovery/goodreads-ratings', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ candidate_ids: chunk }),
                });
                if (!res.ok) {
                    if (res.status === 429) {
                        state.ratingRateLimitedUntil = Date.now() + 5 * 60 * 1000;
                        return;
                    }
                    continue;
                }
                const data = await res.json().catch(() => ({}));
                if (token !== state.ratingHydrationToken) return;
                const ratingsMap = (data && data.ratings && typeof data.ratings === 'object') ? data.ratings : {};
                Object.keys(ratingsMap).forEach(key => {
                    const cidNum = Number(key);
                    if (!Number.isInteger(cidNum) || cidNum <= 0) return;
                    const info = ratingsMap[key];
                    if (!info || typeof info !== 'object') return;
                    const idx = state.items.findIndex(x => Number(x.id) === cidNum);
                    if (idx !== -1) {
                        state.items[idx] = {
                            ...state.items[idx],
                            goodreads_rating: info.goodreads_rating,
                            goodreads_ratings_count: info.goodreads_ratings_count,
                            goodreads_id: info.goodreads_id || state.items[idx].goodreads_id,
                            goodreads_url: info.goodreads_url || state.items[idx].goodreads_url,
                            goodreads_rating_checked: !!info.goodreads_rating_checked,
                        };
                    }
                    const slot = document.querySelector(`[data-gr-rating-slot="${String(cidNum)}"]`);
                    if (!slot) return;
                    const inner = _renderGoodreadsRatingInner(info);
                    if (inner) {
                        slot.innerHTML = inner;
                        slot.className = 'contents';
                    }
                });
                if (data && data.rate_limited) {
                    state.ratingRateLimitedUntil = Date.now() + 5 * 60 * 1000;
                    return;
                }
            } catch (_) {
                // Silent background hydration failure
            } finally {
                chunk.forEach(cid => state.ratingInFlight.delete(cid));
            }
        }
    }

    function _syncLanguageFilterDropdown(huntOverride = null) {
        const sel = document.getElementById('discovery-filter-lang');
        if (!sel) return false;
        let langs = (Array.isArray(state.preferredLanguages) && state.preferredLanguages.length)
            ? state.preferredLanguages
            : ['da', 'en'];
        let defaultLabel = `Mine sprog (${langs.map(l => String(l).toUpperCase()).join(', ')})`;

        if (state.activeMode === 'tbr') {
            defaultLabel = 'Alle i TBR';
        } else if (state.activeMode === 'hunt') {
            const activeHunt = huntOverride
                || state.hunts.find(h => Number(h.id) === Number(state.activeHuntId));
            if (activeHunt && Array.isArray(activeHunt.languages) && activeHunt.languages.length) {
                langs = activeHunt.languages;
            }
            defaultLabel = `Jagtens sprog (${langs.map(l => String(l).toUpperCase()).join(', ')})`;
        }

        const prevVal = sel.value || '';
        sel.innerHTML = '';
        const optAll = document.createElement('option');
        optAll.value = '';
        optAll.textContent = defaultLabel;
        sel.appendChild(optAll);
        const hasIndividualOptions = langs.length > 1 || state.activeMode === 'tbr';
        if (hasIndividualOptions) {
            langs.forEach(code => {
                const opt = document.createElement('option');
                opt.value = code;
                opt.textContent = LANG_LABELS[code] || String(code).toUpperCase();
                sel.appendChild(opt);
            });
        }
        const nextVal = (hasIndividualOptions && langs.includes(prevVal)) ? prevVal : '';
        sel.value = nextVal;
        return prevVal !== nextVal;
    }

    function _updateAutoFetchBadge() {
        const btn = document.getElementById('discovery-autofetch-badge');
        if (!btn) return;
        const enabled = !!state.autoFetchEnabled;
        const minScore = Math.round(Number(state.autoFetchMinScore || 85));
        if (enabled) {
            btn.className = 'text-[11px] bg-[#D4A359]/15 text-[#D4A359] border border-[#D4A359]/40 px-2.5 py-0.5 rounded-full font-medium cursor-pointer tap-feedback';
            btn.textContent = '⚡ Auto-hent: Til';
            btn.setAttribute('data-tip', `Auto-hent er aktiv (score ≥ ${minScore}). Klik for at slå fra.`);
        } else {
            btn.className = 'text-[11px] bg-[#1A1815] text-[#9E978D] border border-[#2C2823] px-2.5 py-0.5 rounded-full font-medium cursor-pointer tap-feedback';
            btn.textContent = 'Auto-hent: Fra';
            btn.setAttribute('data-tip', 'Auto-hent er slået fra. Klik for automatisk at hente top-matches efter Opdag/Jagt.');
        }
    }

    function _setBanner(msg, tone = 'info') {
        const el = document.getElementById('discovery-status-banner');
        if (!el) return;
        if (!msg) {
            el.classList.add('hidden');
            el.textContent = '';
            return;
        }
        const styles = {
            info: 'bg-[#1A1815] border-[#2C2823] text-[#EFECE6]',
            ok: 'bg-[#6BA384]/15 border-[#6BA384]/35 text-[#8DC3A5]',
            warn: 'bg-[#D4A359]/15 border-[#D4A359]/35 text-[#D4A359]',
            err: 'bg-red-500/10 border-red-500/30 text-red-300',
        };
        el.className = `text-xs px-3.5 py-2.5 rounded-xl border ${styles[tone] || styles.info}`;
        el.textContent = msg;
    }

    function _updatePillStyles() {
        document.querySelectorAll('.discovery-pill').forEach(btn => {
            const target = btn.getAttribute('data-feed-pill');
            const huntId = btn.getAttribute('data-hunt-id');
            const isActive =
                (state.activeMode === 'for_you' && target === 'for_you') ||
                (state.activeMode === 'tbr' && target === 'tbr') ||
                (state.activeMode === 'hunt' && huntId && Number(huntId) === Number(state.activeHuntId));
            if (isActive) {
                btn.className = 'discovery-pill px-3.5 py-1.5 rounded-full text-xs font-medium border border-[#D4A359]/60 bg-[#D4A359]/15 text-[#D4A359] whitespace-nowrap cursor-pointer tap-feedback';
            } else {
                btn.className = 'discovery-pill px-3.5 py-1.5 rounded-full text-xs font-medium border border-[#2C2823] bg-[#1A1815] text-[#CFC9BF] whitespace-nowrap cursor-pointer tap-feedback';
            }
        });
        const runBtn = document.getElementById('discovery-run-btn');
        if (runBtn) {
            if (state.activeMode === 'hunt') {
                runBtn.textContent = '↻ Kør aktiv jagt';
                runBtn.removeAttribute('title');
                runBtn.setAttribute('data-tip', 'Søger nye kandidater til den aktive bog-jagt og scorer dem på både emne-match (koncept-score ≥ 60) og din smagsprofil. Kører i baggrundskøen.');
            } else if (state.activeMode === 'tbr') {
                runBtn.textContent = '✨ Rangér min TBR';
                runBtn.removeAttribute('title');
                runBtn.setAttribute('data-tip', 'Profilerer og rangerer dine ulæste Want-to-Read-bøger i batches á 10 ud fra din smagsprofil, så du ser hvilken TBR-bog der passer bedst lige nu. Kører i baggrundskøen.');
            } else {
                runBtn.textContent = '✨ Find nye bøger';
                runBtn.removeAttribute('title');
                runBtn.setAttribute('data-tip', 'Finder op til 30 bogkandidater (beslægtede bøger + verificerede AI-wildcards), opbygger bogprofiler og rangerer dem blindt i 3×10 batches ud fra din smagsprofil. Kører i baggrundskøen.');
            }
        }
    }

    async function loadHunts() {
        const container = document.getElementById('discovery-hunt-pills');
        if (!container) return;
        try {
            const res = await fetch('/api/discovery/hunts');
            if (!res.ok) return;
            const data = await res.json();
            state.hunts = Array.isArray(data.hunts) ? data.hunts : [];
            container.innerHTML = state.hunts.map(h => {
                const cnt = Number(h.match_count || 0);
                return `<button type="button" data-hunt-id="${escapeHtml(h.id)}"
                    data-tip="${escapeHtml(h.description || 'Stående bog-jagt — klik for at se matches')}"
                    class="discovery-pill px-3.5 py-1.5 rounded-full text-xs font-medium border border-[#2C2823] bg-[#1A1815] text-[#CFC9BF] whitespace-nowrap cursor-pointer tap-feedback">
                    🎯 ${escapeHtml(h.name)}${cnt > 0 ? ` <span class="ml-1 font-mono text-[10px] opacity-80">(${cnt})</span>` : ''}
                </button>`;
            }).join('');
            container.querySelectorAll('button[data-hunt-id]').forEach(btn => {
                btn.addEventListener('click', () => {
                    state.activeMode = 'hunt';
                    state.activeHuntId = Number(btn.getAttribute('data-hunt-id'));
                    if (typeof window.switchSubTab === 'function') window.switchSubTab('discovery', 'feeds', false);
                    _updatePillStyles();
                    _syncLanguageFilterDropdown();
                    loadActiveFeed();
                });
            });
            _updatePillStyles();
        } catch (err) {
            console.error('Kunne ikke hente bog-jagter:', err);
        }
    }

    window._refreshDiscoveryPillStyles = _updatePillStyles;

    function _renderHuntInfo(hunt) {
        const box = document.getElementById('discovery-hunt-info');
        if (!box) return;
        if (!hunt || state.activeMode !== 'hunt') {
            box.classList.add('hidden');
            return;
        }
        box.classList.remove('hidden');
        document.getElementById('discovery-hunt-title').textContent = hunt.name || '';
        document.getElementById('discovery-hunt-desc').textContent = hunt.description || '';
        document.getElementById('discovery-hunt-count-badge').textContent = `${hunt.match_count || 0} matches`;
        const metaParts = [];
        if (Array.isArray(hunt.seed_authors) && hunt.seed_authors.length) {
            metaParts.push(`Forfattere: ${hunt.seed_authors.join(', ')}`);
        }
        if (Array.isArray(hunt.seed_shelves) && hunt.seed_shelves.length) {
            metaParts.push(`Hylder: ${hunt.seed_shelves.join(', ')}`);
        }
        if (Array.isArray(hunt.languages) && hunt.languages.length) {
            metaParts.push(`Sprog: ${hunt.languages.join(', ')}`);
        }
        document.getElementById('discovery-hunt-meta').textContent = metaParts.join(' · ');
    }

    function _renderCards(items, isHunt = false) {
        const grid = document.getElementById('discovery-cards-grid');
        const countEl = document.getElementById('discovery-feed-count');
        if (!grid) return;
        if (countEl) countEl.textContent = `${items.length} bøger`;

        if (!items.length) {
            grid.innerHTML = `<div class="md:col-span-2 surface-card rounded-2xl p-8 text-center text-xs text-[#9E978D] space-y-2">
                <div class="text-2xl">📚</div>
                <div class="font-semibold text-[#EFECE6]">${isHunt ? 'Ingen matches for denne jagt endnu.' : 'Ingen anbefalinger klar endnu.'}</div>
                <div>Tryk <strong>Opdatér læsedata</strong> og derefter <strong>${isHunt ? 'Kør jagt' : 'Find nye bøger'}</strong> for at bygge et nyt feed.</div>
            </div>`;
            return;
        }

        grid.innerHTML = items.map(item => {
            const rawCoverUrl = safeHttpUrl(item.cover_url || '');
            let coverUrl = '';
            if (rawCoverUrl || item.isbn13) {
                const cp = new URLSearchParams();
                if (rawCoverUrl) cp.set('url', rawCoverUrl);
                if (item.isbn13) cp.set('isbn', item.isbn13);
                if (item.title) cp.set('title', item.title);
                if (item.author) cp.set('author', item.author);
                coverUrl = `/api/v1/store/book-cover?${cp.toString()}`;
            }
            const score = Math.round(Number(isHunt ? (item.combined_score ?? item.rerank_score ?? 0) : (item.rerank_score ?? 0)));
            const scoreCls = score >= 80
                ? 'bg-[#6BA384]/15 text-[#8DC3A5] border-[#6BA384]/35'
                : score >= 65
                    ? 'bg-[#D4A359]/15 text-[#D4A359] border-[#D4A359]/35'
                    : 'bg-[#221F1B] text-[#CFC9BF] border-[#2C2823]';

            const metaBits = [];
            if (item.pages) metaBits.push(`${escapeHtml(item.pages)} s.`);
            if (item.pub_year) metaBits.push(escapeHtml(item.pub_year));
            if (item.language) metaBits.push(escapeHtml(String(item.language).toUpperCase()));

            const reasonHtml = isHunt
                ? `<div class="space-y-1 text-[11px]">
                    ${item.evidence_summary ? `<p class="text-[#E0AA84]"><strong>Jagt:</strong> ${escapeHtml(item.evidence_summary)}</p>` : ''}
                    ${item.taste_match_reason ? `<p class="text-[#CFC9BF]"><strong>Smag:</strong> ${escapeHtml(item.taste_match_reason)}</p>` : ''}
                    <div class="text-[10px] font-mono text-[#9E978D]">Koncept: ${Math.round(Number(item.concept_score || 0))} · Smag: ${Math.round(Number(item.taste_score || 0))}</div>
                   </div>`
                : `<p class="text-[11px] text-[#CFC9BF] leading-relaxed">${escapeHtml(item.match_reason || '')}</p>`;

            const wtrDisabled = item.in_want_to_read ? 'disabled' : '';
            const wtrLabel = item.in_want_to_read ? '✓ På Want-to-Read' : '+ Want-to-Read';
            const searchQuery = `${item.title || ''} ${item.author || ''}`.trim();

            const prof = item.profile && typeof item.profile === 'object' ? item.profile : null;
            const profileHtml = prof
                ? `<details class="pt-1 text-[10px] text-[#9E978D]">
                    <summary class="cursor-pointer text-[#9E978D] select-none">Vis bogprofil</summary>
                    <div class="mt-1.5 space-y-1 hairline-box rounded-lg p-2.5">
                        ${prof.prose_style ? `<div><strong class="text-[#EFECE6]">Stil:</strong> ${escapeHtml(prof.prose_style)}</div>` : ''}
                        ${prof.pacing ? `<div><strong class="text-[#EFECE6]">Tempo:</strong> ${escapeHtml(prof.pacing)}</div>` : ''}
                        ${Array.isArray(prof.strengths) && prof.strengths.length ? `<div class="text-[#8DC3A5]"><strong>+</strong> ${escapeHtml(prof.strengths.join(' · '))}</div>` : ''}
                        ${Array.isArray(prof.common_criticisms) && prof.common_criticisms.length ? `<div class="text-[#E2A16F]"><strong>−</strong> ${escapeHtml(prof.common_criticisms.join(' · '))}</div>` : ''}
                    </div>
                   </details>`
                : '';

            return `<article data-candidate-card="${escapeHtml(item.id)}"
                class="surface-card surface-card-hover rounded-2xl p-4 sm:p-5 flex flex-col justify-between gap-3.5 transition-colors">
                <div class="flex gap-3.5 min-w-0">
                    ${coverUrl
                        ? `<img src="${escapeHtml(coverUrl)}" alt="" onerror="this.style.display='none'; if(this.nextElementSibling) this.nextElementSibling.classList.remove('hidden');" class="w-16 h-24 object-cover rounded-lg border border-[#2C2823] shrink-0"><div class="hidden w-16 h-24 rounded-lg border border-[#2C2823] bg-[#12110F] flex items-center justify-center text-[#504940] text-xl shrink-0">📖</div>`
                        : `<div class="w-16 h-24 rounded-lg border border-[#2C2823] bg-[#12110F] flex items-center justify-center text-[#504940] text-xl shrink-0">📖</div>`}
                    <div class="flex-1 min-w-0 space-y-1.5">
                        <div class="flex items-start justify-between gap-2">
                            <div class="min-w-0">
                                <h5 class="font-book-serif text-[16px] font-semibold text-[#EFECE6] leading-snug line-clamp-2">${escapeHtml(item.title || '')}</h5>
                                <div class="text-xs text-[#9E978D] truncate mt-0.5">${escapeHtml(item.author || 'Ukendt forfatter')}</div>
                            </div>
                            <span data-tip="${isHunt ? 'Samlet score (0–100): 45 % koncept-match + 55 % smags-match.' : 'AI-rerank score (0–100): Hvor godt bogen matcher din smagsprofil.'}"
                                class="px-2 py-0.5 rounded-full text-[11px] font-semibold border shrink-0 ${scoreCls}">${score}</span>
                        </div>
                        <div class="flex flex-wrap items-center gap-1.5 text-[10px] text-[#9E978D]">
                            ${_renderGoodreadsRatingSlot(item)}
                            ${metaBits.map(b => `<span class="px-1.5 py-0.5 bg-[#12110F] border border-[#2C2823] rounded">${b}</span>`).join('')}
                            ${item.is_wildcard_rescue ? '<span data-tip="Wildcard-redning: Et utraditionelt AI-forslag der slog batch-medianen og scorede mindst 70." class="px-1.5 py-0.5 bg-[#9C89C4]/15 text-[#C4B5E0] border border-[#9C89C4]/30 rounded font-medium">✨ Uden for boksen</span>' : ''}
                            ${item.in_archive
                                ? ((item.auto_fetch_status === 'downloaded' || item.auto_fetch_status === 'queued')
                                    ? '<span data-tip="Bogen blev automatisk hentet til dit lokale Ordpresse-bibliotek." class="px-1.5 py-0.5 bg-[#D4A359]/15 text-[#D4A359] border border-[#D4A359]/35 rounded font-medium">⚡ Auto-hentet</span>'
                                    : '<span data-tip="Bogen findes allerede i dit lokale Ordpresse-bibliotek." class="px-1.5 py-0.5 bg-[#6BA384]/15 text-[#8DC3A5] border border-[#6BA384]/30 rounded">I biblioteket</span>')
                                : (item.auto_fetch_status === 'queued'
                                    ? '<span data-tip="Bogen er sat i baggrundskø til automatisk download." class="px-1.5 py-0.5 bg-[#D4A359]/15 text-[#D4A359] border border-[#D4A359]/30 rounded font-medium">⚡ Auto-hent i kø</span>'
                                    : item.auto_fetch_status === 'not_found'
                                        ? '<span data-tip="Ikke fundet som strengt match på spejlene (14 dages cooldown før nyt forsøg)." class="px-1.5 py-0.5 bg-[#221F1B] text-[#9E978D] border border-[#2C2823] rounded">Ikke fundet automatisk</span>'
                                        : (item.auto_fetch_status === 'failed' || item.auto_fetch_status === 'error')
                                            ? '<span data-tip="Sidste auto-hent forsøg fejlede (prøves igen efter kort cooldown eller nulstil i Opsætning)." class="px-1.5 py-0.5 bg-[#C9875B]/15 text-[#E0AA84] border border-[#C9875B]/35 rounded">Auto-hent fejlede</span>'
                                            : '')}
                        </div>
                        ${reasonHtml}
                        ${profileHtml}
                    </div>
                </div>
                <div class="flex flex-wrap items-center gap-2 pt-2.5 border-t border-[#2C2823] text-[11px]">
                    <button type="button" data-disc-action="wtr" data-cid="${escapeHtml(item.id)}" ${wtrDisabled}
                        data-tip="${item.in_want_to_read ? 'Allerede på din Want-to-Read-liste.' : 'Tilføj bogen til Goodreads Want-to-Read og til Min TBR.'}"
                        class="px-2.5 py-1.5 rounded-lg border font-medium cursor-pointer tap-feedback ${item.in_want_to_read ? 'bg-[#221F1B] text-[#7D766D] border-[#2C2823] cursor-default' : 'bg-[#6BA384]/15 text-[#8DC3A5] border-[#6BA384]/35'}">
                        ${wtrLabel}
                    </button>
                    <button type="button" data-disc-action="search" data-query="${escapeHtml(searchQuery)}"
                        data-tip="Åbn Søg med titel og forfatter forudfyldt for at hente EPUB/PDF direkte."
                        class="px-2.5 py-1.5 bg-[#9C89C4]/15 text-[#C4B5E0] border border-[#9C89C4]/35 rounded-lg font-medium cursor-pointer tap-feedback">
                        Find og hent
                    </button>
                    <button type="button" data-disc-action="mark-read" data-cid="${escapeHtml(item.id)}"
                        data-title="${escapeHtml(item.title || '')}" data-author="${escapeHtml(item.author || '')}"
                        data-tip="Markér som allerede læst (valgfri bedømmelse og dato) — synker til Hardcover og Goodreads."
                        class="px-2.5 py-1.5 bg-[#221F1B] text-[#D4A359] border border-[#D4A359]/35 rounded-lg font-medium cursor-pointer tap-feedback">
                        ✓ Læst
                    </button>
                    <button type="button" data-disc-action="dismiss" data-cid="${escapeHtml(item.id)}"
                        data-tip="Fjern bogen og gem et negativt signal i din smagsprofil."
                        class="ml-auto px-2.5 py-1.5 bg-[#221F1B] text-[#9E978D] border border-[#2C2823] rounded-lg font-medium cursor-pointer tap-feedback">
                        Ikke mig
                    </button>
                </div>
            </article>`;
        }).join('');

        grid.querySelectorAll('button[data-disc-action]').forEach(btn => {
            btn.addEventListener('click', async () => {
                const action = btn.getAttribute('data-disc-action');
                const cid = btn.getAttribute('data-cid');
                if (action === 'search') {
                    const q = btn.getAttribute('data-query') || '';
                    if (typeof window.switchTab === 'function') window.switchTab('tab-search');
                    const input = document.getElementById('book-search-input');
                    if (input) input.value = q;
                    if (typeof window.runBookSearch === 'function') window.runBookSearch(q);
                } else if (action === 'wtr' && cid) {
                    btn.disabled = true;
                    btn.textContent = 'Gemmer...';
                    try {
                        const r = await fetch(`/api/discovery/candidates/${cid}/want-to-read`, { method: 'POST' });
                        const data = await r.json().catch(() => ({}));
                        if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
                        btn.textContent = '✓ På Want-to-Read';
                        let wtrMsg = data.detail || 'Gemt lokalt på Want-to-Read.';
                        if (!data.detail) {
                            if (data.hardcover_synced && data.goodreads_synced) {
                                wtrMsg = 'Tilføjet til både Hardcover og Goodreads Want-to-Read!';
                            } else if (data.hardcover_synced) {
                                wtrMsg = 'Tilføjet til Hardcover Want-to-Read!';
                            } else if (data.goodreads_synced) {
                                wtrMsg = 'Tilføjet til Goodreads Want-to-Read!';
                            }
                        }
                        _setBanner(wtrMsg, data.remote_synced ? 'ok' : 'warn');
                    } catch (err) {
                        btn.disabled = false;
                        btn.textContent = '+ Want-to-Read';
                        _setBanner(`Fejl ved Want-to-Read: ${err.message}`, 'err');
                    }
                } else if (action === 'mark-read' && cid) {
                    _openMarkReadModal(
                        cid,
                        btn.getAttribute('data-title') || '',
                        btn.getAttribute('data-author') || ''
                    );
                } else if (action === 'dismiss' && cid) {
                    try {
                        const r = await fetch(`/api/discovery/candidates/${cid}/dismiss`, { method: 'POST' });
                        if (r.ok) {
                            const card = grid.querySelector(`[data-candidate-card="${cid}"]`);
                            if (card) card.remove();
                            state.items = state.items.filter(x => Number(x.id) !== Number(cid));
                            if (countEl) countEl.textContent = `${state.items.length} bøger`;
                            if (state.activeMode === 'hunt' && state.activeHuntId) {
                                const badge = document.getElementById('discovery-hunt-count-badge');
                                if (badge) badge.textContent = `${state.items.length} matches`;
                                const hObj = state.hunts.find(h => Number(h.id) === Number(state.activeHuntId));
                                if (hObj && hObj.match_count > 0) {
                                    hObj.match_count = Math.max(0, hObj.match_count - 1);
                                    loadHunts();
                                }
                            }
                            _setBanner('Bog afvist og gemt som negativt signal i din smagsprofil.', 'info');
                        }
                    } catch (err) {
                        _setBanner(`Kunne ikke afvise bog: ${err.message}`, 'err');
                    }
                }
            });
        });

        const hydrationToken = ++state.ratingHydrationToken;
        _hydrateMissingGoodreadsRatings(items, hydrationToken);
    }

    async function loadActiveFeed(_didRetryAfterLangReset = false) {
        const lang = (document.getElementById('discovery-filter-lang') || {}).value || '';
        const maxPages = (document.getElementById('discovery-filter-max-pages') || {}).value || '';
        const params = new URLSearchParams();
        if (lang) params.set('language', lang);
        if (maxPages) params.set('max_pages', maxPages);

        if (state.activeMode === 'hunt' && state.activeHuntId) {
            try {
                const res = await fetch(`/api/discovery/hunts/${state.activeHuntId}/feed?${params.toString()}`);
                if (!res.ok) throw new Error(`HTTP ${res.status}`);
                const data = await res.json();
                state.items = data.items || [];
                if (Array.isArray(data.preferred_languages) && data.preferred_languages.length) {
                    state.preferredLanguages = data.preferred_languages;
                }
                const langReset = _syncLanguageFilterDropdown(data.hunt || null);
                if (langReset && !_didRetryAfterLangReset) {
                    return loadActiveFeed(true);
                }
                if (typeof data.auto_fetch_enabled === 'boolean') {
                    state.autoFetchEnabled = data.auto_fetch_enabled;
                }
                if (data.auto_fetch_min_score != null) {
                    state.autoFetchMinScore = Number(data.auto_fetch_min_score || 85);
                }
                _updateAutoFetchBadge();
                _renderHuntInfo(data.hunt);
                _renderCards(state.items, true);
            } catch (err) {
                _setBanner(`Kunne ikke indlæse jagt-feed: ${err.message}`, 'err');
            }
            return;
        }

        _renderHuntInfo(null);
        params.set('feed', state.activeMode);
        try {
            const res = await fetch(`/api/discovery/feed?${params.toString()}`);
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            const data = await res.json();
            state.items = data.items || [];
            if (Array.isArray(data.preferred_languages) && data.preferred_languages.length) {
                state.preferredLanguages = data.preferred_languages;
            }
            const langReset = _syncLanguageFilterDropdown();
            if (langReset && !_didRetryAfterLangReset) {
                return loadActiveFeed(true);
            }
            if (typeof data.auto_fetch_enabled === 'boolean') {
                state.autoFetchEnabled = data.auto_fetch_enabled;
            }
            if (data.auto_fetch_min_score != null) {
                state.autoFetchMinScore = Number(data.auto_fetch_min_score || 85);
            }
            _updateAutoFetchBadge();
            const badge = document.getElementById('discovery-mode-badge');
            if (badge) {
                badge.removeAttribute('title');
                if (data.llm_configured) {
                    badge.className = 'text-[11px] bg-[#6BA384]/15 text-[#8DC3A5] border border-[#6BA384]/35 px-2.5 py-0.5 rounded-full font-medium';
                    badge.textContent = 'AI aktiv';
                    badge.setAttribute('data-tip', 'LLM API-nøgle er konfigureret — Opdag genererer bogprofiler, smagsprofil, verificerede wildcards og kører blind 3×10 reranking.');
                } else {
                    badge.className = 'text-[11px] bg-[#D4A359]/15 text-[#D4A359] border border-[#D4A359]/35 px-2.5 py-0.5 rounded-full font-medium';
                    badge.textContent = 'Metadata-tilstand';
                    badge.setAttribute('data-tip', 'Ingen LLM API-nøgle aktiv — Opdag bruger kun OpenLibrary/Goodreads-metadata og simpel filtrering. Tilføj en nøgle under Opsætning → Integrationer & AI.');
                }
            }
            const onboarding = document.getElementById('discovery-onboarding-strip');
            const llmStep = document.getElementById('disc-step-llm-label');
            if (llmStep) {
                llmStep.textContent = data.llm_configured ? '1. ✓ AI-nøgle klar' : '1. AI-nøgle mangler';
            }
            if (onboarding) {
                if (state.items.length === 0 && !sessionStorage.getItem('disc_onboarding_dismissed')) {
                    onboarding.classList.remove('hidden');
                } else if (state.items.length > 0 && onboarding.dataset.manualOpen !== '1') {
                    onboarding.classList.add('hidden');
                }
            }
            _renderCards(state.items, false);
        } catch (err) {
            _setBanner(`Kunne ikke indlæse feed: ${err.message}`, 'err');
        }
    }

    async function _pollUntilDiscoveryDone(targetJobId = null) {
        const myToken = ++state.pollToken;
        window._discoveryOwnPollingActive = true;
        try {
            for (let i = 0; i < 150; i++) { // up to 5 min
                await new Promise(r => setTimeout(r, 2000));
                if (myToken !== state.pollToken) return;
                if (typeof pollBookJobs === 'function') pollBookJobs();
                try {
                    const res = await fetch('/api/discovery/jobs');
                    if (!res.ok) break;
                    const data = await res.json();
                    const jobs = Array.isArray(data.jobs) ? data.jobs : [];
                    const target = targetJobId
                        ? jobs.find(j => j.id === targetJobId)
                        : jobs[0];
                    if (target && target.status === 'running' && target.stage) {
                        _setBanner(`Arbejder: ${target.stage}`, 'info');
                    }
                    if ((data.active_count || 0) === 0 || (target && (target.status === 'done' || target.status === 'failed'))) {
                        await loadHunts();
                        await loadActiveFeed();
                        await loadDiscoveryTasteSection();
                        await loadAutoFetchHistory();
                        if (target && target.status === 'failed') {
                            _setBanner(`Opdag-kørsel fejlede: ${target.error || target.stage || 'ukendt fejl'}`, 'err');
                        } else if (target && target.result_meta && target.result_meta.status === 'rate_limited') {
                            _setBanner(target.stage || 'LLM-kvote overskredet (HTTP 429) — skift model eller prøv senere.', 'warn');
                        } else if (target && target.result_meta && target.result_meta.status === 'partial_error') {
                            _setBanner('Midlertidig LLM-fejl — eksisterende anbefalinger er bevaret.', 'warn');
                        } else {
                            const afQueued = Number((target && target.result_meta && target.result_meta.auto_fetch && target.result_meta.auto_fetch.queued) || 0);
                            if (afQueued > 0) {
                                if (typeof pollBookJobs === 'function') pollBookJobs(true);
                                _setBanner(target && target.stage ? target.stage : `Opdag-kørsel færdig — ${afQueued} sat i auto-hent!`, 'ok');
                            } else {
                                _setBanner(target && target.stage ? target.stage : 'Opdag-kørsel færdig — feedet er opdateret!', 'ok');
                            }
                        }
                        return;
                    }
                } catch (_) {
                    break;
                }
            }
            if (myToken === state.pollToken) {
                _setBanner('Opdag-kørslen kører stadig i baggrundskøen — opdatér siden senere for at se resultatet.', 'warn');
            }
        } finally {
            if (myToken === state.pollToken) {
                window._discoveryOwnPollingActive = false;
            }
        }
    }

    function _removeCandidateCard(cid) {
        const grid = document.getElementById('discovery-cards-grid');
        const countEl = document.getElementById('discovery-feed-count');
        if (grid) {
            const card = grid.querySelector(`[data-candidate-card="${cid}"]`);
            if (card) card.remove();
        }
        state.items = state.items.filter(x => Number(x.id) !== Number(cid));
        if (countEl) countEl.textContent = `${state.items.length} bøger`;
        if (state.activeMode === 'hunt' && state.activeHuntId) {
            const badge = document.getElementById('discovery-hunt-count-badge');
            if (badge) badge.textContent = `${state.items.length} matches`;
            const hObj = state.hunts.find(h => Number(h.id) === Number(state.activeHuntId));
            if (hObj && hObj.match_count > 0) {
                hObj.match_count = Math.max(0, hObj.match_count - 1);
                loadHunts();
            }
        }
    }

    function _syncMarkReadModalStyles() {
        document.querySelectorAll('.mark-read-rating-btn').forEach(btn => {
            const raw = btn.getAttribute('data-read-rating');
            const val = raw ? Number(raw) : null;
            const active = val === state.markReadRating;
            btn.className = `mark-read-rating-btn ${val ? 'px-2.5' : 'px-3'} py-1.5 rounded-lg border text-xs font-medium cursor-pointer tap-feedback ${
                active ? 'bg-[#D4A359] text-[#14110C] border-[#D4A359]' : 'bg-[#221F1B] text-[#EFECE6] border-[#2C2823]'
            }`;
        });
        document.querySelectorAll('.mark-read-date-btn').forEach(btn => {
            const mode = btn.getAttribute('data-read-date-mode');
            const active = mode === state.markReadDateMode;
            btn.className = `mark-read-date-btn px-3 py-1.5 rounded-lg border text-xs font-medium cursor-pointer tap-feedback ${
                active ? 'bg-[#D4A359] text-[#14110C] border-[#D4A359]' : 'bg-[#221F1B] text-[#EFECE6] border-[#2C2823]'
            }`;
        });
        const ymBox = document.getElementById('mark-read-year-month-fields');
        const drBox = document.getElementById('mark-read-date-range-fields');
        const hintEl = document.getElementById('mark-read-unknown-hint');
        if (ymBox) ymBox.classList.toggle('hidden', state.markReadDateMode !== 'year_month');
        if (drBox) drBox.classList.toggle('hidden', state.markReadDateMode !== 'date_range');
        if (hintEl) hintEl.classList.toggle('hidden', state.markReadDateMode !== 'unknown');
    }

    function _setMarkReadStatus(msg, tone = 'muted') {
        const stEl = document.getElementById('mark-read-status');
        if (!stEl) return;
        const tones = {
            muted: 'text-[11px] text-[#9E978D]',
            warn: 'text-[11px] text-[#D4A359]',
            err: 'text-[11px] text-red-400',
        };
        stEl.className = tones[tone] || tones.muted;
        stEl.textContent = msg || '';
    }

    function _localTodayIso() {
        try {
            const formatted = new Date().toLocaleDateString('sv-SE');
            if (/^\d{4}-\d{2}-\d{2}$/.test(formatted)) return formatted;
        } catch (_) {}
        return new Date().toISOString().slice(0, 10);
    }

    function _openMarkReadModal(cid, title, author) {
        const modal = document.getElementById('discovery-mark-read-modal');
        if (!modal) return;
        state.markReadRating = null;
        state.markReadDateMode = 'unknown';
        const cidEl = document.getElementById('mark-read-candidate-id');
        if (cidEl) cidEl.value = String(cid);
        const metaEl = document.getElementById('mark-read-book-meta');
        if (metaEl) metaEl.textContent = author ? `${title} — ${author}` : title;
        const yearEl = document.getElementById('mark-read-year');
        if (yearEl) yearEl.value = String(new Date().getFullYear());
        const monthEl = document.getElementById('mark-read-month');
        if (monthEl) monthEl.value = '';
        const finEl = document.getElementById('mark-read-finished-at');
        if (finEl) finEl.value = _localTodayIso();
        const startEl = document.getElementById('mark-read-started-at');
        if (startEl) startEl.value = '';
        _setMarkReadStatus('', 'muted');
        _syncMarkReadModalStyles();
        modal.classList.remove('hidden');
    }

    function _closeMarkReadModal() {
        const modal = document.getElementById('discovery-mark-read-modal');
        if (modal) modal.classList.add('hidden');
    }

    function _openHuntModal(hunt = null) {
        const modal = document.getElementById('discovery-hunt-modal');
        if (!modal) return;
        document.getElementById('discovery-hunt-modal-title').textContent = hunt ? 'Redigér bog-jagt' : 'Ny bog-jagt';
        document.getElementById('hunt-form-id').value = hunt ? String(hunt.id) : '';
        document.getElementById('hunt-form-name').value = hunt ? (hunt.name || '') : '';
        document.getElementById('hunt-form-description').value = hunt ? (hunt.description || '') : '';
        document.getElementById('hunt-form-authors').value = hunt ? (hunt.seed_authors || []).join(', ') : '';
        document.getElementById('hunt-form-shelves').value = hunt ? (hunt.seed_shelves || []).join(', ') : '';
        const defaultLangs = (Array.isArray(state.preferredLanguages) && state.preferredLanguages.length)
            ? state.preferredLanguages
            : ['da', 'en'];
        document.getElementById('hunt-form-languages').value = hunt
            ? (hunt.languages || defaultLangs).join(', ')
            : defaultLangs.join(', ');
        modal.classList.remove('hidden');
    }

    function _closeHuntModal() {
        const modal = document.getElementById('discovery-hunt-modal');
        if (modal) modal.classList.add('hidden');
    }

    function _parseCsv(val) {
        return String(val || '').split(',').map(s => s.trim()).filter(Boolean);
    }

    // -----------------------------------------------------------------
    // Admin Smagsprofil & A/B Calibration
    // -----------------------------------------------------------------

    function _extractApiError(data, status) {
        if (data && typeof data.detail === 'string' && data.detail.trim()) {
            return data.detail.trim();
        }
        if (data && Array.isArray(data.detail) && data.detail.length) {
            return data.detail.map(d => (d && d.msg) ? d.msg : JSON.stringify(d)).join('; ');
        }
        return `HTTP ${status}`;
    }

    function _formatTasteRecomputeStatus(rr, fallbackOk = 'Gemt!') {
        if (!rr || !rr.status) return fallbackOk;
        if (rr.status === 'rate_limited') {
            return '⚠️ LLM-kvote overskredet (HTTP 429) — skift model eller prøv senere.';
        }
        if (rr.status === 'error') {
            return `Fejl ved genberegning: ${rr.error || 'ukendt'}`;
        }
        if (rr.status === 'not_configured') {
            return 'Gemt (tilføj LLM-nøgle for genberegning).';
        }
        if (rr.status === 'completed') {
            return '✅ Smagsprofil opdateret!';
        }
        return rr.status;
    }

    function _renderTasteState(data) {
        const countsEl = document.getElementById('disc-signal-counts');
        const summaryEl = document.getElementById('disc-taste-core-summary');
        const listEl = document.getElementById('disc-hypotheses-list');
        const decayEl = document.getElementById('disc-time-decay-toggle');
        if (decayEl) decayEl.checked = !!data.enable_time_decay_beta;

        const c = data.signal_counts || {};
        if (countsEl) {
            countsEl.innerHTML = [
                `<span data-tip="Goodreads 5★-bøger (vægt 2.0) — fungerer altid som permanent kerne-anker i din smagsprofil." class="px-2.5 py-0.5 rounded-full bg-[#D4A359]/15 text-[#D4A359] border border-[#D4A359]/30 text-[11px] font-medium">5★ Favoritter: ${c.favorite || 0}</span>`,
                `<span data-tip="Goodreads 4★-bøger (vægt 1.0) — stærke positive smagssignaler." class="px-2.5 py-0.5 rounded-full bg-[#6BA384]/15 text-[#8DC3A5] border border-[#6BA384]/30 text-[11px] font-medium">4★ Likes: ${c.like || 0}</span>`,
                `<span data-tip="Goodreads 1–2★-bøger og bøger du har afvist i Opdag — bruges til at opdage dealbreakers." class="px-2.5 py-0.5 rounded-full bg-red-500/15 text-red-300 border border-red-500/30 text-[11px] font-medium">Dislikes: ${c.dislike || 0}</span>`,
                `<span data-tip="Bøger stoppet ved 15–35 % uden fremgang i ≥ 60 dage (kan tilsidesættes nedenfor)." class="px-2.5 py-0.5 rounded-full bg-[#C9875B]/15 text-[#E0AA84] border border-[#C9875B]/30 text-[11px] font-medium">DNF: ${c.dnf || 0}</span>`,
                `<span data-tip="Antal gemte svar fra 'Kalibrér med A/B'." class="px-2.5 py-0.5 rounded-full bg-[#9C89C4]/15 text-[#C4B5E0] border border-[#9C89C4]/30 text-[11px] font-medium">A/B-svar: ${c.calibration || 0}</span>`,
            ].join('');
        }

        const summary = data.summary;
        if (summaryEl) {
            summaryEl.textContent = (summary && summary.core_summary)
                ? summary.core_summary
                : 'Endnu ingen syntetiseret smagsprofil. Synk signaler fra Goodreads og tryk "Genberegn smagsprofil".';
        }

        if (!listEl) return;
        const hyps = (summary && Array.isArray(summary.hypotheses)) ? summary.hypotheses : [];
        if (!hyps.length) {
            listEl.innerHTML = '<div class="text-[#7D766D] italic">Ingen hypoteser endnu.</div>';
            return;
        }
        listEl.innerHTML = hyps.map(h => {
            const polCls = h.polarity === 'like'
                ? 'bg-[#6BA384]/15 text-[#8DC3A5] border-[#6BA384]/30'
                : h.polarity === 'dislike'
                    ? 'bg-red-500/15 text-red-300 border-red-500/30'
                    : 'bg-[#6E9BC0]/15 text-[#9AC0DE] border-[#6E9BC0]/30';
            const statusTxt = h.status === 'confirmed' ? 'Bekræftet' : (h.status === 'rejected' ? 'Afvist' : 'Udledt');
            return `<div class="hairline-box rounded-xl px-3.5 py-3 space-y-2.5">
                <div class="text-[13px] text-[#EFECE6] leading-relaxed break-words ${h.status === 'rejected' ? 'line-through opacity-60' : ''}">${escapeHtml(h.statement)}</div>
                <div class="flex flex-wrap items-center justify-between gap-2 pt-2 border-t border-[#2C2823]/60">
                    <div class="flex items-center gap-1.5 text-[10px]">
                        <span class="px-1.5 py-0.5 rounded border ${polCls}">${escapeHtml(h.polarity)}</span>
                        <span class="text-[#9E978D]">${escapeHtml(statusTxt)}</span>
                    </div>
                    <div class="flex items-center gap-1.5 shrink-0">
                        <button type="button" data-hyp-action="confirm" data-hid="${escapeHtml(h.id)}" data-tip="Bekræft" aria-label="Bekræft hypotese"
                            class="min-w-[36px] min-h-[36px] inline-flex items-center justify-center bg-[#221F1B] border border-[#2C2823] text-[#8DC3A5] rounded-lg cursor-pointer">✓</button>
                        <button type="button" data-hyp-action="reject" data-hid="${escapeHtml(h.id)}" data-tip="Afvis" aria-label="Afvis hypotese"
                            class="min-w-[36px] min-h-[36px] inline-flex items-center justify-center bg-[#221F1B] border border-[#2C2823] text-red-300 rounded-lg cursor-pointer">✕</button>
                        <button type="button" data-hyp-action="edit" data-hid="${escapeHtml(h.id)}" data-stmt="${escapeHtml(h.statement)}" data-tip="Redigér" aria-label="Redigér hypotese"
                            class="min-w-[36px] min-h-[36px] inline-flex items-center justify-center bg-[#221F1B] border border-[#2C2823] text-[#D4A359] rounded-lg cursor-pointer">✎</button>
                        <button type="button" data-hyp-action="delete" data-hid="${escapeHtml(h.id)}" data-tip="Slet" aria-label="Slet hypotese"
                            class="min-w-[36px] min-h-[36px] inline-flex items-center justify-center bg-[#221F1B] border border-[#2C2823] text-[#9E978D] rounded-lg cursor-pointer">🗑</button>
                    </div>
                </div>
            </div>`;
        }).join('');

        listEl.querySelectorAll('button[data-hyp-action]').forEach(btn => {
            btn.addEventListener('click', async () => {
                const action = btn.getAttribute('data-hyp-action');
                const id = btn.getAttribute('data-hid');
                let statement = null;
                if (action === 'edit') {
                    statement = window.prompt('Redigér hypotese:', btn.getAttribute('data-stmt') || '');
                    if (!statement || !statement.trim()) return;
                } else if (action === 'delete' && !window.confirm('Vil du slette denne hypotese?')) {
                    return;
                }
                const statusEl = document.getElementById('disc-taste-status');
                if (statusEl) statusEl.textContent = 'Opdaterer...';
                try {
                    const r = await fetch('/api/discovery/taste-summary', {
                        method: 'PATCH',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ hypothesis: { id, action, statement } }),
                    });
                    const updated = await r.json().catch(() => ({}));
                    if (!r.ok) throw new Error(updated.detail || `HTTP ${r.status}`);
                    _renderTasteState(updated);
                    const rr = updated.recompute_result;
                    if (statusEl) {
                        statusEl.textContent = _formatTasteRecomputeStatus(rr, 'Gemt!');
                    }
                } catch (err) {
                    if (statusEl) statusEl.textContent = `Fejl: ${err.message}`;
                }
            });
        });
    }

    async function loadDnfSignalsAdmin() {
        const listEl = document.getElementById('disc-dnf-list');
        if (!listEl) return;
        try {
            const res = await fetch('/api/discovery/signals?signal_type=dnf');
            if (!res.ok) return;
            const data = await res.json();
            const items = Array.isArray(data.signals) ? data.signals : [];
            if (!items.length) {
                listEl.innerHTML = '<div class="text-[#7D766D] italic">Ingen implicitte DNF-signaler registreret endnu.</div>';
                return;
            }
            listEl.innerHTML = items.map(s => {
                const overridden = !!s.dnf_overridden;
                return `<div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2.5 sm:gap-3 hairline-box rounded-xl px-3.5 py-2.5">
                    <div class="min-w-0">
                        <div class="font-medium text-[#EFECE6] break-words ${overridden ? 'line-through opacity-60' : ''}">${escapeHtml(s.title)}</div>
                        <div class="text-[10px] text-[#9E978D]">${escapeHtml(s.author || '')} · Stoppet ved ${Math.round(Number(s.progress_pct || 0))} % · ${escapeHtml(s.signal_date || '')}</div>
                    </div>
                    <button type="button" data-dnf-key="${escapeHtml(s.signal_key)}" data-dnf-override="${overridden ? '0' : '1'}"
                        data-tip="${overridden ? 'Aktivér igen som negativt DNF-signal i smagsprofilen.' : 'Ignorér dette DNF-signal (f.eks. hvis du blot holder en læsepause).'}"
                        class="self-start sm:self-auto px-2.5 py-1 rounded-lg border text-[11px] font-medium cursor-pointer shrink-0 ${overridden ? 'bg-[#221F1B] text-[#CFC9BF] border-[#2C2823]' : 'bg-[#C9875B]/15 text-[#E0AA84] border-[#C9875B]/35'}">
                        ${overridden ? 'Gendan DNF' : 'Tilsidesæt'}
                    </button>
                </div>`;
            }).join('');
            listEl.querySelectorAll('button[data-dnf-key]').forEach(btn => {
                btn.addEventListener('click', async () => {
                    const key = btn.getAttribute('data-dnf-key');
                    const nextVal = btn.getAttribute('data-dnf-override') === '1';
                    const statusEl = document.getElementById('disc-taste-status');
                    try {
                        const r = await fetch('/api/discovery/signals', {
                            method: 'PATCH',
                            headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({ signal_key: key, dnf_overridden: nextVal }),
                        });
                        const data = await r.json().catch(() => ({}));
                        if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
                        await loadAdminDiscoverySection();
                    } catch (err) {
                        if (statusEl) statusEl.textContent = `Kunne ikke opdatere DNF-signal: ${err.message}`;
                    }
                });
            });
        } catch (err) {
            console.error('Kunne ikke hente DNF-signaler:', err);
        }
    }

    async function loadDiscoveryConfigSection() {
        const baseEl = document.getElementById('disc-llm-base-url');
        if (!baseEl) return;
        try {
            const cfgRes = await fetch('/api/discovery/config');
            if (!cfgRes.ok) return;
            const cfg = await cfgRes.json();
            baseEl.value = cfg.llm_api_base_url || 'https://api.openai.com/v1';
            const modelEl = document.getElementById('disc-llm-model');
            if (modelEl) modelEl.value = cfg.llm_model || 'gpt-4o-mini';
            const llmHintEl = document.getElementById('disc-llm-key-hint');
            if (llmHintEl) {
                llmHintEl.textContent = cfg.llm_key_source === 'disabled'
                    ? 'Deaktiveret (metadata-tilstand — gem ny nøgle for at aktivere)'
                    : cfg.llm_key_source === 'env'
                        ? `Fra miljøvariabel: ${cfg.llm_api_key_masked || 'konfigureret'}`
                        : (cfg.llm_api_key_masked ? `Gemt nøgle: ${cfg.llm_api_key_masked}` : 'Ingen nøgle gemt');
            }
            const hcHintEl = document.getElementById('disc-hc-key-hint');
            if (hcHintEl) {
                hcHintEl.textContent = cfg.hardcover_token_source === 'disabled'
                    ? 'Deaktiveret (ryddet — gem ny token for at aktivere)'
                    : cfg.hardcover_token_source === 'env'
                        ? `Fra miljøvariabel: ${cfg.hardcover_token_masked || 'konfigureret'}`
                        : (cfg.hardcover_token_masked ? `Gemt token: ${cfg.hardcover_token_masked}` : 'Ikke konfigureret');
            }
            const baEl = document.getElementById('disc-blocked-authors');
            if (baEl) baEl.value = (cfg.blocked_authors || []).join(', ');
            const bgEl = document.getElementById('disc-blocked-genres');
            if (bgEl) bgEl.value = (cfg.blocked_genres || []).join(', ');
            state.preferredLanguages = (Array.isArray(cfg.preferred_languages) && cfg.preferred_languages.length)
                ? cfg.preferred_languages
                : ['da', 'en'];
            _syncLanguageFilterDropdown();
            const prefSet = new Set(state.preferredLanguages);
            document.querySelectorAll('.disc-pref-lang-cb').forEach(cb => {
                cb.checked = prefSet.has(cb.value);
            });
            state.autoFetchEnabled = !!cfg.auto_fetch_enabled;
            state.autoFetchMinScore = Number(cfg.auto_fetch_min_score || 85);
            _updateAutoFetchBadge();
            const afEnEl = document.getElementById('disc-autofetch-enabled');
            if (afEnEl) afEnEl.checked = state.autoFetchEnabled;
            const afScoreEl = document.getElementById('disc-autofetch-min-score');
            if (afScoreEl) afScoreEl.value = String(Math.round(state.autoFetchMinScore));
            const afMaxEl = document.getElementById('disc-autofetch-max-per-run');
            if (afMaxEl) afMaxEl.value = String(cfg.auto_fetch_max_per_run || 2);
            const afFmtEl = document.getElementById('disc-autofetch-format');
            if (afFmtEl) afFmtEl.value = cfg.auto_fetch_format || 'epub';
            const feeds = new Set(Array.isArray(cfg.auto_fetch_feeds) ? cfg.auto_fetch_feeds : ['for_you', 'tbr', 'hunt']);
            const fFy = document.getElementById('disc-autofetch-feed-for-you');
            if (fFy) fFy.checked = feeds.has('for_you');
            const fTbr = document.getElementById('disc-autofetch-feed-tbr');
            if (fTbr) fTbr.checked = feeds.has('tbr');
            const fHunt = document.getElementById('disc-autofetch-feed-hunt');
            if (fHunt) fHunt.checked = feeds.has('hunt');
        } catch (err) {
            console.error('Kunne ikke indlæse discovery-konfiguration:', err);
        }
    }

    async function loadDiscoveryTasteSection() {
        if (!document.getElementById('discovery-taste-admin-section')) return;
        try {
            const tasteRes = await fetch('/api/discovery/taste-summary');
            if (tasteRes.ok) {
                const tData = await tasteRes.json();
                _renderTasteState(tData);
                const sigStep = document.getElementById('disc-step-sig-label');
                const c = tData.signal_counts || {};
                const totalSigs = (c.favorite || 0) + (c.like || 0) + (c.dislike || 0) + (c.dnf || 0);
                if (sigStep && totalSigs > 0) {
                    sigStep.textContent = `2. ✓ ${totalSigs} læsesignaler`;
                }
            }
            await loadDnfSignalsAdmin();
        } catch (err) {
            console.error('Kunne ikke indlæse smagsprofil:', err);
        }
    }

    async function loadAutoFetchHistory() {
        const listEl = document.getElementById('disc-autofetch-history-list');
        if (!listEl) return;
        try {
            const res = await fetch('/api/discovery/auto-fetch/history?limit=40');
            if (!res.ok) return;
            const data = await res.json();
            const items = Array.isArray(data.items) ? data.items : [];
            if (!items.length) {
                listEl.innerHTML = '<div class="text-[#7D766D] italic">Ingen auto-hent forsøg endnu.</div>';
                return;
            }
            const labelMap = {
                downloaded: ['Hentet', 'bg-[#6BA384]/15 text-[#8DC3A5] border-[#6BA384]/30'],
                queued: ['I kø', 'bg-[#D4A359]/15 text-[#D4A359] border-[#D4A359]/35'],
                not_found: ['Ikke fundet', 'bg-[#221F1B] text-[#9E978D] border-[#2C2823]'],
                failed: ['Fejlede', 'bg-red-500/15 text-red-300 border-red-500/30'],
                error: ['Fejl', 'bg-[#C9875B]/15 text-[#E0AA84] border-[#C9875B]/35'],
            };
            listEl.innerHTML = items.map(it => {
                const [lbl, cls] = labelMap[it.status] || [it.status || 'ukendt', 'bg-[#221F1B] text-[#9E978D] border-[#2C2823]'];
                return `<div class="flex flex-wrap items-center justify-between gap-2 px-2.5 py-1.5 rounded-lg bg-[#12110F]/70 border border-[#2C2823]">
                    <div class="min-w-0 flex-1">
                        <span class="text-[#EFECE6] font-medium break-words">${escapeHtml(it.title || 'Ukendt')}</span>
                        <span class="text-[#7D766D]"> · ${escapeHtml(it.feed_source || '')} (${Math.round(Number(it.score || 0))})</span>
                        ${it.note ? `<div class="text-[10px] text-[#7D766D] break-words">${escapeHtml(it.note)}</div>` : ''}
                    </div>
                    <span class="px-1.5 py-0.5 rounded border text-[10px] shrink-0 ${cls}">${escapeHtml(lbl)}</span>
                </div>`;
            }).join('');
        } catch (err) {
            console.error('Kunne ikke indlæse auto-hent historik:', err);
        }
    }

    async function loadAdminDiscoverySection() {
        await Promise.all([loadDiscoveryTasteSection(), loadDiscoveryConfigSection(), loadAutoFetchHistory()]);
    }

    async function loadDiscoveryTab() {
        await loadHunts();
        await loadActiveFeed();
    }

    window.loadDiscoveryTab = loadDiscoveryTab;
    window.loadDiscoveryTasteSection = loadDiscoveryTasteSection;
    window.loadDiscoveryConfigSection = loadDiscoveryConfigSection;
    window.loadAdminDiscoverySection = loadAdminDiscoverySection;

    function _renderCalibrationModal() {
        const box = document.getElementById('disc-cal-cards');
        if (!box) return;
        box.innerHTML = state.calibrationQuestions.map((q, idx) => {
            const cur = state.calibrationChoices[idx] || {};
            const btnCls = (val) => cur.choice === val
                ? 'bg-[#D4A359] text-[#14110C] border-[#D4A359] font-semibold'
                : 'bg-[#221F1B] text-[#EFECE6] border-[#2C2823]';
            return `<div class="hairline-box rounded-xl p-4 space-y-3">
                <div class="text-[11px] font-semibold text-[#D4A359]">${escapeHtml(q.tested_axis)}</div>
                <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
                    <div class="p-3 rounded-lg bg-[#1A1815] border border-[#2C2823]"><strong class="text-[#EFECE6]">A:</strong> ${escapeHtml(q.premise_a)}</div>
                    <div class="p-3 rounded-lg bg-[#1A1815] border border-[#2C2823]"><strong class="text-[#EFECE6]">B:</strong> ${escapeHtml(q.premise_b)}</div>
                </div>
                <div class="flex flex-wrap gap-2">
                    ${[['A', 'A'], ['B', 'B'], ['both', 'Begge'], ['neither', 'Ingen af dem']].map(([v, lbl]) =>
                        `<button type="button" data-cal-idx="${idx}" data-cal-choice="${v}"
                            class="px-3 py-1 rounded-lg border text-xs cursor-pointer transition-colors ${btnCls(v)}">${lbl}</button>`
                    ).join('')}
                </div>
                <input type="text" data-cal-note="${idx}" maxlength="240" value="${escapeHtml(cur.optional_note || '')}"
                    placeholder="Valgfri kort note..."
                    class="w-full px-3 py-1.5 bg-[#12110F] border border-[#3C362E] rounded-lg text-xs text-[#EFECE6]">
            </div>`;
        }).join('');

        box.querySelectorAll('button[data-cal-choice]').forEach(btn => {
            btn.addEventListener('click', () => {
                const idx = Number(btn.getAttribute('data-cal-idx'));
                const val = btn.getAttribute('data-cal-choice');
                state.calibrationChoices[idx] = state.calibrationChoices[idx] || {};
                state.calibrationChoices[idx].choice = val;
                box.querySelectorAll(`button[data-cal-idx="${idx}"]`).forEach(sibling => {
                    const isSelected = sibling.getAttribute('data-cal-choice') === val;
                    sibling.className = `px-3 py-1 rounded-lg border text-xs cursor-pointer transition-colors ${
                        isSelected
                            ? 'bg-[#D4A359] text-[#14110C] border-[#D4A359] font-semibold'
                            : 'bg-[#221F1B] text-[#EFECE6] border-[#2C2823]'
                    }`;
                });
                const st = document.getElementById('disc-cal-status');
                if (st && st.textContent.includes('Vælg mindst ét')) {
                    st.textContent = '';
                }
            });
        });
        box.querySelectorAll('input[data-cal-note]').forEach(inp => {
            inp.addEventListener('input', () => {
                const idx = Number(inp.getAttribute('data-cal-note'));
                state.calibrationChoices[idx] = state.calibrationChoices[idx] || {};
                state.calibrationChoices[idx].optional_note = inp.value;
            });
        });
    }

    function initDiscovery() {
        document.querySelectorAll('[data-feed-pill]').forEach(btn => {
            btn.addEventListener('click', () => {
                state.activeMode = btn.getAttribute('data-feed-pill');
                state.activeHuntId = null;
                if (typeof window.switchSubTab === 'function') window.switchSubTab('discovery', 'feeds', false);
                _updatePillStyles();
                _syncLanguageFilterDropdown();
                loadActiveFeed();
            });
        });

        const autoFetchBadge = document.getElementById('discovery-autofetch-badge');
        if (autoFetchBadge) {
            autoFetchBadge.addEventListener('click', async () => {
                const nextVal = !state.autoFetchEnabled;
                autoFetchBadge.disabled = true;
                try {
                    const r = await fetch('/api/discovery/config', {
                        method: 'PATCH',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ auto_fetch_enabled: nextVal }),
                    });
                    const data = await r.json().catch(() => ({}));
                    if (!r.ok) throw new Error(_extractApiError(data, r.status));
                    state.autoFetchEnabled = !!data.auto_fetch_enabled;
                    state.autoFetchMinScore = Number(data.auto_fetch_min_score || 85);
                    _updateAutoFetchBadge();
                    const afEnEl = document.getElementById('disc-autofetch-enabled');
                    if (afEnEl) afEnEl.checked = state.autoFetchEnabled;
                    _setBanner(
                        state.autoFetchEnabled
                            ? `⚡ Auto-hent slået til — top-matches (≥ ${Math.round(state.autoFetchMinScore)}) hentes automatisk efter Opdag/Jagt.`
                            : 'Auto-hent slået fra.',
                        state.autoFetchEnabled ? 'ok' : 'info'
                    );
                } catch (err) {
                    _setBanner(`Kunne ikke skifte Auto-hent: ${err.message}`, 'err');
                } finally {
                    autoFetchBadge.disabled = false;
                }
            });
        }

        const helpToggle = document.getElementById('discovery-help-toggle-btn');
        const onboarding = document.getElementById('discovery-onboarding-strip');
        const onboardingClose = document.getElementById('discovery-onboarding-close');
        if (helpToggle && onboarding) {
            helpToggle.addEventListener('click', () => {
                const nowHidden = onboarding.classList.toggle('hidden');
                onboarding.dataset.manualOpen = nowHidden ? '0' : '1';
            });
        }
        if (onboardingClose && onboarding) {
            onboardingClose.addEventListener('click', () => {
                onboarding.classList.add('hidden');
                onboarding.dataset.manualOpen = '0';
                try { sessionStorage.setItem('disc_onboarding_dismissed', '1'); } catch (_) {}
            });
        }

        const langEl = document.getElementById('discovery-filter-lang');
        if (langEl) langEl.addEventListener('change', loadActiveFeed);
        const pagesEl = document.getElementById('discovery-filter-max-pages');
        if (pagesEl) {
            let pagesTimer = null;
            pagesEl.addEventListener('change', loadActiveFeed);
            pagesEl.addEventListener('input', () => {
                if (pagesTimer) clearTimeout(pagesTimer);
                pagesTimer = setTimeout(loadActiveFeed, 350);
            });
        }

        const csvInput = document.getElementById('disc-goodreads-csv-input');
        document.querySelectorAll('[data-action="import-goodreads-csv"]').forEach(btn => {
            btn.addEventListener('click', () => {
                if (csvInput) csvInput.click();
            });
        });
        const _setCsvStatus = (msg, tone) => {
            _setBanner(msg, tone);
            ['disc-config-status', 'disc-taste-status'].forEach(id => {
                const el = document.getElementById(id);
                if (el) el.textContent = msg;
            });
        };
        if (csvInput) csvInput.addEventListener('change', async () => {
            const file = csvInput.files && csvInput.files[0];
            csvInput.value = '';
            if (!file) return;
            _setCsvStatus(`Importerer "${file.name}"...`, 'info');
            const fd = new FormData();
            fd.append('file', file);
            try {
                const r = await fetch('/api/discovery/import-goodreads-csv', { method: 'POST', body: fd });
                const data = await r.json().catch(() => ({}));
                if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
                const tasteQueuedMsg = data.taste_queued ? ' — opdaterer smagsprofil i baggrunden...' : '';
                _setCsvStatus(
                    `CSV importeret: ${data.rated_synced || 0} ratings, ${data.tbr_synced || 0} TBR, ${data.read_excluded || 0} læste ekskluderet (fra ${data.rows_parsed || 0} rækker)${tasteQueuedMsg}`,
                    'ok'
                );
                await loadActiveFeed();
                await loadDiscoveryTasteSection();
                if (data.taste_queued && data.job) {
                    if (typeof pollBookJobs === 'function') pollBookJobs();
                    _pollUntilDiscoveryDone(data.job.id);
                }
            } catch (err) {
                _setCsvStatus(`Fejl ved CSV-import: ${err.message}`, 'err');
            }
        });

        const syncBtn = document.getElementById('discovery-sync-signals-btn');
        if (syncBtn) syncBtn.addEventListener('click', async () => {
            syncBtn.disabled = true;
            _setBanner('Synkroniserer ratings, DNF og Want-to-Read...', 'info');
            try {
                const r = await fetch('/api/discovery/sync-signals', { method: 'POST' });
                const data = await r.json().catch(() => ({}));
                if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
                const rated = data.rated_synced || 0;
                const dnf = data.dnf_synced || 0;
                const tbr = data.tbr_synced || 0;
                const excl = data.read_excluded_synced || 0;
                const hcTag = data.hardcover_username ? ` (Hardcover: ${data.hardcover_username})` : '';
                const total = rated + dnf + tbr + excl;
                const warnings = [];
                if (data.hardcover_warning) warnings.push(`Hardcover: ${data.hardcover_warning}`);
                if (data.goodreads_warning) warnings.push(`Goodreads: ${data.goodreads_warning}`);
                if (warnings.length > 0 && total === 0) {
                    _setBanner(
                        `Synkroniseret: 0 ratings, 0 DNF, 0 TBR${hcTag}. ${warnings.join(' · ')} — brug Hardcover eller "Importér CSV".`,
                        'warn'
                    );
                } else {
                    const warnSuffix = warnings.length > 0 ? ` (${warnings.join(' · ')})` : '';
                    const tasteQueuedMsg = data.taste_queued ? ' — opdaterer smagsprofil i baggrunden...' : '';
                    _setBanner(
                        `Synkroniseret${hcTag}: ${rated} ratings, ${dnf} DNF, ${tbr} TBR${excl > 0 ? `, ${excl} læste ekskl.` : ''}${warnSuffix}${tasteQueuedMsg}`,
                        data.hardcover_warning ? 'warn' : 'ok'
                    );
                }
                await loadActiveFeed();
                await loadDiscoveryTasteSection();
                if (data.taste_queued && data.job) {
                    if (typeof pollBookJobs === 'function') pollBookJobs();
                    _pollUntilDiscoveryDone(data.job.id);
                }
            } catch (err) {
                _setBanner(`Fejl under synkronisering: ${err.message}`, 'err');
            } finally {
                syncBtn.disabled = false;
            }
        });

        const runBtn = document.getElementById('discovery-run-btn');
        if (runBtn) runBtn.addEventListener('click', async () => {
            if (typeof window.switchSubTab === 'function') window.switchSubTab('discovery', 'feeds', false);
            _updatePillStyles();
            if (state.activeMode === 'hunt' && state.activeHuntId) {
                _setBanner('Starter bog-jagt i baggrundskøen...', 'info');
                try {
                    const r = await fetch(`/api/discovery/hunts/${state.activeHuntId}/run`, { method: 'POST' });
                    const data = await r.json().catch(() => ({}));
                    if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
                    if (typeof pollBookJobs === 'function') pollBookJobs();
                    _pollUntilDiscoveryDone(data.job && data.job.id);
                } catch (err) {
                    _setBanner(`Kunne ikke starte jagt: ${err.message}`, 'err');
                }
                return;
            }
            const feed = state.activeMode === 'tbr' ? 'tbr' : 'for_you';
            _setBanner('Starter Opdag-kørsel i baggrundskøen...', 'info');
            try {
                const r = await fetch(`/api/discovery/run?feed=${encodeURIComponent(feed)}`, { method: 'POST' });
                const data = await r.json().catch(() => ({}));
                if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
                if (typeof pollBookJobs === 'function') pollBookJobs();
                _pollUntilDiscoveryDone(data.job && data.job.id);
            } catch (err) {
                _setBanner(`Kunne ikke starte kørsel: ${err.message}`, 'err');
            }
        });

        const newHuntBtn = document.getElementById('discovery-new-hunt-btn');
        if (newHuntBtn) newHuntBtn.addEventListener('click', () => _openHuntModal(null));
        const closeHunt = document.getElementById('discovery-hunt-modal-close');
        if (closeHunt) closeHunt.addEventListener('click', _closeHuntModal);
        const cancelHunt = document.getElementById('discovery-hunt-cancel-btn');
        if (cancelHunt) cancelHunt.addEventListener('click', _closeHuntModal);

        const huntForm = document.getElementById('discovery-hunt-form');
        if (huntForm) huntForm.addEventListener('submit', async (e) => {
            e.preventDefault();
            const id = document.getElementById('hunt-form-id').value;
            const payload = {
                name: document.getElementById('hunt-form-name').value.trim(),
                description: document.getElementById('hunt-form-description').value.trim(),
                seed_authors: _parseCsv(document.getElementById('hunt-form-authors').value),
                seed_shelves: _parseCsv(document.getElementById('hunt-form-shelves').value),
                languages: _parseCsv(document.getElementById('hunt-form-languages').value),
            };
            const url = id ? `/api/discovery/hunts/${id}` : '/api/discovery/hunts';
            const method = id ? 'PATCH' : 'POST';
            try {
                const r = await fetch(url, {
                    method,
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload),
                });
                const data = await r.json().catch(() => ({}));
                if (!r.ok) throw new Error(_extractApiError(data, r.status));
                _closeHuntModal();
                state.activeMode = 'hunt';
                state.activeHuntId = data.id;
                await loadHunts();
                _syncLanguageFilterDropdown(data);
                await loadActiveFeed();
            } catch (err) {
                _setBanner(`Kunne ikke gemme jagt: ${err.message}`, 'err');
            }
        });

        const huntRunBtn = document.getElementById('discovery-hunt-run-btn');
        if (huntRunBtn) huntRunBtn.addEventListener('click', async () => {
            if (!state.activeHuntId) return;
            _setBanner('Starter bog-jagt i baggrundskøen...', 'info');
            try {
                const r = await fetch(`/api/discovery/hunts/${state.activeHuntId}/run`, { method: 'POST' });
                const data = await r.json().catch(() => ({}));
                if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
                if (typeof pollBookJobs === 'function') pollBookJobs();
                _pollUntilDiscoveryDone(data.job && data.job.id);
            } catch (err) {
                _setBanner(`Kunne ikke starte bog-jagt: ${err.message}`, 'err');
            }
        });

        const huntEditBtn = document.getElementById('discovery-hunt-edit-btn');
        if (huntEditBtn) huntEditBtn.addEventListener('click', () => {
            const hunt = state.hunts.find(h => Number(h.id) === Number(state.activeHuntId));
            if (hunt) _openHuntModal(hunt);
        });

        const huntDelBtn = document.getElementById('discovery-hunt-delete-btn');
        if (huntDelBtn) huntDelBtn.addEventListener('click', async () => {
            if (!state.activeHuntId || !window.confirm('Vil du slette denne bog-jagt?')) return;
            try {
                const r = await fetch(`/api/discovery/hunts/${state.activeHuntId}`, { method: 'DELETE' });
                const data = await r.json().catch(() => ({}));
                if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
                state.activeMode = 'for_you';
                state.activeHuntId = null;
                await loadHunts();
                await loadActiveFeed();
            } catch (err) {
                _setBanner(`Kunne ikke slette jagt: ${err.message}`, 'err');
            }
        });

        // Admin Config form
        const cfgForm = document.getElementById('disc-config-form');
        if (cfgForm) cfgForm.addEventListener('submit', async (e) => {
            e.preventDefault();
            const statusEl = document.getElementById('disc-config-status');
            const payload = {
                llm_api_base_url: document.getElementById('disc-llm-base-url').value.trim(),
                llm_model: document.getElementById('disc-llm-model').value.trim(),
                blocked_authors: _parseCsv(document.getElementById('disc-blocked-authors').value),
                blocked_genres: _parseCsv(document.getElementById('disc-blocked-genres').value),
            };
            const prefCbs = Array.from(document.querySelectorAll('.disc-pref-lang-cb'));
            if (prefCbs.length) {
                const picked = prefCbs.filter(cb => cb.checked).map(cb => cb.value);
                if (picked.length === 0) {
                    if (statusEl) statusEl.textContent = '⚠️ Vælg mindst ét læsesprog.';
                    return;
                }
                payload.preferred_languages = picked;
            }
            const afEnEl = document.getElementById('disc-autofetch-enabled');
            if (afEnEl) {
                const afFeeds = [];
                if (document.getElementById('disc-autofetch-feed-for-you')?.checked) afFeeds.push('for_you');
                if (document.getElementById('disc-autofetch-feed-tbr')?.checked) afFeeds.push('tbr');
                if (document.getElementById('disc-autofetch-feed-hunt')?.checked) afFeeds.push('hunt');
                payload.auto_fetch_enabled = !!afEnEl.checked;
                payload.auto_fetch_min_score = Number(document.getElementById('disc-autofetch-min-score')?.value || 85);
                payload.auto_fetch_max_per_run = Number(document.getElementById('disc-autofetch-max-per-run')?.value || 2);
                payload.auto_fetch_format = document.getElementById('disc-autofetch-format')?.value || 'epub';
                payload.auto_fetch_feeds = afFeeds;
            }
            const apiKey = document.getElementById('disc-llm-api-key').value.trim();
            if (apiKey) payload.llm_api_key = apiKey;
            const hcTok = document.getElementById('disc-hardcover-token').value.trim();
            if (hcTok) payload.hardcover_api_token = hcTok;
            try {
                const r = await fetch('/api/discovery/config', {
                    method: 'PATCH',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload),
                });
                const data = await r.json();
                if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
                document.getElementById('disc-llm-api-key').value = '';
                document.getElementById('disc-hardcover-token').value = '';
                if (statusEl) {
                    statusEl.textContent = (payload.auto_fetch_enabled && Array.isArray(payload.auto_fetch_feeds) && payload.auto_fetch_feeds.length === 0)
                        ? '⚠️ Auto-hent er slået til, men ingen feeds er valgt.'
                        : '✅ AI-konfiguration gemt!';
                }
                await loadAdminDiscoverySection();
                await loadActiveFeed();
            } catch (err) {
                if (statusEl) statusEl.textContent = `Fejl: ${err.message}`;
            }
        });

        const afRunNowBtn = document.getElementById('disc-autofetch-run-now-btn');
        if (afRunNowBtn) afRunNowBtn.addEventListener('click', async () => {
            const statusEl = document.getElementById('disc-config-status');
            afRunNowBtn.disabled = true;
            try {
                const afEnEl = document.getElementById('disc-autofetch-enabled');
                if (afEnEl && afEnEl.checked) {
                    const afFeeds = [];
                    if (document.getElementById('disc-autofetch-feed-for-you')?.checked) afFeeds.push('for_you');
                    if (document.getElementById('disc-autofetch-feed-tbr')?.checked) afFeeds.push('tbr');
                    if (document.getElementById('disc-autofetch-feed-hunt')?.checked) afFeeds.push('hunt');
                    if (!afFeeds.length) {
                        if (statusEl) statusEl.textContent = '⚠️ Vælg mindst ét feed til Auto-hent før du kører.';
                        return;
                    }
                    const cfgSave = await fetch('/api/discovery/config', {
                        method: 'PATCH',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            auto_fetch_enabled: true,
                            auto_fetch_min_score: Number(document.getElementById('disc-autofetch-min-score')?.value || 85),
                            auto_fetch_max_per_run: Number(document.getElementById('disc-autofetch-max-per-run')?.value || 2),
                            auto_fetch_format: document.getElementById('disc-autofetch-format')?.value || 'epub',
                            auto_fetch_feeds: afFeeds,
                        }),
                    });
                    const cfgData = await cfgSave.json().catch(() => ({}));
                    if (!cfgSave.ok) throw new Error(_extractApiError(cfgData, cfgSave.status));
                    state.autoFetchEnabled = !!cfgData.auto_fetch_enabled;
                    state.autoFetchMinScore = Number(cfgData.auto_fetch_min_score || 85);
                    _updateAutoFetchBadge();
                }
                const r = await fetch('/api/discovery/auto-fetch/run', { method: 'POST' });
                const data = await r.json().catch(() => ({}));
                if (!r.ok) throw new Error(_extractApiError(data, r.status));
                if (statusEl) statusEl.textContent = '⚡ Auto-hent sat i baggrundskø (0 AI-kald)...';
                if (typeof pollBookJobs === 'function') pollBookJobs(true);
                _pollUntilDiscoveryDone(data.job && data.job.id);
            } catch (err) {
                if (statusEl) statusEl.textContent = `Fejl: ${err.message}`;
            } finally {
                afRunNowBtn.disabled = false;
            }
        });

        const afClearBtn = document.getElementById('disc-autofetch-clear-btn');
        if (afClearBtn) afClearBtn.addEventListener('click', async () => {
            const statusEl = document.getElementById('disc-config-status');
            afClearBtn.disabled = true;
            try {
                const r = await fetch('/api/discovery/auto-fetch/history', { method: 'DELETE' });
                const data = await r.json().catch(() => ({}));
                if (!r.ok) throw new Error(_extractApiError(data, r.status));
                if (statusEl) statusEl.textContent = `Nulstillede ${Number(data.cleared || 0)} ikke-fundne/fejlede forsøg.`;
                await loadAutoFetchHistory();
            } catch (err) {
                if (statusEl) statusEl.textContent = `Fejl: ${err.message}`;
            } finally {
                afClearBtn.disabled = false;
            }
        });

        const afHistDetails = document.getElementById('disc-autofetch-history-details');
        if (afHistDetails) afHistDetails.addEventListener('toggle', () => {
            if (afHistDetails.open) loadAutoFetchHistory();
        });

        const clearLlmBtn = document.getElementById('disc-clear-llm-key-btn');
        if (clearLlmBtn) clearLlmBtn.addEventListener('click', async () => {
            if (!window.confirm('Vil du fjerne den gemte LLM API-nøgle og skifte til metadata-tilstand?')) return;
            const statusEl = document.getElementById('disc-config-status');
            try {
                const r = await fetch('/api/discovery/config', {
                    method: 'PATCH',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ clear_llm_api_key: true }),
                });
                const data = await r.json().catch(() => ({}));
                if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
                document.getElementById('disc-llm-api-key').value = '';
                if (statusEl) statusEl.textContent = 'LLM-nøgle fjernet.';
                await loadAdminDiscoverySection();
                await loadActiveFeed();
            } catch (err) {
                if (statusEl) statusEl.textContent = `Fejl: ${err.message}`;
            }
        });

        const clearHcBtn = document.getElementById('disc-clear-hc-key-btn');
        if (clearHcBtn) clearHcBtn.addEventListener('click', async () => {
            const statusEl = document.getElementById('disc-config-status');
            try {
                const r = await fetch('/api/discovery/config', {
                    method: 'PATCH',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ clear_hardcover_token: true }),
                });
                const data = await r.json().catch(() => ({}));
                if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
                document.getElementById('disc-hardcover-token').value = '';
                if (statusEl) statusEl.textContent = 'Hardcover-token fjernet.';
                await loadAdminDiscoverySection();
                await loadActiveFeed();
            } catch (err) {
                if (statusEl) statusEl.textContent = `Fejl: ${err.message}`;
            }
        });

        const decayToggle = document.getElementById('disc-time-decay-toggle');
        if (decayToggle) decayToggle.addEventListener('change', async () => {
            const statusEl = document.getElementById('disc-taste-status');
            if (statusEl) statusEl.textContent = 'Opdaterer tidsvægtning...';
            try {
                const r = await fetch('/api/discovery/taste-summary', {
                    method: 'PATCH',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ enable_time_decay_beta: decayToggle.checked }),
                });
                const data = await r.json().catch(() => ({}));
                if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
                _renderTasteState(data);
                const rr = data.recompute_result || {};
                if (statusEl) {
                    statusEl.textContent = _formatTasteRecomputeStatus(rr, 'Opdateret!');
                }
            } catch (err) {
                decayToggle.checked = !decayToggle.checked;
                if (statusEl) statusEl.textContent = `Fejl: ${err.message}`;
            }
        });

        const recomputeBtn = document.getElementById('disc-recompute-taste-btn');
        if (recomputeBtn) recomputeBtn.addEventListener('click', async () => {
            recomputeBtn.disabled = true;
            const statusEl = document.getElementById('disc-taste-status');
            if (statusEl) statusEl.textContent = 'Genberegner...';
            try {
                const r = await fetch('/api/discovery/taste-summary', {
                    method: 'PATCH',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ recompute: true }),
                });
                const data = await r.json();
                if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
                _renderTasteState(data);
                const rr = data.recompute_result || {};
                if (statusEl) statusEl.textContent = _formatTasteRecomputeStatus(rr, 'Klar');
            } catch (err) {
                if (statusEl) statusEl.textContent = `Fejl: ${err.message}`;
            } finally {
                recomputeBtn.disabled = false;
            }
        });

        // A/B Calibration Modal
        const calModal = document.getElementById('discovery-calibration-modal');
        const closeCal = () => calModal && calModal.classList.add('hidden');
        const _setCalStatus = (msg, tone = 'muted') => {
            const st = document.getElementById('disc-cal-status');
            if (!st) return;
            const tones = {
                muted: 'text-[11px] text-[#9E978D]',
                warn: 'text-[11px] text-[#D4A359]',
                err: 'text-[11px] text-red-400',
                ok: 'text-[11px] text-[#8DC3A5]',
            };
            st.className = tones[tone] || tones.muted;
            st.textContent = msg || '';
        };
        const calOpenBtn = document.getElementById('disc-calibrate-btn');
        const calSubmit = document.getElementById('disc-cal-submit-btn');
        if (calOpenBtn) calOpenBtn.addEventListener('click', async () => {
            calModal.classList.remove('hidden');
            const box = document.getElementById('disc-cal-cards');
            state.calibrationQuestions = [];
            state.calibrationChoices = {};
            if (calSubmit) calSubmit.disabled = true;
            _setCalStatus('', 'muted');
            box.innerHTML = '<div class="text-[#9E978D] italic py-4 text-center">Genererer 3–5 A/B-kort ud fra din smagsprofil...</div>';
            try {
                const r = await fetch('/api/discovery/calibration/generate', { method: 'POST' });
                const data = await r.json().catch(() => ({}));
                if (!r.ok) throw new Error(_extractApiError(data, r.status));
                if (data.status === 'not_configured') {
                    box.innerHTML = '<div class="text-[#D4A359] py-4">Konfigurér en LLM-API-nøgle under Opsætning → Integrationer &amp; AI for at generere A/B-kalibreringskort.</div>';
                    return;
                }
                state.calibrationQuestions = data.questions || [];
                state.calibrationChoices = {};
                _renderCalibrationModal();
                if (calSubmit) calSubmit.disabled = false;
            } catch (err) {
                box.innerHTML = `<div class="text-red-400 py-4">Kunne ikke generere A/B-kort: ${escapeHtml(err.message)}</div>`;
            }
        });
        const calClose = document.getElementById('disc-cal-close-btn');
        if (calClose) calClose.addEventListener('click', closeCal);
        const calCancel = document.getElementById('disc-cal-cancel-btn');
        if (calCancel) calCancel.addEventListener('click', closeCal);

        // Mark-read modal wiring
        const mrModal = document.getElementById('discovery-mark-read-modal');
        if (mrModal) {
            mrModal.addEventListener('click', (e) => {
                if (e.target === mrModal) _closeMarkReadModal();
            });
        }
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && mrModal && !mrModal.classList.contains('hidden')) {
                _closeMarkReadModal();
            }
        });
        const mrClose = document.getElementById('mark-read-close-btn');
        if (mrClose) mrClose.addEventListener('click', _closeMarkReadModal);
        const mrCancel = document.getElementById('mark-read-cancel-btn');
        if (mrCancel) mrCancel.addEventListener('click', _closeMarkReadModal);
        document.querySelectorAll('.mark-read-rating-btn').forEach(btn => {
            btn.addEventListener('click', () => {
                const raw = btn.getAttribute('data-read-rating');
                state.markReadRating = raw ? Number(raw) : null;
                _syncMarkReadModalStyles();
            });
        });
        document.querySelectorAll('.mark-read-date-btn').forEach(btn => {
            btn.addEventListener('click', () => {
                state.markReadDateMode = btn.getAttribute('data-read-date-mode') || 'unknown';
                _setMarkReadStatus('', 'muted');
                _syncMarkReadModalStyles();
            });
        });
        const mrForm = document.getElementById('discovery-mark-read-form');
        if (mrForm) mrForm.addEventListener('submit', async (e) => {
            e.preventDefault();
            const cid = (document.getElementById('mark-read-candidate-id') || {}).value;
            const submitBtn = document.getElementById('mark-read-submit-btn');
            if (!cid) return;

            const payload = { rating: state.markReadRating, date_mode: 'unknown' };
            if (state.markReadDateMode === 'today') {
                payload.date_mode = 'today';
            } else if (state.markReadDateMode === 'year_month') {
                const yr = Number((document.getElementById('mark-read-year') || {}).value || 0);
                const mo = (document.getElementById('mark-read-month') || {}).value || '';
                if (!yr || yr < 1900 || yr > 2100) {
                    _setMarkReadStatus('Angiv et gyldigt årstal (1900–2100).', 'warn');
                    return;
                }
                payload.year = yr;
                if (mo) {
                    payload.date_mode = 'month';
                    payload.month = Number(mo);
                } else {
                    payload.date_mode = 'year';
                }
            } else if (state.markReadDateMode === 'date_range') {
                const fin = ((document.getElementById('mark-read-finished-at') || {}).value || '').trim();
                const start = ((document.getElementById('mark-read-started-at') || {}).value || '').trim();
                if (!fin) {
                    _setMarkReadStatus('Vælg en slutdato.', 'warn');
                    return;
                }
                if (start && start > fin) {
                    _setMarkReadStatus('Startdato må ikke være efter slutdato.', 'warn');
                    return;
                }
                payload.finished_at = fin;
                if (start) {
                    payload.date_mode = 'range';
                    payload.started_at = start;
                } else {
                    payload.date_mode = 'date';
                }
            }

            const origLabel = submitBtn ? submitBtn.textContent : 'Gem som læst';
            if (submitBtn) {
                submitBtn.disabled = true;
                submitBtn.textContent = 'Gemmer...';
            }
            _setMarkReadStatus('Registrerer bog som læst...', 'muted');
            try {
                const r = await fetch(`/api/discovery/candidates/${cid}/mark-read`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload),
                });
                const data = await r.json().catch(() => ({}));
                if (!r.ok) throw new Error(_extractApiError(data, r.status));
                _closeMarkReadModal();
                _removeCandidateCard(cid);
                const msg = data.detail || 'Markeret som læst!';
                _setBanner(data.taste_queued ? `${msg} Opdaterer smagsprofil...` : msg, (data.remote_synced && !data.has_warning) ? 'ok' : 'warn');
                await loadDiscoveryTasteSection();
                if (data.taste_queued && data.job) {
                    if (typeof pollBookJobs === 'function') pollBookJobs();
                    _pollUntilDiscoveryDone(data.job.id);
                }
            } catch (err) {
                _setMarkReadStatus(`Fejl: ${err.message}`, 'err');
            } finally {
                if (submitBtn) {
                    submitBtn.disabled = false;
                    submitBtn.textContent = origLabel;
                }
            }
        });

        if (calSubmit) calSubmit.addEventListener('click', async () => {
            const responses = [];
            state.calibrationQuestions.forEach((q, idx) => {
                const cur = state.calibrationChoices[idx] || {};
                if (cur.choice) {
                    responses.push({
                        tested_axis: q.tested_axis,
                        premise_a: q.premise_a,
                        premise_b: q.premise_b,
                        choice: cur.choice,
                        optional_note: (cur.optional_note || '').trim() || null,
                    });
                }
            });
            if (!responses.length) {
                _setCalStatus('Vælg mindst ét A/B-svar før du gemmer.', 'warn');
                return;
            }
            const origLabel = calSubmit.textContent;
            calSubmit.disabled = true;
            calSubmit.textContent = 'Gemmer...';
            _setCalStatus('Gemmer dine A/B-svar...', 'muted');
            try {
                const r = await fetch('/api/discovery/calibration/respond', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ responses }),
                });
                const data = await r.json().catch(() => ({}));
                if (!r.ok) throw new Error(_extractApiError(data, r.status));
                closeCal();
                state.calibrationQuestions = [];
                state.calibrationChoices = {};
                const savedCount = Number(data.saved || responses.length);
                const savedMsg = data.taste_queued
                    ? `✅ ${savedCount} A/B-svar gemt! Opdaterer smagsprofil i baggrunden...`
                    : `✅ ${savedCount} A/B-svar gemt!`;
                _setBanner(savedMsg, 'ok');
                const tasteStatusEl = document.getElementById('disc-taste-status');
                if (tasteStatusEl) tasteStatusEl.textContent = savedMsg;
                await loadDiscoveryTasteSection();
                if (data.taste_queued && data.job) {
                    if (typeof pollBookJobs === 'function') pollBookJobs();
                    _pollUntilDiscoveryDone(data.job.id);
                }
            } catch (err) {
                _setCalStatus(`Kunne ikke gemme: ${err.message}`, 'err');
            } finally {
                calSubmit.disabled = false;
                calSubmit.textContent = origLabel;
            }
        });
    }

    document.addEventListener('DOMContentLoaded', initDiscovery);
})();
