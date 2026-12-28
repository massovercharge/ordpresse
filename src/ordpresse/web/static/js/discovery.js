/**
 * Opdag (AI-driven Book Recommendation Engine, Concept Hunters, Smagsprofil & A/B Calibration)
 */

(function () {
    const state = {
        activeMode: 'for_you', // 'for_you' | 'tbr' | 'hunt'
        activeHuntId: null,
        hunts: [],
        items: [],
        calibrationQuestions: [],
        calibrationChoices: {},
        pollToken: 0,
    };

    function _setBanner(msg, tone = 'info') {
        const el = document.getElementById('discovery-status-banner');
        if (!el) return;
        if (!msg) {
            el.classList.add('hidden');
            el.textContent = '';
            return;
        }
        const styles = {
            info: 'bg-slate-800/80 border-slate-700 text-slate-200',
            ok: 'bg-emerald-500/10 border-emerald-500/30 text-emerald-300',
            warn: 'bg-amber-500/10 border-amber-500/30 text-amber-300',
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
                btn.className = 'discovery-pill px-3.5 py-1.5 rounded-full text-xs font-semibold border border-amber-400/70 bg-amber-500/15 text-amber-300 whitespace-nowrap cursor-pointer transition-all';
            } else {
                btn.className = 'discovery-pill px-3.5 py-1.5 rounded-full text-xs font-semibold border border-slate-700 bg-slate-800/80 text-slate-300 hover:text-white whitespace-nowrap cursor-pointer transition-all';
            }
        });
        const runBtn = document.getElementById('discovery-run-btn');
        if (runBtn) {
            if (state.activeMode === 'hunt') {
                runBtn.textContent = '↻ Kør aktiv jagt';
                runBtn.title = 'Søger nye kandidater til den aktive bog-jagt og scorer dem på både emne-match (koncept-score ≥ 60) og din smagsprofil. Kører i baggrundskøen.';
            } else if (state.activeMode === 'tbr') {
                runBtn.textContent = '✨ Rank Min TBR';
                runBtn.title = 'Profilerer og rangerer dine ulæste Want-to-Read-bøger i batches á 10 ud fra din smagsprofil, så du ser hvilken TBR-bog der passer bedst lige nu. Kører i baggrundskøen.';
            } else {
                runBtn.textContent = '✨ Kør opdagelse';
                runBtn.title = 'Finder op til 30 bogkandidater (beslægtede bøger + verificerede AI-wildcards), opbygger bogprofiler og rangerer dem blindt i 3×10 batches ud fra din smagsprofil. Kører i baggrundskøen.';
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
                    title="${escapeHtml(h.description || 'Stående bog-jagt — klik for at se matches')}"
                    class="discovery-pill px-3.5 py-1.5 rounded-full text-xs font-semibold border border-slate-700 bg-slate-800/80 text-slate-300 hover:text-white whitespace-nowrap cursor-pointer transition-all">
                    🎯 ${escapeHtml(h.name)}${cnt > 0 ? ` <span class="ml-1 font-mono text-[10px] opacity-80">(${cnt})</span>` : ''}
                </button>`;
            }).join('');
            container.querySelectorAll('button[data-hunt-id]').forEach(btn => {
                btn.addEventListener('click', () => {
                    state.activeMode = 'hunt';
                    state.activeHuntId = Number(btn.getAttribute('data-hunt-id'));
                    _updatePillStyles();
                    loadActiveFeed();
                });
            });
            _updatePillStyles();
        } catch (err) {
            console.error('Kunne ikke hente bog-jagter:', err);
        }
    }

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
            grid.innerHTML = `<div class="md:col-span-2 bg-slate-950/50 border border-slate-800 rounded-xl p-8 text-center text-xs text-slate-400 space-y-2">
                <div class="text-2xl">📚</div>
                <div class="font-semibold text-slate-200">${isHunt ? 'Ingen matches for denne jagt endnu.' : 'Ingen anbefalinger klar endnu.'}</div>
                <div>Tryk <strong>Synk signaler</strong> og derefter <strong>${isHunt ? 'Kør jagt' : 'Kør opdagelse'}</strong> for at generere et nyt feed.</div>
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
                ? 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30'
                : score >= 65
                    ? 'bg-amber-500/15 text-amber-300 border-amber-500/30'
                    : 'bg-slate-800 text-slate-300 border-slate-700';

            const metaBits = [];
            if (item.pages) metaBits.push(`${escapeHtml(item.pages)} s.`);
            if (item.pub_year) metaBits.push(escapeHtml(item.pub_year));
            if (item.language) metaBits.push(escapeHtml(String(item.language).toUpperCase()));

            const reasonHtml = isHunt
                ? `<div class="space-y-1 text-[11px]">
                    ${item.evidence_summary ? `<p class="text-amber-200/90"><strong>Jagt:</strong> ${escapeHtml(item.evidence_summary)}</p>` : ''}
                    ${item.taste_match_reason ? `<p class="text-slate-300"><strong>Smag:</strong> ${escapeHtml(item.taste_match_reason)}</p>` : ''}
                    <div class="text-[10px] font-mono text-slate-400">Koncept: ${Math.round(Number(item.concept_score || 0))} · Smag: ${Math.round(Number(item.taste_score || 0))}</div>
                   </div>`
                : `<p class="text-[11px] text-slate-300 leading-relaxed">${escapeHtml(item.match_reason || '')}</p>`;

            const wtrDisabled = item.in_want_to_read ? 'disabled' : '';
            const wtrLabel = item.in_want_to_read ? '✓ På Want-to-Read' : '+ Want-to-Read';
            const searchQuery = `${item.title || ''} ${item.author || ''}`.trim();

            const prof = item.profile && typeof item.profile === 'object' ? item.profile : null;
            const profileHtml = prof
                ? `<details class="pt-1 text-[10px] text-slate-400">
                    <summary class="cursor-pointer text-slate-400 hover:text-amber-300 select-none">Vis bogprofil</summary>
                    <div class="mt-1.5 space-y-1 bg-slate-900/70 border border-slate-800 rounded-lg p-2.5">
                        ${prof.prose_style ? `<div><strong class="text-slate-300">Stil:</strong> ${escapeHtml(prof.prose_style)}</div>` : ''}
                        ${prof.pacing ? `<div><strong class="text-slate-300">Tempo:</strong> ${escapeHtml(prof.pacing)}</div>` : ''}
                        ${Array.isArray(prof.strengths) && prof.strengths.length ? `<div class="text-emerald-300/90"><strong>+</strong> ${escapeHtml(prof.strengths.join(' · '))}</div>` : ''}
                        ${Array.isArray(prof.common_criticisms) && prof.common_criticisms.length ? `<div class="text-orange-300/90"><strong>−</strong> ${escapeHtml(prof.common_criticisms.join(' · '))}</div>` : ''}
                    </div>
                   </details>`
                : '';

            return `<article data-candidate-card="${escapeHtml(item.id)}"
                class="bg-slate-950/70 border border-slate-800 hover:border-slate-700 rounded-xl p-4 flex flex-col justify-between gap-3 transition-colors">
                <div class="flex gap-3.5 min-w-0">
                    ${coverUrl
                        ? `<img src="${escapeHtml(coverUrl)}" alt="" onerror="this.style.display='none'; if(this.nextElementSibling) this.nextElementSibling.classList.remove('hidden');" class="w-14 h-20 object-cover rounded-lg border border-slate-700 shrink-0"><div class="hidden w-14 h-20 rounded-lg border border-slate-800 bg-slate-900 flex items-center justify-center text-slate-600 text-xl shrink-0">📖</div>`
                        : `<div class="w-14 h-20 rounded-lg border border-slate-800 bg-slate-900 flex items-center justify-center text-slate-600 text-xl shrink-0">📖</div>`}
                    <div class="flex-1 min-w-0 space-y-1.5">
                        <div class="flex items-start justify-between gap-2">
                            <div class="min-w-0">
                                <h5 class="text-sm font-bold text-white leading-snug line-clamp-2">${escapeHtml(item.title || '')}</h5>
                                <div class="text-xs text-slate-400 truncate">${escapeHtml(item.author || 'Ukendt forfatter')}</div>
                            </div>
                            <span title="${isHunt ? 'Samlet score (0–100): 45 % koncept-match + 55 % smags-match.' : 'AI-rerank score (0–100): Hvor godt bogen matcher din smagsprofil.'}"
                                class="px-2 py-0.5 rounded-full text-[11px] font-mono font-bold border shrink-0 ${scoreCls}">${score}</span>
                        </div>
                        <div class="flex flex-wrap items-center gap-1.5 text-[10px] font-mono text-slate-400">
                            ${metaBits.map(b => `<span class="px-1.5 py-0.5 bg-slate-900 border border-slate-800 rounded">${b}</span>`).join('')}
                            ${item.is_wildcard_rescue ? '<span title="Wildcard-redning: Et utraditionelt AI-forslag der slog batch-medianen og scorede mindst 70." class="px-1.5 py-0.5 bg-purple-500/15 text-purple-300 border border-purple-500/30 rounded font-sans font-semibold">✨ Uden for boksen</span>' : ''}
                            ${item.in_archive ? '<span title="Bogen findes allerede i dit lokale Ordpresse-bogarkiv." class="px-1.5 py-0.5 bg-emerald-500/15 text-emerald-300 border border-emerald-500/30 rounded font-sans">I arkiv</span>' : ''}
                        </div>
                        ${reasonHtml}
                        ${profileHtml}
                    </div>
                </div>
                <div class="flex flex-wrap items-center gap-2 pt-2 border-t border-slate-800/80 text-[11px]">
                    <button type="button" data-disc-action="wtr" data-cid="${escapeHtml(item.id)}" ${wtrDisabled}
                        title="${item.in_want_to_read ? 'Allerede på din Want-to-Read-liste.' : 'Tilføj bogen til Goodreads Want-to-Read og til Min TBR i Opdag.'}"
                        class="px-2.5 py-1.5 rounded-lg border font-semibold cursor-pointer transition-colors ${item.in_want_to_read ? 'bg-slate-800 text-slate-500 border-slate-800 cursor-default' : 'bg-emerald-500/15 hover:bg-emerald-500/25 text-emerald-300 border-emerald-500/30'}">
                        ${wtrLabel}
                    </button>
                    <button type="button" data-disc-action="search" data-query="${escapeHtml(searchQuery)}"
                        title="Åbn Bogsøgning med titel og forfatter forudfyldt for at hente EPUB/PDF direkte til arkiv og OPDS."
                        class="px-2.5 py-1.5 bg-purple-500/15 hover:bg-purple-500/25 text-purple-300 border border-purple-500/30 rounded-lg font-semibold cursor-pointer transition-colors">
                        🔍 Find &amp; Hent
                    </button>
                    <button type="button" data-disc-action="dismiss" data-cid="${escapeHtml(item.id)}"
                        title="Fjern bogen fra feedet og gem et negativt signal, så fremtidige anbefalinger bliver skarpere."
                        class="ml-auto px-2.5 py-1.5 bg-slate-800 hover:bg-red-500/20 text-slate-400 hover:text-red-300 border border-slate-700 hover:border-red-500/30 rounded-lg font-semibold cursor-pointer transition-colors">
                        Afvis / Ikke mig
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
                        _setBanner(
                            data.remote_synced
                                ? 'Tilføjet til Goodreads Want-to-Read!'
                                : (data.detail || 'Gemt lokalt på Want-to-Read.'),
                            data.remote_synced ? 'ok' : 'warn'
                        );
                    } catch (err) {
                        btn.disabled = false;
                        btn.textContent = '+ Want-to-Read';
                        _setBanner(`Fejl ved Want-to-Read: ${err.message}`, 'err');
                    }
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
    }

    async function loadActiveFeed() {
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
            const badge = document.getElementById('discovery-mode-badge');
            if (badge) {
                if (data.llm_configured) {
                    badge.className = 'text-[11px] bg-emerald-500/15 text-emerald-300 border border-emerald-500/30 px-2.5 py-0.5 rounded-full font-mono font-semibold';
                    badge.textContent = 'AI + 3×10 Reranker aktiv';
                    badge.title = 'LLM API-nøgle er konfigureret — Opdag genererer bogprofiler, smagsprofil, verificerede wildcards og kører blind 3×10 reranking.';
                } else {
                    badge.className = 'text-[11px] bg-amber-500/15 text-amber-300 border border-amber-500/30 px-2.5 py-0.5 rounded-full font-mono font-semibold';
                    badge.textContent = 'Metadata-tilstand (ingen LLM-nøgle)';
                    badge.title = 'Ingen LLM API-nøgle aktiv — Opdag bruger kun OpenLibrary/Goodreads-metadata og simpel filtrering. Tilføj en nøgle under Admin → Smagsprofil for AI-reranking.';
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
                        if (target && target.status === 'failed') {
                            _setBanner(`Opdag-kørsel fejlede: ${target.error || target.stage || 'ukendt fejl'}`, 'err');
                        } else if (target && target.result_meta && target.result_meta.status === 'partial_error') {
                            _setBanner('Midlertidig LLM-fejl — eksisterende anbefalinger er bevaret.', 'warn');
                        } else {
                            _setBanner(target && target.stage ? target.stage : 'Opdag-kørsel færdig — feedet er opdateret!', 'ok');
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

    function _openHuntModal(hunt = null) {
        const modal = document.getElementById('discovery-hunt-modal');
        if (!modal) return;
        document.getElementById('discovery-hunt-modal-title').textContent = hunt ? 'Redigér bog-jagt' : 'Ny bog-jagt';
        document.getElementById('hunt-form-id').value = hunt ? String(hunt.id) : '';
        document.getElementById('hunt-form-name').value = hunt ? (hunt.name || '') : '';
        document.getElementById('hunt-form-description').value = hunt ? (hunt.description || '') : '';
        document.getElementById('hunt-form-authors').value = hunt ? (hunt.seed_authors || []).join(', ') : '';
        document.getElementById('hunt-form-shelves').value = hunt ? (hunt.seed_shelves || []).join(', ') : '';
        document.getElementById('hunt-form-languages').value = hunt ? (hunt.languages || ['da', 'en']).join(', ') : 'da, en';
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

    function _renderTasteState(data) {
        const countsEl = document.getElementById('disc-signal-counts');
        const summaryEl = document.getElementById('disc-taste-core-summary');
        const listEl = document.getElementById('disc-hypotheses-list');
        const decayEl = document.getElementById('disc-time-decay-toggle');
        if (decayEl) decayEl.checked = !!data.enable_time_decay_beta;

        const c = data.signal_counts || {};
        if (countsEl) {
            countsEl.innerHTML = [
                `<span title="Goodreads 5★-bøger (vægt 2.0) — fungerer altid som permanent kerne-anker i din smagsprofil." class="px-2 py-0.5 rounded-full bg-amber-500/15 text-amber-300 border border-amber-500/30 font-mono text-[10px]">5★ Favoritter: ${c.favorite || 0}</span>`,
                `<span title="Goodreads 4★-bøger (vægt 1.0) — stærke positive smagssignaler." class="px-2 py-0.5 rounded-full bg-emerald-500/15 text-emerald-300 border border-emerald-500/30 font-mono text-[10px]">4★ Likes: ${c.like || 0}</span>`,
                `<span title="Goodreads 1–2★-bøger og bøger du har afvist i Opdag — bruges til at opdage dealbreakers." class="px-2 py-0.5 rounded-full bg-red-500/15 text-red-300 border border-red-500/30 font-mono text-[10px]">Dislikes: ${c.dislike || 0}</span>`,
                `<span title="Bøger stoppet ved 15–35 % uden fremgang i ≥ 60 dage (kan tilsidesættes nedenfor)." class="px-2 py-0.5 rounded-full bg-orange-500/15 text-orange-300 border border-orange-500/30 font-mono text-[10px]">Implicit DNF: ${c.dnf || 0}</span>`,
                `<span title="Antal gemte svar fra 'Kalibrér min smag (A/B)'." class="px-2 py-0.5 rounded-full bg-purple-500/15 text-purple-300 border border-purple-500/30 font-mono text-[10px]">A/B-svar: ${c.calibration || 0}</span>`,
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
            listEl.innerHTML = '<div class="text-slate-500 italic">Ingen hypoteser endnu.</div>';
            return;
        }
        listEl.innerHTML = hyps.map(h => {
            const polCls = h.polarity === 'like'
                ? 'bg-emerald-500/10 text-emerald-300 border-emerald-500/20'
                : h.polarity === 'dislike'
                    ? 'bg-red-500/10 text-red-300 border-red-500/20'
                    : 'bg-sky-500/10 text-sky-300 border-sky-500/20';
            const statusTxt = h.status === 'confirmed' ? 'Bekræftet' : (h.status === 'rejected' ? 'Afvist' : 'Udledt');
            return `<div class="flex items-start justify-between gap-3 bg-slate-900/70 border border-slate-800 rounded-lg px-3 py-2">
                <div class="space-y-1 min-w-0">
                    <div class="text-slate-200 leading-snug ${h.status === 'rejected' ? 'line-through opacity-60' : ''}">${escapeHtml(h.statement)}</div>
                    <div class="flex items-center gap-1.5 text-[10px] font-mono">
                        <span class="px-1.5 py-0.5 rounded border ${polCls}">${escapeHtml(h.polarity)}</span>
                        <span class="text-slate-500">${escapeHtml(statusTxt)}</span>
                    </div>
                </div>
                <div class="flex items-center gap-1 shrink-0">
                    <button type="button" data-hyp-action="confirm" data-hid="${escapeHtml(h.id)}" title="Bekræft"
                        class="px-2 py-1 bg-slate-800 hover:bg-emerald-500/20 text-emerald-300 rounded cursor-pointer">✓</button>
                    <button type="button" data-hyp-action="reject" data-hid="${escapeHtml(h.id)}" title="Afvis"
                        class="px-2 py-1 bg-slate-800 hover:bg-red-500/20 text-red-300 rounded cursor-pointer">✕</button>
                    <button type="button" data-hyp-action="edit" data-hid="${escapeHtml(h.id)}" data-stmt="${escapeHtml(h.statement)}" title="Redigér"
                        class="px-2 py-1 bg-slate-800 hover:bg-amber-500/20 text-amber-300 rounded cursor-pointer">✎</button>
                    <button type="button" data-hyp-action="delete" data-hid="${escapeHtml(h.id)}" title="Slet"
                        class="px-2 py-1 bg-slate-800 hover:bg-slate-700 text-slate-400 hover:text-red-300 rounded cursor-pointer">🗑</button>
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
                        if (rr && rr.status === 'error') {
                            statusEl.textContent = `Gemt (genberegning fejlede: ${rr.error || 'ukendt'})`;
                        } else if (rr && rr.status === 'not_configured') {
                            statusEl.textContent = 'Gemt (tilføj LLM-nøgle for genberegning).';
                        } else if (rr && rr.status === 'completed') {
                            statusEl.textContent = '✅ Gemt & smagsprofil opdateret!';
                        } else {
                            statusEl.textContent = 'Gemt!';
                        }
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
                listEl.innerHTML = '<div class="text-slate-500 italic">Ingen implicit DNF-signaler registreret endnu.</div>';
                return;
            }
            listEl.innerHTML = items.map(s => {
                const overridden = !!s.dnf_overridden;
                return `<div class="flex items-center justify-between gap-3 bg-slate-900/70 border border-slate-800 rounded-lg px-3 py-2">
                    <div class="min-w-0">
                        <div class="font-semibold text-slate-200 truncate ${overridden ? 'line-through opacity-60' : ''}">${escapeHtml(s.title)}</div>
                        <div class="text-[10px] text-slate-400 font-mono">${escapeHtml(s.author || '')} · Stoppet ved ${Math.round(Number(s.progress_pct || 0))} % · ${escapeHtml(s.signal_date || '')}</div>
                    </div>
                    <button type="button" data-dnf-key="${escapeHtml(s.signal_key)}" data-dnf-override="${overridden ? '0' : '1'}"
                        title="${overridden ? 'Aktivér igen som et implicit DNF-signal (negativt) i smagsprofilen.' : 'Ignorér dette DNF-signal i smagsprofilen (f.eks. hvis du blot holder en læsepause).'}"
                        class="px-2.5 py-1 rounded-lg border text-[11px] font-semibold cursor-pointer shrink-0 ${overridden ? 'bg-slate-800 text-slate-300 border-slate-700' : 'bg-orange-500/15 hover:bg-orange-500/25 text-orange-300 border-orange-500/30'}">
                        ${overridden ? 'Gendan DNF' : 'Tilsidesæt / Ikke DNF'}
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

    async function loadAdminDiscoverySection() {
        if (!document.getElementById('discovery-taste-admin-section')) return;
        try {
            const [cfgRes, tasteRes] = await Promise.all([
                fetch('/api/discovery/config'),
                fetch('/api/discovery/taste-summary'),
            ]);
            if (cfgRes.ok) {
                const cfg = await cfgRes.json();
                document.getElementById('disc-llm-base-url').value = cfg.llm_api_base_url || 'https://api.openai.com/v1';
                document.getElementById('disc-llm-model').value = cfg.llm_model || 'gpt-4o-mini';
                const llmHint = cfg.llm_key_source === 'disabled'
                    ? 'Deaktiveret (metadata-tilstand — gem ny nøgle for at aktivere)'
                    : cfg.llm_key_source === 'env'
                        ? `Fra miljøvariabel: ${cfg.llm_api_key_masked || 'konfigureret'}`
                        : (cfg.llm_api_key_masked ? `Gemt nøgle: ${cfg.llm_api_key_masked}` : 'Ingen nøgle gemt');
                document.getElementById('disc-llm-key-hint').textContent = llmHint;
                const hcHint = cfg.hardcover_token_source === 'disabled'
                    ? 'Deaktiveret (ryddet — gem ny token for at aktivere)'
                    : cfg.hardcover_token_source === 'env'
                        ? `Fra miljøvariabel: ${cfg.hardcover_token_masked || 'konfigureret'}`
                        : (cfg.hardcover_token_masked ? `Gemt token: ${cfg.hardcover_token_masked}` : 'Ikke konfigureret');
                document.getElementById('disc-hc-key-hint').textContent = hcHint;
                document.getElementById('disc-blocked-authors').value = (cfg.blocked_authors || []).join(', ');
                document.getElementById('disc-blocked-genres').value = (cfg.blocked_genres || []).join(', ');
            }
            if (tasteRes.ok) {
                _renderTasteState(await tasteRes.json());
            }
            await loadDnfSignalsAdmin();
        } catch (err) {
            console.error('Kunne ikke indlæse discovery admin:', err);
        }
    }

    async function loadDiscoveryTab() {
        await loadHunts();
        await loadActiveFeed();
    }

    window.loadDiscoveryTab = loadDiscoveryTab;
    window.loadAdminDiscoverySection = loadAdminDiscoverySection;

    function _renderCalibrationModal() {
        const box = document.getElementById('disc-cal-cards');
        if (!box) return;
        box.innerHTML = state.calibrationQuestions.map((q, idx) => {
            const cur = state.calibrationChoices[idx] || {};
            const btnCls = (val) => cur.choice === val
                ? 'bg-amber-500 text-slate-950 border-amber-400 font-bold'
                : 'bg-slate-800 text-slate-200 border-slate-700 hover:bg-slate-700';
            return `<div class="bg-slate-950/70 border border-slate-800 rounded-xl p-4 space-y-3">
                <div class="text-[11px] font-bold uppercase tracking-wider text-amber-300">${escapeHtml(q.tested_axis)}</div>
                <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
                    <div class="p-3 rounded-lg bg-slate-900 border border-slate-800"><strong class="text-white">A:</strong> ${escapeHtml(q.premise_a)}</div>
                    <div class="p-3 rounded-lg bg-slate-900 border border-slate-800"><strong class="text-white">B:</strong> ${escapeHtml(q.premise_b)}</div>
                </div>
                <div class="flex flex-wrap gap-2">
                    ${[['A', 'A'], ['B', 'B'], ['both', 'Begge'], ['neither', 'Ingen af dem']].map(([v, lbl]) =>
                        `<button type="button" data-cal-idx="${idx}" data-cal-choice="${v}"
                            class="px-3 py-1 rounded-lg border text-xs cursor-pointer transition-colors ${btnCls(v)}">${lbl}</button>`
                    ).join('')}
                </div>
                <input type="text" data-cal-note="${idx}" value="${escapeHtml(cur.optional_note || '')}"
                    placeholder="Valgfri kort note..."
                    class="w-full px-3 py-1.5 bg-slate-900 border border-slate-700/80 rounded-lg text-xs text-slate-200">
            </div>`;
        }).join('');

        box.querySelectorAll('button[data-cal-choice]').forEach(btn => {
            btn.addEventListener('click', () => {
                const idx = Number(btn.getAttribute('data-cal-idx'));
                state.calibrationChoices[idx] = state.calibrationChoices[idx] || {};
                state.calibrationChoices[idx].choice = btn.getAttribute('data-cal-choice');
                _renderCalibrationModal();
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
                _updatePillStyles();
                loadActiveFeed();
            });
        });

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

        const syncBtn = document.getElementById('discovery-sync-signals-btn');
        if (syncBtn) syncBtn.addEventListener('click', async () => {
            syncBtn.disabled = true;
            _setBanner('Synkroniserer ratings, DNF og Want-to-Read...', 'info');
            try {
                const r = await fetch('/api/discovery/sync-signals', { method: 'POST' });
                const data = await r.json().catch(() => ({}));
                if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
                _setBanner(`Synkroniseret: ${data.rated_synced || 0} ratings, ${data.dnf_synced || 0} DNF, ${data.tbr_synced || 0} TBR.`, 'ok');
                await loadActiveFeed();
            } catch (err) {
                _setBanner(`Fejl under synkronisering: ${err.message}`, 'err');
            } finally {
                syncBtn.disabled = false;
            }
        });

        const runBtn = document.getElementById('discovery-run-btn');
        if (runBtn) runBtn.addEventListener('click', async () => {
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
                if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
                _closeHuntModal();
                state.activeMode = 'hunt';
                state.activeHuntId = data.id;
                await loadHunts();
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
                if (statusEl) statusEl.textContent = '✅ AI-konfiguration gemt!';
                await loadAdminDiscoverySection();
            } catch (err) {
                if (statusEl) statusEl.textContent = `Fejl: ${err.message}`;
            }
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
                    statusEl.textContent = rr.status === 'not_configured'
                        ? 'Gemt (tilføj LLM-nøgle for genberegning).'
                        : (rr.status === 'error' ? `Genberegning fejlede: ${rr.error || 'ukendt'}` : 'Opdateret!');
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
                if (statusEl) statusEl.textContent = rr.status === 'completed' ? '✅ Smagsprofil opdateret!' : (rr.status || 'Klar');
            } catch (err) {
                if (statusEl) statusEl.textContent = `Fejl: ${err.message}`;
            } finally {
                recomputeBtn.disabled = false;
            }
        });

        // A/B Calibration Modal
        const calModal = document.getElementById('discovery-calibration-modal');
        const closeCal = () => calModal && calModal.classList.add('hidden');
        const calOpenBtn = document.getElementById('disc-calibrate-btn');
        if (calOpenBtn) calOpenBtn.addEventListener('click', async () => {
            calModal.classList.remove('hidden');
            const box = document.getElementById('disc-cal-cards');
            const st = document.getElementById('disc-cal-status');
            st.textContent = '';
            box.innerHTML = '<div class="text-slate-400 italic py-4 text-center">Genererer 3–5 A/B-kort ud fra din smagsprofil...</div>';
            try {
                const r = await fetch('/api/discovery/calibration/generate', { method: 'POST' });
                const data = await r.json();
                if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
                if (data.status === 'not_configured') {
                    box.innerHTML = '<div class="text-amber-300 py-4">Konfigurér en LLM-API-nøgle ovenfor for at generere A/B-kalibreringskort.</div>';
                    return;
                }
                state.calibrationQuestions = data.questions || [];
                state.calibrationChoices = {};
                _renderCalibrationModal();
            } catch (err) {
                box.innerHTML = `<div class="text-red-400 py-4">Kunne ikke generere A/B-kort: ${escapeHtml(err.message)}</div>`;
            }
        });
        const calClose = document.getElementById('disc-cal-close-btn');
        if (calClose) calClose.addEventListener('click', closeCal);
        const calCancel = document.getElementById('disc-cal-cancel-btn');
        if (calCancel) calCancel.addEventListener('click', closeCal);

        const calSubmit = document.getElementById('disc-cal-submit-btn');
        if (calSubmit) calSubmit.addEventListener('click', async () => {
            const st = document.getElementById('disc-cal-status');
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
                st.textContent = 'Vælg mindst ét A/B-svar før du gemmer.';
                return;
            }
            calSubmit.disabled = true;
            try {
                const r = await fetch('/api/discovery/calibration/respond', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ responses }),
                });
                const data = await r.json();
                if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
                closeCal();
                await loadAdminDiscoverySection();
            } catch (err) {
                st.textContent = `Fejl: ${err.message}`;
            } finally {
                calSubmit.disabled = false;
            }
        });
    }

    document.addEventListener('DOMContentLoaded', initDiscovery);
})();
