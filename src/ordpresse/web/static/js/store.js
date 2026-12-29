/**
 * Plugin Store, Mirror Authority, Live Search, & Book Archive Controller
 */

async function loadStoreMirrors(forceRefresh = false) {
    const mirrorsContainer = document.getElementById('mirrors-container');
    const mirrorCacheBadge = document.getElementById('mirror-cache-badge');
    if (!mirrorsContainer) return;

    try {
        if (mirrorCacheBadge) mirrorCacheBadge.textContent = forceRefresh ? 'Måler...' : 'Indlæser...';
        const url = forceRefresh ? '/api/v1/store/mirrors?refresh=true' : '/api/v1/store/mirrors';
        const res = await fetch(url);
        if (!res.ok) throw new Error('Kunne ikke hente spejle');
        const data = await res.json();

        if (mirrorCacheBadge) mirrorCacheBadge.textContent = `TTL: ${data.ttl_seconds || 3600}s`;
        mirrorsContainer.innerHTML = '';

        const sourceGroups = [
            {
                key: 'libgen',
                title: '📚 LibGen Spejle',
                badge: 'Primær · HTML',
                badgeClass: 'text-emerald-400 bg-emerald-500/10 border-emerald-500/20',
            },
            {
                key: 'welib',
                title: '📘 WeLib',
                badge: 'Fallback',
                badgeClass: 'text-sky-400 bg-sky-500/10 border-sky-500/20',
            },
            {
                key: 'gutenberg',
                title: '🏛️ Project Gutenberg',
                badge: 'Åbent API',
                badgeClass: 'text-amber-300 bg-amber-500/10 border-amber-500/20',
            },
            {
                key: 'archive',
                title: '🗄️ Internet Archive',
                badge: 'Åbent API',
                badgeClass: 'text-teal-300 bg-teal-500/10 border-teal-500/20',
            },
            {
                key: 'annas',
                title: "🔍 Anna's Archive",
                badge: 'Sekundær',
                badgeClass: 'text-blue-400 bg-blue-500/10 border-blue-500/20',
            },
        ];

        const healthMap = {};
        const shortLabels = {
            libgen: 'LibGen',
            welib: 'WeLib',
            gutenberg: 'Gutenberg',
            archive: 'Archive',
            annas: 'Anna',
        };
        const statusBar = document.getElementById('book-search-mirror-status');

        sourceGroups.forEach(group => {
            const list = (data.sources && data.sources[group.key]) || [];
            const hasCleanOnline = list.some(m => m.healthy !== false && !m.ddos_guard);
            const hasDdgOnly = !hasCleanOnline && list.some(m => m.healthy !== false && m.ddos_guard);
            healthMap[group.key] = hasCleanOnline ? 'online' : (hasDdgOnly ? 'ddg' : 'offline');

            const card = document.createElement('div');
            card.className = 'p-3.5 rounded-xl hairline-box space-y-2';
            card.innerHTML = `
                <div class="flex items-center justify-between gap-2">
                    <strong class="text-[#EFECE6] text-xs font-semibold">${escapeHtml(group.title)}</strong>
                    <span class="text-[10px] px-1.5 py-0.5 rounded border whitespace-nowrap ${group.badgeClass}">${escapeHtml(group.badge)}</span>
                </div>
                <div class="space-y-1.5 pt-1">
                    ${list.map(m => {
                        const safeUrl = safeHttpUrl(m.url);
                        const isHealthy = m.healthy !== false;
                        const dot = isHealthy
                            ? '<span class="text-[#8DC3A5]" title="Online">●</span>'
                            : '<span class="text-red-400" title="Offline">○</span>';
                        return `
                        <div class="flex items-center justify-between gap-2 text-[11px]">
                            <div class="flex items-center gap-1.5 min-w-0">
                                ${dot}
                                ${safeUrl ? `<a href="${escapeHtml(safeUrl)}" target="_blank" rel="noopener" class="${isHealthy ? 'text-[#C4B5E0] underline decoration-[#9C89C4]/40' : 'text-[#7D766D] underline'} font-mono truncate">${escapeHtml(m.url)}</a>` : `<span class="text-[#9E978D] font-mono truncate">${escapeHtml(m.url)}</span>`}
                            </div>
                            <div class="flex items-center gap-1.5 shrink-0">
                                ${m.ddos_guard ? '<span class="text-[9px] bg-[#D4A359]/15 text-[#D4A359] border border-[#D4A359]/30 px-1 rounded">DDG</span>' : ''}
                                <span class="${isHealthy ? 'text-[#9E978D]' : 'text-red-400/80'} font-mono">${isHealthy ? `${escapeHtml(m.latency_ms)} ms` : 'offline'}</span>
                            </div>
                        </div>
                    `;
                    }).join('') || '<div class="text-[#7D766D] italic">Ingen aktive spejle fundet</div>'}
                </div>
            `;
            mirrorsContainer.appendChild(card);
        });

        window._mirrorHealthMap = healthMap;
        window._storeMirrorsLoaded = true;
        if (statusBar) {
            statusBar.innerHTML = '<span class="text-[#7D766D] mr-0.5">Kildestatus:</span>' + sourceGroups.map(group => {
                const state = healthMap[group.key] || 'offline';
                const label = shortLabels[group.key] || group.key;
                if (state === 'online') {
                    return `<span class="px-1.5 py-0.5 rounded-md bg-[#6BA384]/15 text-[#8DC3A5] border border-[#6BA384]/30 font-mono" data-tip="${escapeHtml(label)} er online">● ${escapeHtml(label)}</span>`;
                }
                if (state === 'ddg') {
                    return `<span class="px-1.5 py-0.5 rounded-md bg-[#D4A359]/15 text-[#D4A359] border border-[#D4A359]/30 font-mono" data-tip="${escapeHtml(label)} er bag DDoS-Guard/CAPTCHA">◐ ${escapeHtml(label)} DDG</span>`;
                }
                return `<span class="px-1.5 py-0.5 rounded-md bg-[#1A1815] text-[#7D766D] border border-[#2C2823] font-mono" data-tip="${escapeHtml(label)} er offline">○ ${escapeHtml(label)}</span>`;
            }).join('');
        }
    } catch (err) {
        if (mirrorsContainer) mirrorsContainer.innerHTML = `<div class="p-3 text-red-400 sm:col-span-2 lg:col-span-3">Fejl ved hentning af spejle: ${escapeHtml(err.message)}</div>`;
        if (mirrorCacheBadge) mirrorCacheBadge.textContent = 'Fejl';
    }
}
window.loadStoreMirrors = loadStoreMirrors;

window._lastBookSearchResults = [];

function _formatBookPagesText(pages, isEstimated) {
    const n = Number(pages);
    if (!Number.isFinite(n) || n <= 0) return '';
    return `${isEstimated ? '~' : ''}${Math.round(n)} s.`;
}

window.loadBookSearchDetails = async function (idx, forceRefresh = false) {
    const b = (window._lastBookSearchResults || [])[idx];
    const panel = document.getElementById(`book-details-panel-${idx}`);
    if (!b || !panel) return;

    if (!forceRefresh && !panel.classList.contains('hidden') && panel.dataset.loaded === '1') {
        panel.classList.add('hidden');
        return;
    }

    panel.classList.remove('hidden');
    if (!forceRefresh && panel.dataset.loaded === '1') {
        return;
    }

    panel.innerHTML = '<div class="text-[11px] text-[#9E978D] italic py-1">Henter beriget metadata (Google Books / Open Library)...</div>';

    try {
        const params = new URLSearchParams();
        if (b.md5) params.set('md5', b.md5);
        if (b.title) params.set('title', b.title);
        if (b.author) params.set('author', b.author);
        if (b.isbn) params.set('isbn', b.isbn);
        if (b.year) params.set('year', String(b.year));
        if (b.language || b.lang) params.set('lang', b.language || b.lang);
        if (b.publisher) params.set('publisher', b.publisher);
        if (b.pages) params.set('pages', String(b.pages));
        if (b.series) params.set('series', b.series);
        if (forceRefresh) params.set('refresh', 'true');

        const res = await fetch(`/api/v1/store/book-details?${params.toString()}`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        const meta = data.metadata || {};

        Object.keys(meta).forEach(k => {
            if (['md5', 'format', 'extension', 'size', 'download', 'download_page', 'mirror'].includes(k)) return;
            const v = meta[k];
            if (v !== undefined && v !== null && v !== '') {
                b[k] = v;
            }
        });
        b.enriched = true;

        // Update parent row summary (pages & year)
        const rowPagesEl = document.getElementById(`book-row-pages-${idx}`);
        if (rowPagesEl) {
            const pTxt = _formatBookPagesText(b.pages, b.pages_estimated);
            rowPagesEl.innerHTML = pTxt ? `Sidetal: <span class="text-[#CFC9BF]">${escapeHtml(pTxt)}</span>` : '';
        }
        const rowYearEl = document.getElementById(`book-row-year-${idx}`);
        if (rowYearEl && b.year) {
            rowYearEl.textContent = `(${b.year})`;
        }

        const safeCover = safeHttpUrl(b.cover);
        let coverProxySrc = '';
        if (safeCover || b.isbn || b.md5 || b.title) {
            const coverParams = new URLSearchParams();
            if (b.md5) coverParams.set('md5', b.md5);
            if (b.isbn) coverParams.set('isbn', b.isbn);
            if (safeCover) coverParams.set('url', safeCover);
            if (b.title) coverParams.set('title', b.title);
            if (b.author) coverParams.set('author', b.author);
            coverProxySrc = `/api/v1/store/book-cover?${coverParams.toString()}`;
        }
        const pagesTxt = _formatBookPagesText(b.pages, b.pages_estimated);
        const sources = Array.isArray(data.sources) && data.sources.length ? data.sources : (Array.isArray(b.metadata_sources) ? b.metadata_sources : []);
        const subjects = Array.isArray(b.subjects) ? b.subjects : [];

        panel.dataset.loaded = '1';
        panel.innerHTML = `
            <div class="flex flex-col sm:flex-row gap-3.5 text-[11px] hairline-box rounded-xl p-3">
                ${coverProxySrc ? `<img src="${escapeHtml(coverProxySrc)}" alt="" onerror="this.style.display='none'" class="w-16 h-24 object-cover rounded-lg border border-[#2C2823] shrink-0 self-start">` : ''}
                <div class="flex-1 space-y-2 min-w-0">
                    ${b.description ? `<p class="text-[#CFC9BF] leading-relaxed">${escapeHtml(b.description)}</p>` : '<p class="text-[#7D766D] italic">Ingen beskrivelse fundet for denne udgave.</p>'}
                    <div class="grid grid-cols-2 sm:grid-cols-3 gap-x-4 gap-y-1.5 text-[11px] text-[#9E978D]">
                        <div><span class="text-[#7D766D]">Sidetal:</span> <span class="text-[#EFECE6]">${pagesTxt ? escapeHtml(pagesTxt + (b.pages_estimated ? ' (katalog)' : '')) : '-'}</span></div>
                        <div><span class="text-[#7D766D]">Forlag:</span> <span class="text-[#EFECE6]">${b.publisher ? escapeHtml(b.publisher) : '-'}</span></div>
                        <div><span class="text-[#7D766D]">Udgivet:</span> <span class="text-[#EFECE6]">${b.year ? escapeHtml(String(b.year)) : '-'}</span></div>
                        <div><span class="text-[#7D766D]">ISBN:</span> <span class="text-[#EFECE6] font-mono">${b.isbn ? escapeHtml(b.isbn) : '-'}</span></div>
                        <div><span class="text-[#7D766D]">Serie:</span> <span class="text-[#EFECE6]">${b.series ? escapeHtml(b.series) : '-'}</span></div>
                        <div><span class="text-[#7D766D]">Vurdering:</span> <span class="text-[#EFECE6]">${b.rating ? escapeHtml(String(b.rating)) : '-'}</span></div>
                    </div>
                    ${subjects.length ? `<div class="flex flex-wrap gap-1 pt-0.5">${subjects.map(s => `<span class="px-1.5 py-0.5 bg-[#221F1B] text-[#CFC9BF] border border-[#2C2823] rounded text-[10px]">${escapeHtml(s)}</span>`).join('')}</div>` : ''}
                    <div class="flex flex-wrap items-center justify-between gap-2 pt-1 border-t border-[#2C2823]">
                        <div class="flex items-center gap-2 text-[10px] text-[#7D766D]">
                            <span>Kilder: ${sources.length ? escapeHtml(sources.join(', ')) : 'kun basisdata'}</span>
                            ${data.cached ? '<span class="px-1.5 py-0.5 bg-[#6BA384]/15 text-[#8DC3A5] border border-[#6BA384]/30 rounded">Cache</span>' : ''}
                        </div>
                        <button type="button" data-action="book-details-refresh" data-book-idx="${idx}"
                            class="px-2 py-0.5 bg-[#221F1B] text-[#CFC9BF] border border-[#2C2823] rounded text-[10px] cursor-pointer">
                            ↻ Genindlæs metadata
                        </button>
                    </div>
                </div>
            </div>
        `;
    } catch (err) {
        panel.innerHTML = `<div class="text-[11px] text-red-400 py-1">Kunne ikke hente ekstra metadata: ${escapeHtml(err.message)}</div>`;
    }
};

window._archivedBookMd5s = window._archivedBookMd5s || new Set();
window._lastBookSearchQuery = window._lastBookSearchQuery || '';
window._lastBookSearchLatency = null;
window._lastBookSearchSourcesUsed = window._lastBookSearchSourcesUsed || [];
window._lastBookSearchSourceStatus = window._lastBookSearchSourceStatus || {};

const _BOOK_SOURCE_BADGES = {
    libgen: { label: 'LibGen', cls: 'bg-emerald-500/10 text-emerald-300 border-emerald-500/25' },
    welib: { label: 'WeLib', cls: 'bg-sky-500/10 text-sky-300 border-sky-500/25' },
    gutenberg: { label: 'Gutenberg', cls: 'bg-amber-500/10 text-amber-300 border-amber-500/25' },
    archive: { label: 'Archive', cls: 'bg-teal-500/10 text-teal-300 border-teal-500/25' },
    annas: { label: 'Anna', cls: 'bg-blue-500/10 text-blue-300 border-blue-500/25' },
};

const _SOURCE_STATUS_LABELS = {
    ddg: 'DDG-beskyttet',
    offline: 'offline',
    timeout: 'timeout',
    error: 'fejl',
    skipped_format: 'understøtter ikke formatet',
    skipped_category: 'understøtter ikke kategorien',
    empty: '0 hits',
};

function _getActiveSearchFilterLabels() {
    const labels = [];
    const catEl = document.getElementById('book-search-category');
    const langEl = document.getElementById('book-search-language');
    const fmtEl = document.getElementById('book-search-format');
    const srcEl = document.getElementById('book-search-source');
    if (catEl && catEl.value && catEl.value !== 'all_books') {
        labels.push(catEl.options[catEl.selectedIndex]?.text || catEl.value);
    }
    if (langEl && langEl.value && langEl.value !== 'all') {
        labels.push(langEl.options[langEl.selectedIndex]?.text || langEl.value);
    }
    if (fmtEl && fmtEl.value && fmtEl.value !== 'all') {
        labels.push(fmtEl.options[fmtEl.selectedIndex]?.text || fmtEl.value.toUpperCase());
    }
    if (srcEl && srcEl.value && srcEl.value !== 'all') {
        labels.push(srcEl.options[srcEl.selectedIndex]?.text || srcEl.value);
    }
    return labels;
}

function updateResetFiltersButton() {
    const btn = document.getElementById('book-search-reset-filters-btn');
    if (!btn) return;
    const active = _getActiveSearchFilterLabels().length > 0;
    btn.classList.toggle('hidden', !active);
}

function resetBookSearchFilters(rerun = false) {
    const catEl = document.getElementById('book-search-category');
    const langEl = document.getElementById('book-search-language');
    const fmtEl = document.getElementById('book-search-format');
    const srcEl = document.getElementById('book-search-source');
    if (catEl) catEl.value = 'all_books';
    if (langEl) langEl.value = 'all';
    if (fmtEl) fmtEl.value = 'all';
    if (srcEl) srcEl.value = 'all';
    try {
        localStorage.removeItem('ordpresse_search_cat');
        localStorage.removeItem('ordpresse_search_lang');
        localStorage.removeItem('ordpresse_search_fmt');
        localStorage.removeItem('ordpresse_search_source');
    } catch (e) { }
    updateResetFiltersButton();
    const input = document.getElementById('book-search-input');
    if (rerun && input && input.value && input.value.trim()) {
        window.runBookSearch(input.value);
    }
}

window.renderBookSearchResults = function () {
    const bookSearchResultsBox = document.getElementById('book-search-results-box');
    const bookSearchCount = document.getElementById('book-search-count');
    const bookSearchLatency = document.getElementById('book-search-latency');
    const bookSearchResultsList = document.getElementById('book-search-results-list');
    const fmtSelect = document.getElementById('book-search-format');
    if (!bookSearchResultsList) return;

    const results = Array.isArray(window._lastBookSearchResults) ? window._lastBookSearchResults : [];
    const fmtFilter = (fmtSelect ? fmtSelect.value : 'all').toLowerCase();
    const fmtTokens = fmtFilter === 'all'
        ? []
        : fmtFilter.split(',').map(s => s.trim().replace(/^\./, '')).filter(Boolean);
    const filtered = results
        .map((b, origIdx) => ({ b, origIdx }))
        .filter(({ b }) => {
            if (fmtTokens.length === 0) return true;
            const fmt = String(b.format || '').toLowerCase();
            return fmtTokens.includes(fmt);
        });

    const fmtDisplay = fmtFilter === 'all'
        ? ''
        : fmtFilter.split(',').map(s => s.trim().replace(/^\./, '').toUpperCase()).filter(Boolean).join(' / ');

    if (bookSearchCount) {
        const q = window._lastBookSearchQuery || '';
        const unit = results.length === 1 ? 'bog' : 'bøger';
        if (fmtFilter === 'all') {
            bookSearchCount.textContent = `Fundet ${results.length} ${unit} for "${q}"`;
        } else if (filtered.length === results.length) {
            bookSearchCount.textContent = `Fundet ${results.length} ${unit} (${fmtDisplay}) for "${q}"`;
        } else {
            bookSearchCount.textContent = `Viser ${filtered.length} af ${results.length} resultater (${fmtDisplay}) for "${q}"`;
        }
    }
    if (bookSearchLatency && window._lastBookSearchLatency !== null) {
        const srcList = Array.isArray(window._lastBookSearchSourcesUsed) && window._lastBookSearchSourcesUsed.length
            ? ` · ${window._lastBookSearchSourcesUsed.map(s => (_BOOK_SOURCE_BADGES[s] && _BOOK_SOURCE_BADGES[s].label) || s).join(', ')}`
            : '';
        bookSearchLatency.textContent = `⚡ ${window._lastBookSearchLatency} ms${srcList}`;
    }

    if (filtered.length === 0) {
        const activeFilters = _getActiveSearchFilterLabels();
        const statusMap = window._lastBookSearchSourceStatus || {};
        const statusHints = Object.entries(statusMap)
            .filter(([, st]) => st && st !== 'ok' && st !== 'empty')
            .map(([src, st]) => {
                const label = (_BOOK_SOURCE_BADGES[src] && _BOOK_SOURCE_BADGES[src].label) || src;
                return `${label}: ${_SOURCE_STATUS_LABELS[st] || st}`;
            });
        const filterNote = activeFilters.length
            ? `<div class="text-[11px] text-amber-300/90 mt-1">Aktive filtre: ${escapeHtml(activeFilters.join(' · '))}</div>`
            : '';
        const statusNote = statusHints.length
            ? `<div class="text-[11px] text-[#7D766D] mt-1">${escapeHtml(statusHints.join(' · '))}</div>`
            : '';
        const resetCta = activeFilters.length
            ? '<button type="button" data-action="reset-filters-search" class="mt-2.5 px-3 py-1 bg-[#D4A359]/15 text-[#D4A359] border border-[#D4A359]/35 rounded-lg text-[11px] font-medium cursor-pointer">✕ Nulstil filtre og søg igen</button>'
            : '';
        const baseMsg = results.length === 0
            ? 'Ingen bøger fundet for denne søgning.'
            : `Ingen ${escapeHtml(fmtDisplay)}-resultater fundet for denne søgning.`;
        bookSearchResultsList.innerHTML = `<div class="p-5 text-center text-[#9E978D]">${baseMsg}${filterNote}${statusNote}${resetCta}</div>`;
    } else {
        bookSearchResultsList.innerHTML = filtered.map(({ b, origIdx }) => {
        const safeDlPage = safeHttpUrl(b.download_page);
        const pagesTxt = _formatBookPagesText(b.pages, b.pages_estimated);
        const inArchive = b.md5 && window._archivedBookMd5s && window._archivedBookMd5s.has(String(b.md5).toLowerCase());
        const isEpubHit = (b.format || 'epub').toLowerCase() === 'epub';
        const actionBtn = inArchive
            ? `<button type="button" data-tab-switch="tab-archive" data-subtab="books" class="px-2.5 py-1.5 min-h-[34px] bg-[#6BA384]/20 text-[#8DC3A5] border border-[#6BA384]/40 rounded text-[11px] font-semibold cursor-pointer flex items-center gap-1" data-tip="Bogen ligger allerede i dit bogarkiv og OPDS"><span>✓</span><span>I arkivet</span></button>`
            : (b.md5
                ? `<button type="button" data-action="queue-download" data-book-idx="${origIdx}" class="px-2.5 py-1.5 min-h-[34px] bg-[#6BA384]/15 text-[#8DC3A5] border border-[#6BA384]/35 rounded text-[11px] font-medium cursor-pointer flex items-center gap-1" data-tip="Hent bogen i baggrunden til centralt arkiv og OPDS"><span>⬇</span><span>Hent til arkiv</span></button>`
                : '');
        const pdfBtn = (b.md5 && isEpubHit)
            ? `<button type="button" data-action="queue-download-pdf" data-book-idx="${origIdx}" class="px-2.5 py-1.5 min-h-[34px] bg-[#D4A359]/15 text-[#D4A359] border border-[#D4A359]/35 rounded text-[11px] font-medium cursor-pointer flex items-center gap-1" data-tip="Hent bogen og konvertér direkte til Kindle-optimeret PDF i baggrunden"><span>📄</span><span>Hent som PDF</span></button>`
            : '';
        const srcKey = String(b.source || '').toLowerCase();
        const srcMeta = _BOOK_SOURCE_BADGES[srcKey];
        const srcBadge = srcMeta
            ? `<span class="px-1.5 py-0.5 rounded font-mono text-[10px] border ${srcMeta.cls}">${escapeHtml(srcMeta.label)}</span>`
            : '';
        return `
        <div class="p-3.5 transition-colors">
            <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
                <div class="space-y-1 max-w-2xl">
                    <div class="flex items-center gap-2 flex-wrap">
                        <span class="font-semibold text-[#EFECE6] text-xs">${escapeHtml(b.title)}</span>
                        <span id="book-row-year-${origIdx}" class="text-[#9E978D] text-[11px]">${b.year ? `(${escapeHtml(b.year)})` : ''}</span>
                    </div>
                    <div class="flex flex-wrap items-center gap-x-3 text-[11px] text-[#9E978D]">
                        <span>Forfatter: <strong class="text-[#CFC9BF]">${escapeHtml(b.author)}</strong></span>
                        ${b.language ? `<span>Sprog: <span class="text-[#CFC9BF]">${escapeHtml(b.language)}</span></span>` : ''}
                        <span id="book-row-pages-${origIdx}">${pagesTxt ? `Sidetal: <span class="text-[#CFC9BF]">${escapeHtml(pagesTxt)}</span>` : ''}</span>
                        ${b.size ? `<span>Størrelse: <span class="text-[#CFC9BF]">${escapeHtml(b.size)}</span></span>` : ''}
                        ${b.series ? `<span>Serie: <span class="text-[#CFC9BF]">${escapeHtml(b.series)}</span></span>` : ''}
                        ${b.isbn ? `<span>ISBN: <span class="text-[#CFC9BF] font-mono">${escapeHtml(b.isbn)}</span></span>` : ''}
                    </div>
                </div>
                <div class="flex flex-wrap items-center gap-2 self-start sm:self-center shrink-0">
                    ${srcBadge}
                    <span class="px-2 py-0.5 rounded font-mono text-[10px] font-semibold ${b.format === 'epub' ? 'bg-[#6BA384]/15 text-[#8DC3A5] border border-[#6BA384]/35' : 'bg-[#221F1B] text-[#CFC9BF] border border-[#2C2823]'}">${escapeHtml((b.format || 'epub').toUpperCase())}</span>
                    <button type="button" data-action="book-details" data-book-idx="${origIdx}" class="px-2.5 py-1.5 min-h-[34px] bg-[#221F1B] text-[#EFECE6] border border-[#2C2823] rounded text-[11px] font-medium cursor-pointer">Detaljer</button>
                    ${actionBtn}
                    ${pdfBtn}
                    ${safeDlPage ? `<a href="${escapeHtml(safeDlPage)}" target="_blank" rel="noopener" class="px-2.5 py-1.5 min-h-[34px] inline-flex items-center bg-[#9C89C4]/15 text-[#C4B5E0] border border-[#9C89C4]/35 rounded text-[11px] font-medium" data-tip="Åbn spejlside">↗</a>` : ''}
                </div>
            </div>
            <div id="book-details-panel-${origIdx}" class="hidden mt-3"></div>
        </div>
    `;
    }).join('');
    }

    if (bookSearchResultsBox) bookSearchResultsBox.classList.remove('hidden');

    if (!bookSearchResultsList.dataset.bound) {
        bookSearchResultsList.dataset.bound = '1';
        bookSearchResultsList.addEventListener('click', (ev) => {
            const btn = ev.target.closest('button[data-action]');
            if (!btn) return;
            const action = btn.dataset.action;
            if (action === 'reset-filters-search') {
                resetBookSearchFilters(true);
                return;
            }
            const idx = Number(btn.dataset.bookIdx);
            if (!Number.isInteger(idx)) return;
            if (action === 'book-details') {
                window.loadBookSearchDetails(idx, false);
            } else if (action === 'book-details-refresh') {
                window.loadBookSearchDetails(idx, true);
            } else if (action === 'queue-download') {
                window.queueBookDownload(idx, btn, '');
            } else if (action === 'queue-download-pdf') {
                window.queueBookDownload(idx, btn, 'pdf');
            }
        });
    }
};

window.runBookSearch = async function (query) {
    const bookSearchInput = document.getElementById('book-search-input');
    const bookSearchSubmitBtn = document.getElementById('book-search-submit-btn');
    const bookSearchResultsBox = document.getElementById('book-search-results-box');
    const bookSearchCount = document.getElementById('book-search-count');
    const bookSearchLatency = document.getElementById('book-search-latency');
    const bookSearchResultsList = document.getElementById('book-search-results-list');

    if (bookSearchInput) bookSearchInput.value = query;
    if (!query || !query.trim()) return;

    const categorySelect = document.getElementById('book-search-category');
    const category = categorySelect ? categorySelect.value : 'all_books';
    const langSelect = document.getElementById('book-search-language');
    const lang = langSelect ? langSelect.value : 'all';
    const sourceSelect = document.getElementById('book-search-source');
    const source = sourceSelect ? sourceSelect.value : 'all';
    const fmtSelect = document.getElementById('book-search-format');
    const fmtVal = fmtSelect ? fmtSelect.value : 'all';

    if (bookSearchResultsBox) bookSearchResultsBox.classList.remove('hidden');
    if (bookSearchCount) bookSearchCount.textContent = `Søger efter "${query}"...`;
    if (bookSearchLatency) bookSearchLatency.textContent = '';
    if (bookSearchResultsList) bookSearchResultsList.innerHTML = '<div class="p-4 text-center text-[#9E978D] italic">Søger over aktive kilder (LibGen / WeLib / Gutenberg / Archive / Anna)...</div>';
    if (bookSearchSubmitBtn) bookSearchSubmitBtn.disabled = true;

    const t0 = performance.now();
    try {
        let searchUrl = `/api/v1/store/search?q=${encodeURIComponent(query.trim())}&category=${encodeURIComponent(category)}`;
        if (lang && lang !== 'all') {
            searchUrl += `&lang=${encodeURIComponent(lang)}`;
        }
        if (source && source !== 'all') {
            searchUrl += `&source=${encodeURIComponent(source)}`;
        }
        if (fmtVal && fmtVal !== 'all') {
            searchUrl += `&ext=${encodeURIComponent(fmtVal)}`;
        }
        const res = await fetch(searchUrl);
        if (!res.ok) throw new Error('Søgning fejlede på serveren');
        const data = await res.json();
        const latency = Math.round(performance.now() - t0);

        const results = Array.isArray(data.results) ? data.results : [];
        window._lastBookSearchResults = results;
        window._lastBookSearchQuery = data.query || query.trim();
        window._lastBookSearchLatency = latency;
        window._lastBookSearchSourcesUsed = Array.isArray(data.sources_used) ? data.sources_used : [];
        window._lastBookSearchSourceStatus = (data.source_status && typeof data.source_status === 'object') ? data.source_status : {};
        window.renderBookSearchResults();
    } catch (err) {
        if (bookSearchCount) bookSearchCount.textContent = 'Fejl under søgning';
        if (bookSearchResultsList) bookSearchResultsList.innerHTML = `<div class="p-4 text-red-400">Fejl: ${escapeHtml(err.message)}</div>`;
    } finally {
        if (bookSearchSubmitBtn) bookSearchSubmitBtn.disabled = false;
    }
};

function updateOpdsUrl() {
    const opdsFeedUrlInput = document.getElementById('opds-feed-url-input');
    const opdsApiKeyInput = document.getElementById('opds-api-key-input');
    if (!opdsFeedUrlInput) return;

    const hostRadio = document.querySelector('input[name="opds-host-mode"]:checked');
    const baseHost = (hostRadio ? hostRadio.value : null) || window.location.origin;
    const keyVal = opdsApiKeyInput ? opdsApiKeyInput.value.trim() : '';

    if (keyVal) {
        opdsFeedUrlInput.value = `${baseHost}/opds?api_key=${encodeURIComponent(keyVal)}`;
        try {
            localStorage.setItem('ordpresse_api_key', keyVal);
        } catch (e) { }
    } else {
        opdsFeedUrlInput.value = `${baseHost}/opds`;
    }
}

window._archivedBooksList = window._archivedBooksList || [];
window._archivePage = 1;
const _ARCHIVE_PAGE_SIZE = 25;

window.renderBooksArchive = function () {
    const booksTbody = document.getElementById('books-tbody');
    const booksCountBadge = document.getElementById('books-count-badge');
    const booksStorageStat = document.getElementById('books-storage-stat');
    const paginationEl = document.getElementById('archive-pagination');
    const pageRangeEl = document.getElementById('archive-page-range');
    const pageLabelEl = document.getElementById('archive-page-label');
    const prevBtn = document.getElementById('archive-prev-page-btn');
    const nextBtn = document.getElementById('archive-next-page-btn');
    const filterInput = document.getElementById('archive-filter-input');
    const fmtSelect = document.getElementById('archive-format-filter');
    const sortSelect = document.getElementById('archive-sort-select');
    if (!booksTbody) return;

    const allBooks = Array.isArray(window._archivedBooksList) ? window._archivedBooksList : [];
    const booksTabBadge = document.getElementById('archive-books-tab-badge');
    if (booksTabBadge) {
        if (allBooks.length > 0) {
            booksTabBadge.textContent = String(allBooks.length);
            booksTabBadge.classList.remove('hidden');
        } else {
            booksTabBadge.classList.add('hidden');
        }
    }
    const totalBytes = allBooks.reduce((sum, b) => sum + (b.size_bytes || 0), 0);
    const totalMb = (totalBytes / (1024 * 1024)).toFixed(1);
    if (booksStorageStat) booksStorageStat.textContent = allBooks.length ? `Samlet størrelse: ${totalMb} MB` : '';

    if (allBooks.length === 0) {
        booksTbody.innerHTML = '<tr class="block sm:table-row"><td colspan="6" class="block sm:table-cell py-8 px-4 text-center text-[#7D766D] italic">Ingen bøger i arkivet endnu. Hent en bog via Anna Fetch på din e-bogslæser eller under Søg!</td></tr>';
        if (booksCountBadge) booksCountBadge.textContent = '0 bøger';
        if (paginationEl) paginationEl.classList.add('hidden');
        return;
    }

    const q = (filterInput ? filterInput.value : '').trim().toLowerCase();
    const fmtFilter = (fmtSelect ? fmtSelect.value : 'all').toLowerCase();
    const sortMode = sortSelect ? sortSelect.value : 'newest';

    let filtered = allBooks.filter(b => {
        if (fmtFilter !== 'all' && String(b.format || 'epub').toLowerCase() !== fmtFilter) {
            return false;
        }
        if (q) {
            const hay = `${b.title || ''} ${b.author || ''} ${b.filename || ''} ${b.format || ''}`.toLowerCase();
            return q.split(/\s+/).every(tok => hay.includes(tok));
        }
        return true;
    });

    if (sortMode === 'title') {
        filtered = [...filtered].sort((a, b) => String(a.title || '').localeCompare(String(b.title || ''), 'da'));
    } else if (sortMode === 'author') {
        filtered = [...filtered].sort((a, b) => {
            const cmp = String(a.author || '').localeCompare(String(b.author || ''), 'da');
            return cmp !== 0 ? cmp : String(a.title || '').localeCompare(String(b.title || ''), 'da');
        });
    } else if (sortMode === 'size_desc') {
        filtered = [...filtered].sort((a, b) => (b.size_bytes || 0) - (a.size_bytes || 0));
    }

    if (booksCountBadge) {
        const unit = allBooks.length === 1 ? 'bog' : 'bøger';
        if (filtered.length === allBooks.length) {
            booksCountBadge.textContent = `${allBooks.length} ${unit}`;
        } else {
            booksCountBadge.textContent = `Viser ${filtered.length} af ${allBooks.length} ${unit}`;
        }
    }

    if (filtered.length === 0) {
        booksTbody.innerHTML = '<tr class="block sm:table-row"><td colspan="6" class="block sm:table-cell py-8 px-4 text-center text-[#7D766D] italic">Ingen bøger matcher dit filter i arkivet.</td></tr>';
        if (paginationEl) paginationEl.classList.add('hidden');
        return;
    }

    const totalPages = Math.max(1, Math.ceil(filtered.length / _ARCHIVE_PAGE_SIZE));
    window._archivePage = Math.max(1, Math.min(totalPages, window._archivePage || 1));
    const startIdx = (window._archivePage - 1) * _ARCHIVE_PAGE_SIZE;
    const pageItems = filtered.slice(startIdx, startIdx + _ARCHIVE_PAGE_SIZE);

    if (paginationEl) {
        paginationEl.classList.toggle('hidden', filtered.length <= _ARCHIVE_PAGE_SIZE);
        if (pageRangeEl) pageRangeEl.textContent = `Viser ${startIdx + 1}–${startIdx + pageItems.length} af ${filtered.length}`;
        if (pageLabelEl) pageLabelEl.textContent = `Side ${window._archivePage} af ${totalPages}`;
        if (prevBtn) prevBtn.disabled = window._archivePage <= 1;
        if (nextBtn) nextBtn.disabled = window._archivePage >= totalPages;
    }

    booksTbody.innerHTML = pageItems.map(b => {
        const sizeStr = b.size_bytes ? (b.size_bytes > 1024 * 1024 ? `${(b.size_bytes / (1024 * 1024)).toFixed(1)} MB` : `${Math.round(b.size_bytes / 1024)} KB`) : '-';
        const fmt = (b.format || 'epub').toUpperCase();

        let dateStr = '-';
        if (b.downloaded_at) {
            try {
                const d = new Date(b.downloaded_at);
                dateStr = d.toLocaleDateString('da-DK', { day: '2-digit', month: 'short', year: 'numeric' });
            } catch (e) {
                dateStr = b.downloaded_at;
            }
        }

        const coverSrc = `/api/books/${encodeURIComponent(String(b.md5 || ''))}/cover`;
        const fmtBadgeClass = fmt === 'EPUB'
            ? 'bg-[#6BA384]/15 text-[#8DC3A5] border border-[#6BA384]/35'
            : (fmt === 'PDF'
                ? 'bg-[#6E9BC0]/15 text-[#9AC0DE] border border-[#6E9BC0]/35'
                : (fmt === 'CBZ'
                    ? 'bg-[#9C89C4]/15 text-[#C4B5E0] border border-[#9C89C4]/35'
                    : 'bg-[#221F1B] text-[#CFC9BF] border border-[#2C2823]'));
        const fxlBadge = b.is_fixed_layout
            ? '<span class="ml-1 px-1.5 py-0.5 rounded font-mono text-[9px] font-bold bg-[#D4A359]/20 text-[#D4A359] border border-[#D4A359]/40" data-tip="Fixed-Layout EPUB">FXL</span>'
            : '';
        return `
            <tr class="block sm:table-row p-3.5 sm:p-0 space-y-2.5 sm:space-y-0 transition-colors">
                <td class="block sm:table-cell sm:py-3 sm:px-4">
                    <div class="flex items-center gap-3 min-w-0">
                        <div class="w-9 h-12 rounded-md border border-[#2C2823] bg-[#12110F] overflow-hidden shrink-0 flex items-center justify-center">
                            <img src="${escapeHtml(coverSrc)}" alt="" loading="lazy"
                                onerror="this.style.display='none'; if(this.nextElementSibling) this.nextElementSibling.classList.remove('hidden');"
                                class="w-full h-full object-cover">
                            <span class="hidden text-[#504940] text-sm select-none">📖</span>
                        </div>
                        <div class="min-w-0 flex-1 space-y-0.5">
                            <div class="font-semibold text-[#EFECE6] break-words leading-snug">${escapeHtml(b.title)}</div>
                            <div class="text-[11px] text-[#9E978D] break-words">${escapeHtml(b.author)}</div>
                            <div class="flex flex-wrap items-center gap-1.5 pt-0.5 sm:hidden">
                                <span class="px-1.5 py-0.5 rounded font-mono text-[10px] font-semibold ${fmtBadgeClass}">${escapeHtml(fmt)}</span>${fxlBadge}
                                <span class="text-[10px] font-mono text-[#9E978D]">${escapeHtml(sizeStr)}</span>
                                ${dateStr !== '-' ? `<span class="text-[10px] text-[#7D766D]">· ${escapeHtml(dateStr)}</span>` : ''}
                            </div>
                        </div>
                    </div>
                </td>
                <td class="sm:py-3 sm:px-4 font-mono text-[11px] text-[#D4A359] break-all max-w-xs hidden lg:table-cell">
                    ${escapeHtml(b.filename)}
                </td>
                <td class="sm:py-3 sm:px-4 hidden sm:table-cell">
                    <span class="px-2 py-0.5 rounded font-mono text-[10px] font-semibold ${fmtBadgeClass}">${escapeHtml(fmt)}</span>${fxlBadge}
                </td>
                <td class="sm:py-3 sm:px-4 text-[#CFC9BF] font-mono text-[11px] hidden sm:table-cell">${escapeHtml(sizeStr)}</td>
                <td class="sm:py-3 sm:px-4 text-[#9E978D] text-[11px] hidden md:table-cell">${escapeHtml(dateStr)}</td>
                <td class="block sm:table-cell sm:py-3 sm:px-4 sm:text-right">
                    <div class="flex flex-wrap items-center sm:justify-end gap-2">
                        ${fmt === 'EPUB' ? `<button type="button" data-action="convert" data-md5="${escapeHtml(b.md5)}" data-title="${escapeHtml(b.title)}" data-fxl="${b.is_fixed_layout ? '1' : '0'}" class="px-2.5 py-1.5 min-h-[36px] ${b.is_fixed_layout ? 'bg-[#D4A359]/20 text-[#D4A359] border border-[#D4A359]/40' : 'bg-[#221F1B] text-[#CFC9BF] border border-[#2C2823]'} rounded-lg text-[11px] font-medium inline-flex items-center gap-1 cursor-pointer" data-tip="Konvertér til PDF eller CBZ"><span>🖼️</span><span>Konvertér</span></button>` : ''}
                        ${fmt === 'EPUB' ? `<button type="button" data-action="librarian" data-md5="${escapeHtml(b.md5)}" class="px-2.5 py-1.5 min-h-[36px] bg-[#6E9BC0]/15 text-[#9AC0DE] border border-[#6E9BC0]/35 rounded-lg text-[11px] font-medium inline-flex items-center gap-1 cursor-pointer" data-tip="Udtræk EPUB-metadata til Goodreads Librarian"><span>📚</span><span>Librarian</span></button>` : ''}
                        <a href="/opds/download/${encodeURIComponent(String(b.md5 || ''))}" class="px-2.5 py-1.5 min-h-[36px] bg-[#6BA384]/15 text-[#8DC3A5] border border-[#6BA384]/35 rounded-lg text-[11px] font-medium inline-flex items-center gap-1" data-tip="Hent fil">
                            <span>⬇</span> <span>Hent</span>
                        </a>
                        <button type="button" data-action="delete-book" data-md5="${escapeHtml(b.md5)}" data-title="${escapeHtml(b.title)}" class="px-2.5 py-1.5 min-h-[36px] min-w-[36px] inline-flex items-center justify-center bg-[#221F1B] text-[#9E978D] border border-[#2C2823] rounded-lg text-[11px] font-medium cursor-pointer" data-tip="Slet fra arkiv" aria-label="Slet fra arkiv">
                            <span>🗑️</span>
                        </button>
                    </div>
                </td>
            </tr>
        `;
    }).join('');
    if (!booksTbody.dataset.bound) {
        booksTbody.dataset.bound = '1';
        booksTbody.addEventListener('click', (ev) => {
            const btn = ev.target.closest('button[data-action]');
            if (!btn) return;
            const action = btn.dataset.action;
            if (action === 'librarian') {
                window.showLibrarianMetadata(btn.dataset.md5 || '');
            } else if (action === 'convert') {
                window.openBookConvertModal(
                    btn.dataset.md5 || '',
                    btn.dataset.title || '',
                    btn.dataset.fxl === '1'
                );
            } else if (action === 'delete-book') {
                window.deleteArchivedBook(btn.dataset.md5 || '', btn.dataset.title || '');
            }
        });
    }
};

async function loadBooksArchive() {
    const booksTbody = document.getElementById('books-tbody');
    const booksCountBadge = document.getElementById('books-count-badge');
    if (!booksTbody) return;

    try {
        const res = await fetch('/api/books');
        if (res.status === 401) {
            booksTbody.innerHTML = '<tr class="block sm:table-row"><td colspan="6" class="block sm:table-cell py-6 px-4 text-center text-amber-400">Log ind påkrævet for at se bogarkivet.</td></tr>';
            if (booksCountBadge) booksCountBadge.textContent = 'Låst';
            return;
        }
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const books = await res.json();
        window._archivedBooksList = Array.isArray(books) ? books : [];
        window._archivedBookMd5s = new Set(
            window._archivedBooksList
                .map(b => String(b.md5 || '').toLowerCase())
                .filter(Boolean)
        );
        if (Array.isArray(window._lastBookSearchResults) && window._lastBookSearchResults.length > 0) {
            window.renderBookSearchResults();
        }
        window.renderBooksArchive();
    } catch (err) {
        console.error("Fejl ved hentning af bøger:", err);
        booksTbody.innerHTML = `<tr class="block sm:table-row"><td colspan="6" class="block sm:table-cell py-6 px-4 text-center text-red-400">Kunne ikke hente bogarkiv: ${escapeHtml(err.message)}</td></tr>`;
        if (booksCountBadge) booksCountBadge.textContent = 'Fejl';
    }
}
window.loadBooksArchive = loadBooksArchive;

window.deleteArchivedBook = async function (md5, title) {
    if (!confirm(`Er du sikker på, at du vil slette "${title}" fra det centrale bogarkiv?`)) return;
    try {
        const res = await fetch(`/api/books/${encodeURIComponent(md5)}`, { method: 'DELETE' });
        if (!res.ok) {
            const data = await res.json().catch(() => ({}));
            throw new Error(data.detail || `HTTP ${res.status}`);
        }
        loadBooksArchive();
    } catch (err) {
        alert(`Fejl ved sletning af bog: ${err.message}`);
    }
};

function initStore() {
    const refreshMirrorsBtn = document.getElementById('refresh-mirrors-btn');
    const refreshBooksBtn = document.getElementById('refresh-books-btn');
    const normalizeBooksBtn = document.getElementById('normalize-books-btn');
    const bookSearchSubmitBtn = document.getElementById('book-search-submit-btn');
    const bookSearchInput = document.getElementById('book-search-input');
    const opdsApiKeyInput = document.getElementById('opds-api-key-input');
    const copyOpdsUrlBtn = document.getElementById('copy-opds-url-btn');
    const copyOpdsLabel = document.getElementById('copy-opds-label');
    const downloadOpdsJsonBtn = document.getElementById('download-opds-json-btn');

    if (refreshMirrorsBtn) {
        refreshMirrorsBtn.addEventListener('click', () => loadStoreMirrors(true));
    }

    if (refreshBooksBtn) {
        refreshBooksBtn.addEventListener('click', () => loadBooksArchive());
    }

    const archiveFilterInput = document.getElementById('archive-filter-input');
    const archiveFmtFilter = document.getElementById('archive-format-filter');
    const archiveSortSelect = document.getElementById('archive-sort-select');
    const archivePrevBtn = document.getElementById('archive-prev-page-btn');
    const archiveNextBtn = document.getElementById('archive-next-page-btn');
    if (archiveFilterInput) {
        archiveFilterInput.addEventListener('input', () => {
            window._archivePage = 1;
            window.renderBooksArchive();
        });
    }
    if (archiveFmtFilter) {
        archiveFmtFilter.addEventListener('change', () => {
            window._archivePage = 1;
            window.renderBooksArchive();
        });
    }
    if (archiveSortSelect) {
        archiveSortSelect.addEventListener('change', () => {
            window._archivePage = 1;
            window.renderBooksArchive();
        });
    }
    if (archivePrevBtn) {
        archivePrevBtn.addEventListener('click', () => {
            if ((window._archivePage || 1) > 1) {
                window._archivePage -= 1;
                window.renderBooksArchive();
            }
        });
    }
    if (archiveNextBtn) {
        archiveNextBtn.addEventListener('click', () => {
            window._archivePage = (window._archivePage || 1) + 1;
            window.renderBooksArchive();
        });
    }

    if (normalizeBooksBtn) {
        normalizeBooksBtn.addEventListener('click', async () => {
            const origHtml = normalizeBooksBtn.innerHTML;
            normalizeBooksBtn.disabled = true;
            normalizeBooksBtn.innerHTML = '<span>⏳</span> <span>Normaliserer...</span>';
            try {
                const res = await fetch('/api/books/normalize', { method: 'POST' });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
                await loadBooksArchive();
                const updated = data.updated || 0;
                normalizeBooksBtn.innerHTML = updated > 0
                    ? `<span>✓</span> <span>Rettede ${updated} bøger</span>`
                    : '<span>✓</span> <span>Alle er rene</span>';
            } catch (err) {
                normalizeBooksBtn.innerHTML = `<span>⚠️</span> <span>${escapeHtml(err.message)}</span>`;
            } finally {
                normalizeBooksBtn.disabled = false;
                setTimeout(() => {
                    normalizeBooksBtn.innerHTML = origHtml;
                }, 3000);
            }
        });
    }

    if (bookSearchSubmitBtn && bookSearchInput) {
        bookSearchSubmitBtn.addEventListener('click', () => runBookSearch(bookSearchInput.value));
        bookSearchInput.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') runBookSearch(bookSearchInput.value);
        });
    }

    const searchLangSelect = document.getElementById('book-search-language');
    const searchCatSelect = document.getElementById('book-search-category');
    const searchFmtSelect = document.getElementById('book-search-format');
    const searchSourceSelect = document.getElementById('book-search-source');
    const resetFiltersBtn = document.getElementById('book-search-reset-filters-btn');
    const filterBindings = [
        { el: searchLangSelect, storageKey: 'ordpresse_search_lang' },
        { el: searchCatSelect, storageKey: 'ordpresse_search_cat' },
        { el: searchFmtSelect, storageKey: 'ordpresse_search_fmt' },
        { el: searchSourceSelect, storageKey: 'ordpresse_search_source' },
    ];
    filterBindings.forEach(({ el, storageKey }) => {
        if (!el) return;
        try {
            const saved = localStorage.getItem(storageKey);
            if (saved) el.value = saved;
        } catch (e) { }
        el.addEventListener('change', () => {
            try { localStorage.setItem(storageKey, el.value); } catch (e) { }
            updateResetFiltersButton();
            if (bookSearchInput && bookSearchInput.value && bookSearchInput.value.trim()) {
                runBookSearch(bookSearchInput.value);
            } else {
                window.renderBookSearchResults();
            }
        });
    });
    if (resetFiltersBtn) {
        resetFiltersBtn.addEventListener('click', () => resetBookSearchFilters(true));
    }
    updateResetFiltersButton();

    document.querySelectorAll('input[name="opds-host-mode"]').forEach(r => {
        r.addEventListener('change', updateOpdsUrl);
    });

    if (downloadOpdsJsonBtn) {
        downloadOpdsJsonBtn.addEventListener('click', () => {
            const hostRadio = document.querySelector('input[name="opds-host-mode"]:checked');
            const baseHost = (hostRadio ? hostRadio.value : null) || window.location.origin;
            const keyVal = opdsApiKeyInput ? opdsApiKeyInput.value.trim() : '';
            const url = keyVal ? `${baseHost}/opds?api_key=${encodeURIComponent(keyVal)}` : `${baseHost}/opds`;

            const opdsConfig = [
                {
                    "name": "Ordpresse",
                    "url": url,
                    "username": "",
                    "password": "",
                    "filenameFormat": "title_author"
                }
            ];

            const blob = new Blob([JSON.stringify(opdsConfig, null, 2)], { type: 'application/json' });
            const blobUrl = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = blobUrl;
            a.download = 'opds.json';
            document.body.appendChild(a);
            a.click();
            a.remove();
            URL.revokeObjectURL(blobUrl);
        });
    }

    if (opdsApiKeyInput) {
        try {
            const savedKey = localStorage.getItem('ordpresse_api_key');
            if (savedKey) {
                opdsApiKeyInput.value = savedKey;
            }
        } catch (e) { }
        updateOpdsUrl();
        opdsApiKeyInput.addEventListener('input', updateOpdsUrl);
    }

    if (copyOpdsUrlBtn) {
        copyOpdsUrlBtn.addEventListener('click', async () => {
            const opdsFeedUrlInput = document.getElementById('opds-feed-url-input');
            if (!opdsFeedUrlInput) return;
            const text = opdsFeedUrlInput.value;
            try {
                await navigator.clipboard.writeText(text);
                if (copyOpdsLabel) copyOpdsLabel.textContent = 'Kopieret! ✓';
                setTimeout(() => {
                    if (copyOpdsLabel) copyOpdsLabel.textContent = 'Kopiér URL';
                }, 2000);
            } catch (e) {
                opdsFeedUrlInput.select();
                document.execCommand('copy');
                if (copyOpdsLabel) copyOpdsLabel.textContent = 'Kopieret! ✓';
                setTimeout(() => {
                    if (copyOpdsLabel) copyOpdsLabel.textContent = 'Kopiér URL';
                }, 2000);
            }
        });
    }

    initEpubUpload();
    initV16Panels();
    initGoodreadsPanel();

    // Initial load: only lightweight global status badges (other domains load lazily)
    pollBookJobs();
    loadGoodreadsStatus();
}

async function loadSavedArticles() {
    const listEl = document.getElementById('saved-articles-list');
    if (!listEl) return;
    try {
        const res = await fetch('/api/v1/articles');
        if (!res.ok) return;
        const data = await res.json();
        const items = data.articles || [];
        if (items.length === 0) {
            listEl.innerHTML = '<div class="py-3 text-[#7D766D] italic">Ingen gemte artikler endnu.</div>';
            return;
        }
        listEl.innerHTML = items.map(a => `
            <div class="py-2.5 flex items-center justify-between gap-2">
                <div class="min-w-0">
                    <div class="font-semibold text-[#EFECE6] truncate">${escapeHtml(a.title)}</div>
                    <div class="text-[11px] text-[#9E978D]">${escapeHtml(a.author)} · ${Math.max(1, Math.round((a.size_bytes || 0) / 1024))} KB</div>
                </div>
                <div class="flex items-center gap-1.5 shrink-0">
                    <a href="/opds/articles/download/${encodeURIComponent(String(a.md5 || ''))}" class="px-2 py-1 bg-[#6BA384]/15 text-[#8DC3A5] border border-[#6BA384]/35 rounded text-[11px]">EPUB</a>
                    <button type="button" data-action="delete-article" data-md5="${escapeHtml(a.md5)}" class="px-2 py-1 bg-[#221F1B] text-[#9E978D] border border-[#2C2823] rounded text-[11px] cursor-pointer" aria-label="Slet artikel">×</button>
                </div>
            </div>
        `).join('');
        if (!listEl.dataset.bound) {
            listEl.dataset.bound = '1';
            listEl.addEventListener('click', (ev) => {
                const btn = ev.target.closest('button[data-action="delete-article"]');
                if (!btn) return;
                window.deleteSavedArticle(btn.dataset.md5 || '');
            });
        }
    } catch (e) { }
}
window.loadSavedArticles = loadSavedArticles;

window.deleteSavedArticle = async function (md5) {
    try {
        const res = await fetch(`/api/v1/articles/${encodeURIComponent(md5)}`, { method: 'DELETE' });
        if (!res.ok) {
            const data = await res.json().catch(() => ({}));
            throw new Error(data.detail || `HTTP ${res.status}`);
        }
        loadSavedArticles();
    } catch (e) {
        alert(`Kunne ikke slette artikel: ${e.message}`);
    }
};

async function loadUdklipData() {
    const listEl = document.getElementById('udklip-highlights-list');
    const badgeEl = document.getElementById('udklip-count-badge');
    if (!listEl) return;
    try {
        const res = await fetch('/api/v1/udklip');
        if (!res.ok) return;
        const data = await res.json();
        const highlights = data.highlights || [];
        const vocab = data.vocab_words || [];
        if (badgeEl) badgeEl.textContent = `${highlights.length} citater · ${vocab.length} gloser`;

        if (highlights.length === 0 && vocab.length === 0) {
            listEl.innerHTML = '<div class="py-3 text-[#7D766D] italic">Ingen synkroniserede citater eller gloser endnu.</div>';
            return;
        }
        const parts = [];
        highlights.slice(0, 20).forEach(h => {
            parts.push(`
                <div class="py-2.5 space-y-1">
                    <div class="text-[#EFECE6]">»${escapeHtml(h.quote_text)}«</div>
                    ${h.note ? `<div class="text-[11px] text-[#D4A359]">Note: ${escapeHtml(h.note)}</div>` : ''}
                    <div class="text-[10px] text-[#7D766D]">${escapeHtml(h.book_title || 'Ukendt bog')}${h.chapter ? ' · ' + escapeHtml(h.chapter) : ''}</div>
                </div>
            `);
        });
        vocab.slice(0, 20).forEach(v => {
            parts.push(`
                <div class="py-2 space-y-0.5">
                    <div class="font-semibold text-[#9AC0DE]">${escapeHtml(v.word)} <span class="text-[10px] font-normal text-[#7D766D]">(${escapeHtml(v.book_title || 'Glosebog')})</span></div>
                    ${v.context ? `<div class="text-[11px] text-[#9E978D]">${escapeHtml(v.context)}</div>` : ''}
                </div>
            `);
        });
        listEl.innerHTML = parts.join('');
    } catch (e) { }
}
window.loadUdklipData = loadUdklipData;

function initV16Panels() {
    const saveBtn = document.getElementById('article-save-btn');
    const refreshBtn = document.getElementById('refresh-v16-btn');
    if (refreshBtn) {
        refreshBtn.addEventListener('click', () => {
            loadSavedArticles();
            loadUdklipData();
        });
    }
    if (saveBtn) {
        saveBtn.addEventListener('click', async () => {
            const url = (document.getElementById('article-url-input')?.value || '').trim();
            const title = (document.getElementById('article-title-input')?.value || '').trim();
            const author = (document.getElementById('article-author-input')?.value || '').trim();
            const rawContent = (document.getElementById('article-raw-input')?.value || '').trim();
            const statusEl = document.getElementById('article-save-status');
            if (!url && !rawContent) {
                if (statusEl) statusEl.textContent = 'Indtast URL eller tekst.';
                return;
            }
            saveBtn.disabled = true;
            if (statusEl) statusEl.textContent = 'Konverterer og vasker EPUB...';
            try {
                const res = await fetch('/api/v1/articles', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ url, title, author, raw_content: rawContent }),
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
                if (statusEl) statusEl.textContent = `Gemt: ${data.article?.title || 'EPUB klar'}`;
                if (document.getElementById('article-url-input')) document.getElementById('article-url-input').value = '';
                if (document.getElementById('article-raw-input')) document.getElementById('article-raw-input').value = '';
                loadSavedArticles();
            } catch (err) {
                if (statusEl) statusEl.textContent = `Fejl: ${err.message}`;
            } finally {
                saveBtn.disabled = false;
            }
        });
    }
}

function initEpubUpload() {
    const dropZone = document.getElementById('epub-drop-zone');
    const fileInput = document.getElementById('epub-file-input');
    const washCheckbox = document.getElementById('epub-wash-checkbox');
    const statusBox = document.getElementById('epub-upload-status');

    if (!dropZone || !fileInput) return;

    dropZone.addEventListener('click', () => fileInput.click());

    dropZone.addEventListener('dragover', (e) => {
        e.preventDefault();
        dropZone.classList.add('border-cyan-400', 'bg-cyan-500/10');
    });

    dropZone.addEventListener('dragleave', (e) => {
        e.preventDefault();
        dropZone.classList.remove('border-cyan-400', 'bg-cyan-500/10');
    });

    dropZone.addEventListener('drop', (e) => {
        e.preventDefault();
        dropZone.classList.remove('border-cyan-400', 'bg-cyan-500/10');
        if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length > 0) {
            handleEpubUpload(e.dataTransfer.files[0]);
        }
    });

    fileInput.addEventListener('change', () => {
        if (fileInput.files && fileInput.files.length > 0) {
            handleEpubUpload(fileInput.files[0]);
            fileInput.value = '';
        }
    });

    async function handleEpubUpload(file) {
        if (!file.name.toLowerCase().endsWith('.epub')) {
            alert('Vælg venligst en gyldig .epub fil.');
            return;
        }

        const wash = washCheckbox ? washCheckbox.checked : true;
        statusBox.classList.remove('hidden');
        statusBox.innerHTML = `
            <div class="flex items-center gap-3 text-[#8DC3A5]">
                <span class="animate-spin text-lg">↻</span>
                <div>
                    <div class="font-semibold">Uploader "${escapeHtml(file.name)}"...</div>
                    <div class="text-[11px] text-[#9E978D]">
                        ${wash ? 'Kører Bogvaskeri v2.0: DOM OCR-heling, typografi, CSS/billed-rens og offline leksikoncache...' : 'Gemmer i arkivet...'}
                    </div>
                </div>
            </div>
        `;

        const formData = new FormData();
        formData.append('file', file);
        formData.append('wash', wash ? 'true' : 'false');

        try {
            const res = await fetch('/api/books/upload', {
                method: 'POST',
                body: formData,
            });

            if (!res.ok) {
                const errData = await res.json().catch(() => ({}));
                throw new Error(errData.detail || `HTTP ${res.status}`);
            }

            const data = await res.json();
            const b = data.book || {};
            const l = b.laundry || {};

            let statsHtml = '';
            if (b.washed && l) {
                statsHtml = `
                    <div class="mt-2 grid grid-cols-2 sm:grid-cols-4 gap-2 text-[11px] text-[#CFC9BF] hairline-box p-2.5 rounded-lg">
                        <div>Helede afsnit: <strong class="text-[#8DC3A5] font-mono">${l.paragraphs_healed || 0}</strong></div>
                        <div>Indlejrede ord: <strong class="text-[#D4A359] font-mono">${l.prewarmed_words || 0}</strong></div>
                        <div>Sprog: <strong class="text-[#8DC3A5] font-mono">${(l.detected_language || 'da').toUpperCase()}</strong></div>
                        <div>Tid: <strong class="text-[#9E978D] font-mono">${l.processing_ms || 0} ms</strong></div>
                    </div>
                `;
            }

            statusBox.innerHTML = `
                <div class="space-y-1.5 text-[#8DC3A5]">
                    <div class="flex items-center gap-2 font-semibold text-sm">
                        <span>✓</span> <span>Bogen "${escapeHtml(b.title || file.name)}" er klar!</span>
                    </div>
                    <p class="text-[11px] text-[#CFC9BF]">
                        Gemt som <code class="text-[#D4A359] font-mono">${escapeHtml(b.filename || '')}</code> i arkivet. Den kan nu hentes med det samme på din Kindle eller CrossPoint via OPDS!
                    </p>
                    ${statsHtml}
                </div>
            `;

            // Reload books table
            loadBooksArchive();
        } catch (err) {
            statusBox.innerHTML = `
                <div class="text-red-400 space-y-1">
                    <div class="font-bold flex items-center gap-1.5">
                        <span>⚠️</span> <span>Fejl under upload / bogvask</span>
                    </div>
                    <p class="text-[11px]">${escapeHtml(err.message)}</p>
                </div>
            `;
        }
    }
}

function _applyStatusBadge(el, mode, labels) {
    if (!el) return;
    if (mode === 'active') {
        el.textContent = labels.active;
        el.className = 'text-[10px] bg-emerald-500/15 text-emerald-300 border border-emerald-500/30 px-2.5 py-0.5 rounded-full font-mono shrink-0';
    } else if (mode === 'expired' || mode === 'error') {
        el.textContent = labels.error;
        el.className = 'text-[10px] bg-red-500/15 text-red-300 border border-red-500/30 px-2.5 py-0.5 rounded-full font-mono shrink-0';
    } else if (mode === 'inactive') {
        el.textContent = labels.inactive;
        el.className = 'text-[10px] bg-amber-500/15 text-amber-300 border border-amber-500/30 px-2.5 py-0.5 rounded-full font-mono shrink-0';
    } else {
        el.textContent = labels.unconfigured;
        el.className = 'text-[10px] bg-[#221F1B] text-[#9E978D] border border-[#2C2823] px-2.5 py-0.5 rounded-full font-mono shrink-0';
    }
}

function _applyStatusDot(dotEl, cardEl, mode) {
    if (dotEl) {
        if (mode === 'active') {
            dotEl.className = 'w-2.5 h-2.5 rounded-full bg-[#6BA384] shadow-sm shadow-[#6BA384]/50 animate-pulse shrink-0';
        } else if (mode === 'expired' || mode === 'error') {
            dotEl.className = 'w-2.5 h-2.5 rounded-full bg-red-400 shrink-0';
        } else if (mode === 'inactive') {
            dotEl.className = 'w-2.5 h-2.5 rounded-full bg-[#D4A359] shrink-0';
        } else {
            dotEl.className = 'w-2.5 h-2.5 rounded-full bg-[#504940] shrink-0';
        }
    }
    if (cardEl) {
        cardEl.classList.remove('border-emerald-500/40', 'border-red-500/40', 'border-amber-500/30', 'border-slate-800', 'border-[#2C2823]', 'border-[#6BA384]/40', 'border-[#D4A359]/35');
        if (mode === 'active') cardEl.classList.add('border-[#6BA384]/40');
        else if (mode === 'expired' || mode === 'error') cardEl.classList.add('border-red-500/40');
        else if (mode === 'inactive') cardEl.classList.add('border-[#D4A359]/35');
        else cardEl.classList.add('border-[#2C2823]');
    }
}

let _grActiveFilter = 'all';
let _grUnifiedBooks = [];

async function loadGoodreadsStatus() {
    try {
        const res = await fetch('/api/v1/goodreads/status');
        if (!res.ok) return;
        const data = await res.json();
        const cfg = data.config || {};

        const grMode = cfg.goodreads_status || (cfg.session_valid && cfg.enabled ? 'active' : (cfg.enabled ? 'expired' : (cfg.has_cookie ? 'inactive' : 'unconfigured')));
        const cpMode = cfg.crosspoint_status || (cfg.crosspoint_enabled && cfg.crosspoint_username && cfg.crosspoint_has_key ? (cfg.crosspoint_last_error ? 'error' : 'active') : (cfg.crosspoint_username && cfg.crosspoint_has_key ? 'inactive' : 'unconfigured'));

        const grLabels = {
            active: `✓ Goodreads: ${cfg.user_name || 'Aktiv'}`,
            error: '⚠️ Goodreads: Session udløbet',
            inactive: '⏸ Goodreads: Sat op (inaktiv)',
            unconfigured: 'Goodreads: Ikke sat op',
        };
        const cpLabels = {
            active: `✓ CrossPoint: ${cfg.crosspoint_username || 'Aktiv'}`,
            error: '⚠️ CrossPoint: Fejl',
            inactive: '⏸ CrossPoint: Sat op (inaktiv)',
            unconfigured: 'CrossPoint: Ikke sat op',
        };

        // Archive pills & overview cards
        _applyStatusBadge(document.getElementById('gr-status-badge'), grMode, grLabels);
        _applyStatusBadge(document.getElementById('cp-status-badge'), cpMode, cpLabels);
        _applyStatusDot(document.getElementById('archive-gr-dot'), document.getElementById('archive-gr-card'), grMode);
        _applyStatusDot(document.getElementById('archive-cp-dot'), document.getElementById('archive-cp-card'), cpMode);

        const archiveGrDetail = document.getElementById('archive-gr-detail');
        if (archiveGrDetail) {
            if (grMode === 'active') archiveGrDetail.textContent = `Aktiv · Forbundet som ${cfg.user_name || cfg.user_id || 'bruger'} · ${data.want_to_read_count || 0} Want-to-Read`;
            else if (grMode === 'expired') archiveGrDetail.textContent = cfg.last_error || 'Session udløbet — forny cookie i Opsætning';
            else if (grMode === 'inactive') archiveGrDetail.textContent = 'Cookie gemt, men synk er slået fra i Opsætning';
            else archiveGrDetail.textContent = 'Ikke konfigureret endnu — opsæt i Opsætning';
        }
        const archiveCpDetail = document.getElementById('archive-cp-detail');
        if (archiveCpDetail) {
            if (cpMode === 'active') archiveCpDetail.textContent = `Aktiv · Bruger: ${cfg.crosspoint_username} · Poller hver ${cfg.crosspoint_poll_seconds || 300}s${cfg.crosspoint_last_poll_at ? ' · Sidst: ' + cfg.crosspoint_last_poll_at.slice(11, 19) : ''}`;
            else if (cpMode === 'error') archiveCpDetail.textContent = cfg.crosspoint_last_error || 'Forbindelsesfejl';
            else if (cpMode === 'inactive') archiveCpDetail.textContent = `Bruger '${cfg.crosspoint_username}' gemt, men poller er slået fra i Opsætning`;
            else archiveCpDetail.textContent = 'Ikke konfigureret endnu — opsæt i Opsætning';
        }

        // Admin summary cards
        _applyStatusBadge(document.getElementById('admin-gr-status-badge'), grMode, {
            active: '✓ Aktiv',
            error: '⚠️ Session udløbet',
            inactive: '⏸ Sat op (inaktiv)',
            unconfigured: 'Ikke sat op',
        });
        _applyStatusBadge(document.getElementById('admin-cp-status-badge'), cpMode, {
            active: '✓ Aktiv',
            error: '⚠️ Fejl',
            inactive: '⏸ Sat op (inaktiv)',
            unconfigured: 'Ikke sat op',
        });
        _applyStatusDot(document.getElementById('admin-gr-dot'), document.getElementById('admin-gr-summary-card'), grMode);
        _applyStatusDot(document.getElementById('admin-cp-dot'), document.getElementById('admin-cp-summary-card'), cpMode);

        const adminGrSummary = document.getElementById('admin-gr-summary-text');
        if (adminGrSummary) {
            if (grMode === 'active') adminGrSummary.textContent = `Forbundet som ${cfg.user_name || cfg.user_id} · Cookie gemt · ${data.want_to_read_count || 0} Want-to-Read`;
            else if (grMode === 'expired') adminGrSummary.textContent = cfg.last_error || 'Cookie udløbet — indsæt ny cookie';
            else if (grMode === 'inactive') adminGrSummary.textContent = `Cookie gemt (${cfg.user_name || 'klar'}) — slå 'Aktivér synk' til`;
            else adminGrSummary.textContent = 'Indsæt Goodreads Cookie-header nedenfor';
        }
        const adminCpSummary = document.getElementById('admin-cp-summary-text');
        if (adminCpSummary) {
            if (cpMode === 'active') adminCpSummary.textContent = `Bruger: ${cfg.crosspoint_username} @ ${cfg.crosspoint_url} · Hver ${cfg.crosspoint_poll_seconds || 300}s`;
            else if (cpMode === 'error') adminCpSummary.textContent = cfg.crosspoint_last_error || 'Fejl ved forbindelse';
            else if (cpMode === 'inactive') adminCpSummary.textContent = `Bruger: ${cfg.crosspoint_username} · Adgangsnøgle gemt (poller slået fra)`;
            else if (cfg.crosspoint_has_key && !cfg.crosspoint_username) adminCpSummary.textContent = 'Adgangsnøgle gemt, men mangler brugernavn';
            else adminCpSummary.textContent = 'Indtast brugernavn og adgangskode nedenfor';
        }

        const wtrBadge = document.getElementById('gr-wtr-badge');
        if (wtrBadge) {
            wtrBadge.textContent = `${data.want_to_read_count || 0} Want-to-Read`;
        }

        const warningEl = document.getElementById('gr-auth-warning');
        const warningText = document.getElementById('gr-auth-warning-text');
        const grNeedsAuth = !!(cfg.enabled && !cfg.session_valid);
        if (warningEl && warningText) {
            if (grNeedsAuth) {
                warningEl.classList.remove('hidden');
                warningText.textContent = cfg.last_error || 'Indsæt ny Goodreads-cookie under Opsætning → Integrationer & AI for at genoptage synkroniseringer.';
            } else {
                warningEl.classList.add('hidden');
            }
        }
        ['nav-settings-alert-dot', 'mobile-settings-alert-dot', 'settings-integrations-dot'].forEach(dotId => {
            const dotEl = document.getElementById(dotId);
            if (dotEl) dotEl.classList.toggle('hidden', !grNeedsAuth);
        });

        // Populate Admin settings inputs
        const enEl = document.getElementById('gr-enabled-checkbox');
        if (enEl) enEl.checked = !!cfg.enabled;
        const previewEl = document.getElementById('gr-cookie-preview');
        if (previewEl) previewEl.textContent = cfg.has_cookie ? `✓ Gemt cookie: ${cfg.cookie_preview}` : 'Ingen cookie gemt endnu.';
        const cookieInput = document.getElementById('gr-cookie-input');
        if (cookieInput) cookieInput.placeholder = cfg.has_cookie ? 'Cookie gemt — lad stå tom for at beholde, eller indsæt ny...' : 'Indsæt Cookie-header fra browserens DevTools på goodreads.com...';
        const startEl = document.getElementById('gr-start-pct');
        if (startEl && cfg.start_threshold_pct !== undefined) startEl.value = cfg.start_threshold_pct;
        const finEl = document.getElementById('gr-finish-pct');
        if (finEl && cfg.finish_threshold_pct !== undefined) finEl.value = cfg.finish_threshold_pct;
        const deltaEl = document.getElementById('gr-delta-pct');
        if (deltaEl && cfg.min_progress_delta !== undefined) deltaEl.value = cfg.min_progress_delta;
        const whEl = document.getElementById('gr-webhook-input');
        if (whEl) whEl.value = cfg.notify_webhook_url || '';

        const cpEnEl = document.getElementById('cp-enabled-checkbox');
        if (cpEnEl) cpEnEl.checked = !!cfg.crosspoint_enabled;
        const cpUrlEl = document.getElementById('cp-url-input');
        if (cpUrlEl && cfg.crosspoint_url) cpUrlEl.value = cfg.crosspoint_url;
        const cpUserEl = document.getElementById('cp-username-input');
        if (cpUserEl && cfg.crosspoint_username) cpUserEl.value = cfg.crosspoint_username;
        const cpPwEl = document.getElementById('cp-password-input');
        if (cpPwEl) cpPwEl.placeholder = cfg.crosspoint_has_key ? 'Gemt (lad stå tom for at beholde)' : '••••••••';
        const cpKeyHint = document.getElementById('cp-key-hint');
        if (cpKeyHint) {
            cpKeyHint.textContent = cfg.crosspoint_has_key
                ? (cfg.crosspoint_username ? `✓ Adgangsnøgle gemt for '${cfg.crosspoint_username}'` : '⚠️ Adgangsnøgle gemt, men brugernavn mangler')
                : '';
        }
        const cpPollEl = document.getElementById('cp-poll-sec-input');
        if (cpPollEl && cfg.crosspoint_poll_seconds) cpPollEl.value = cfg.crosspoint_poll_seconds;
        const cpInfoEl = document.getElementById('cp-last-poll-info');
        if (cpInfoEl) {
            cpInfoEl.textContent = cfg.crosspoint_last_error
                ? `⚠️ ${cfg.crosspoint_last_error}`
                : (cfg.crosspoint_last_poll_at ? `Sidst hentet: ${cfg.crosspoint_last_poll_at.slice(0, 19).replace('T', ' ')}` : (cfg.crosspoint_has_key ? 'Klar (ikke pollet endnu)' : 'Ikke forbundet'));
        }

        const rulesEl = document.getElementById('gr-rules-summary');
        if (rulesEl) {
            const r = data.smart_sync_rules || {};
            const sPct = r.start_threshold_pct ?? cfg.start_threshold_pct ?? 10;
            const wPct = r.wtr_start_threshold_pct ?? Math.min(3, sPct);
            const mMin = r.min_session_minutes ?? 5;
            rulesEl.textContent = `Starter automatisk ved ≥ ${sPct} % (≥ ${wPct} % hvis Want-to-Read eller ≥ ${mMin} min. i KOReader).`;
        }

        _grUnifiedBooks = Array.isArray(data.books) ? data.books : [];
        renderGoodreadsPendingReviews(_grUnifiedBooks.filter(b => b.ui_section === 'needs_review'));
        renderUnifiedGoodreadsBooks(_grUnifiedBooks);
    } catch (e) { }
}
window.loadGoodreadsStatus = loadGoodreadsStatus;

function _setGoodreadsActionStatus(text, tone = 'muted') {
    const el = document.getElementById('archive-cp-action-status');
    if (!el) return;
    if (tone === 'ok') el.className = 'text-[11px] text-emerald-400 break-words';
    else if (tone === 'warn') el.className = 'text-[11px] text-amber-300 break-words';
    else if (tone === 'err') el.className = 'text-[11px] text-red-400 break-words';
    else el.className = 'text-[11px] text-[#9E978D] break-words';
    el.textContent = text || '';
}

function renderGoodreadsPendingReviews(pending) {
    const box = document.getElementById('gr-pending-reviews-box');
    const list = document.getElementById('gr-pending-reviews-list');
    const badge = document.getElementById('gr-pending-count-badge');
    if (!box || !list) return;

    if (badge) badge.textContent = String(pending.length);
    const syncTabBadge = document.getElementById('archive-sync-pending-badge');
    if (syncTabBadge) {
        if (pending.length > 0) {
            syncTabBadge.textContent = String(pending.length);
            syncTabBadge.classList.remove('hidden');
        } else {
            syncTabBadge.classList.add('hidden');
        }
    }
    if (pending.length === 0) {
        box.classList.add('hidden');
        list.innerHTML = '';
        return;
    }

    box.classList.remove('hidden');
    list.innerHTML = pending.map(m => {
        const cands = m.candidates || [];
        const candHtml = cands.map(c => {
            const safeCover = safeHttpUrl(c.cover_url);
            return `
            <div class="p-3 rounded-lg bg-[#1A1815] border border-[#2C2823] flex flex-col sm:flex-row sm:items-center justify-between gap-2.5">
                <div class="flex items-center gap-3 min-w-0">
                    ${safeCover ? `<img src="${escapeHtml(safeCover)}" alt="" class="w-9 h-12 object-cover rounded border border-[#2C2823] shrink-0">` : ''}
                    <div class="min-w-0">
                        <div class="font-semibold text-[#EFECE6] break-words leading-snug">
                            ${escapeHtml(c.title || m.title)}
                            ${c.in_want_to_read ? '<span class="ml-1 text-[10px] bg-[#D4A359]/20 text-[#D4A359] border border-[#D4A359]/35 px-1.5 py-0.5 rounded">Want to Read</span>' : ''}
                        </div>
                        <div class="text-[11px] text-[#9E978D] break-words">
                            ${escapeHtml(c.author || m.author)} · ${escapeHtml(c.edition_format || 'Udgave')} · ${escapeHtml(c.num_pages || '?')} s.${c.pub_year ? ' · ' + escapeHtml(c.pub_year) : ''}${c.ratings_count ? ' · ' + Number(c.ratings_count).toLocaleString('da-DK') + ' ratings' : ''}
                        </div>
                    </div>
                </div>
                <button type="button" data-action="gr-resolve" data-book-key="${escapeHtml(m.book_key)}" data-book-id="${escapeHtml(String(c.goodreads_book_id || ''))}"
                    class="w-full sm:w-auto min-h-[36px] px-3 py-1.5 bg-[#6BA384]/20 text-[#8DC3A5] border border-[#6BA384]/40 rounded-lg text-[11px] font-semibold shrink-0 cursor-pointer">
                    Vælg udgave
                </button>
            </div>
        `;
        }).join('');

        return `
            <div class="p-3.5 sm:p-4 rounded-xl hairline-box space-y-3" data-gr-pending-card="1">
                <div class="flex flex-wrap items-start justify-between gap-2">
                    <div class="min-w-0">
                        <div class="text-sm font-semibold text-[#EFECE6] break-words">${escapeHtml(m.title || m.book_key)}</div>
                        <div class="text-[11px] text-[#9E978D] break-words">${escapeHtml(m.author || 'Ukendt forfatter')}</div>
                    </div>
                    <div class="flex flex-wrap items-center gap-1.5 shrink-0">
                        ${m.has_bound_edition ? `<button type="button" data-action="gr-restore-key" data-book-key="${escapeHtml(m.book_key)}" class="px-2.5 py-1.5 min-h-[34px] bg-[#221F1B] text-[#CFC9BF] border border-[#2C2823] rounded text-[11px] cursor-pointer">Annuller</button>` : ''}
                        <button type="button" data-action="gr-ignore" data-book-key="${escapeHtml(m.book_key)}"
                            class="px-2.5 py-1.5 min-h-[34px] bg-[#221F1B] text-[#9E978D] border border-[#2C2823] rounded text-[11px] cursor-pointer">
                            Ignorer
                        </button>
                    </div>
                </div>
                <div class="space-y-2">${candHtml || '<div class="text-xs text-[#7D766D] italic">Ingen automatiske kandidater fundet.</div>'}</div>
                <div class="flex items-center gap-2 pt-1 min-w-0">
                    <input type="text" placeholder="Eller indsæt Goodreads URL / book ID..."
                        class="gr-manual-id-input flex-1 min-w-0 px-2.5 py-1.5 bg-[#12110F] border border-[#3C362E] rounded-lg text-xs text-[#EFECE6]">
                    <button type="button" data-action="gr-manual" data-book-key="${escapeHtml(m.book_key)}"
                        class="px-3 py-1.5 min-h-[36px] shrink-0 bg-[#D4A359]/15 text-[#D4A359] border border-[#D4A359]/35 rounded-lg text-xs font-semibold cursor-pointer whitespace-nowrap">
                        Bind ID
                    </button>
                </div>
            </div>
        `;
    }).join('');
    if (!list.dataset.bound) {
        list.dataset.bound = '1';
        list.addEventListener('click', (ev) => {
            const btn = ev.target.closest('button[data-action]');
            if (!btn) return;
            const bookKey = btn.dataset.bookKey || '';
            const action = btn.dataset.action;
            if (action === 'gr-resolve') {
                window.resolveGoodreadsCandidate(bookKey, btn.dataset.bookId || '');
            } else if (action === 'gr-ignore') {
                window.ignoreGoodreadsMapping(bookKey);
            } else if (action === 'gr-restore-key') {
                window.restoreUnifiedBook({ book_key: bookKey });
            } else if (action === 'gr-manual') {
                const card = btn.closest('[data-gr-pending-card]');
                const input = card ? card.querySelector('.gr-manual-id-input') : null;
                window.resolveGoodreadsManualInput(bookKey, input ? input.value : undefined);
            }
        });
    }
}

function _formatBookMetaLine(b) {
    const pct = Math.round(b.display_pct || 0);
    const parts = [escapeHtml(b.author || b.matched_author || 'Ukendt forfatter'), `${pct}%`];
    if (b.device) {
        const src = b.source ? ` (${b.source})` : '';
        parts.push(escapeHtml(`${b.device}${src}`));
    }
    if (b.matched_pages) parts.push(`${Number(b.matched_pages)} s.`);
    if (b.started_at) parts.push(`Start: ${escapeHtml(b.started_at)}`);
    if (b.finished_at) parts.push(`Slut: ${escapeHtml(b.finished_at)}`);
    if (b.rating) parts.push(`${b.rating}/5 ★`);
    return parts.join(' · ');
}

function renderUnifiedGoodreadsBooks(books) {
    const readingList = document.getElementById('gr-reading-list');
    const localList = document.getElementById('gr-local-list');
    const finishedList = document.getElementById('gr-finished-list');
    const ignoredList = document.getElementById('gr-ignored-list');
    if (!readingList || !localList || !finishedList || !ignoredList) return;

    const indexed = books.map((b, idx) => ({ ...b, _idx: idx }));
    const reading = indexed.filter(b => b.ui_section === 'reading');
    const local = indexed.filter(b => b.ui_section === 'local');
    const finished = indexed.filter(b => b.ui_section === 'finished');
    const ignored = indexed.filter(b => b.ui_section === 'ignored');

    const countEl = (id, n) => {
        const el = document.getElementById(id);
        if (el) el.textContent = String(n);
    };
    countEl('gr-reading-count', reading.length);
    countEl('gr-local-count', local.length);
    countEl('gr-finished-count', finished.length);
    countEl('gr-ignored-count', ignored.length);

    // Filter pills
    const filterContainer = document.getElementById('gr-book-filters');
    if (filterContainer) {
        const labels = {
            all: `Alle aktive (${reading.length + local.length})`,
            reading: `Læser nu (${reading.length})`,
            local: `Kun på læserne (${local.length})`,
        };
        filterContainer.querySelectorAll('.gr-filter-btn').forEach(btn => {
            const key = btn.dataset.grFilter || 'all';
            if (labels[key]) btn.textContent = labels[key];
            const active = _grActiveFilter === key;
            btn.className = active
                ? 'gr-filter-btn px-3 py-1.5 rounded-lg border domain-pill-active font-medium cursor-pointer'
                : 'gr-filter-btn px-3 py-1.5 rounded-lg border border-[#2C2823] bg-[#1A1815] text-[#CFC9BF] font-medium cursor-pointer';
        });
        if (!filterContainer.dataset.bound) {
            filterContainer.dataset.bound = '1';
            filterContainer.addEventListener('click', (ev) => {
                const btn = ev.target.closest('.gr-filter-btn');
                if (!btn) return;
                _grActiveFilter = btn.dataset.grFilter || 'all';
                renderUnifiedGoodreadsBooks(_grUnifiedBooks);
            });
        }
    }

    const readingSec = document.getElementById('gr-reading-section');
    const localSec = document.getElementById('gr-local-section');
    if (readingSec) readingSec.classList.toggle('hidden', _grActiveFilter === 'local');
    if (localSec) localSec.classList.toggle('hidden', _grActiveFilter === 'reading');

    const renderMatchedRow = (b, isFinished) => {
        const pct = Math.max(0, Math.min(100, Math.round(b.display_pct || 0)));
        const shelfBadge = isFinished
            ? '<span class="text-[10px] bg-[#6BA384]/15 text-[#8DC3A5] border border-[#6BA384]/35 px-2 py-0.5 rounded-full shrink-0">Læst</span>'
            : '<span class="text-[10px] bg-[#6E9BC0]/15 text-[#9AC0DE] border border-[#6E9BC0]/35 px-2 py-0.5 rounded-full shrink-0">Læser nu</span>';
        const barColor = isFinished ? 'bg-[#6BA384]' : 'bg-[#6E9BC0]';
        return `
            <div class="py-3 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                <div class="min-w-0 flex-1 space-y-1.5">
                    <div class="flex flex-wrap items-center gap-1.5">
                        <span class="font-semibold text-[#EFECE6]">${escapeHtml(b.matched_title || b.title)}</span>
                        ${shelfBadge}
                        ${b.is_reread ? '<span class="text-[10px] bg-[#9C89C4]/15 text-[#C4B5E0] border border-[#9C89C4]/35 px-2 py-0.5 rounded-full">Genlæsning</span>' : ''}
                    </div>
                    <div class="text-[11px] text-[#9E978D]">${_formatBookMetaLine(b)}</div>
                    <div class="flex items-center gap-2 max-w-xs">
                        <div class="flex-1 h-1.5 bg-[#2C2823] rounded-full overflow-hidden">
                            <div class="${barColor} h-full rounded-full" style="width: ${pct}%"></div>
                        </div>
                        <span class="text-[10px] font-mono text-[#9E978D] tabular-nums">${pct}%</span>
                    </div>
                </div>
                <div class="flex items-center gap-1.5 shrink-0">
                    <button type="button" data-action="gr-reopen" data-book-key="${escapeHtml(b.book_key)}"
                        class="px-2.5 py-1 bg-[#221F1B] text-[#CFC9BF] border border-[#2C2823] rounded-lg text-[11px] cursor-pointer" data-tip="Skift Goodreads-udgave">
                        Skift udgave
                    </button>
                    <button type="button" data-action="gr-ignore-idx" data-book-idx="${b._idx}"
                        class="px-2.5 py-1 bg-[#221F1B] text-[#9E978D] border border-[#2C2823] rounded-lg text-[11px] cursor-pointer" data-tip="Stop synk til Goodreads og skjul">
                        Stop synk
                    </button>
                </div>
            </div>
        `;
    };

    readingList.innerHTML = reading.length === 0
        ? '<div class="py-4 text-[#7D766D] italic">Ingen aktive bøger synkes med Goodreads lige nu.</div>'
        : reading.map(b => renderMatchedRow(b, false)).join('');

    localList.innerHTML = local.length === 0
        ? '<div class="py-4 text-[#7D766D] italic">Ingen bøger venter på dine læsere.</div>'
        : local.map(b => `
            <div class="py-3 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                <div class="min-w-0 flex-1 space-y-1">
                    <div class="flex flex-wrap items-center gap-1.5">
                        <span class="font-semibold text-[#EFECE6]">${escapeHtml(b.title || b.filename || b.book_key)}</span>
                        ${b.in_want_to_read ? '<span class="text-[10px] bg-[#D4A359]/15 text-[#D4A359] border border-[#D4A359]/35 px-2 py-0.5 rounded-full">Want to Read</span>' : ''}
                        ${b.reason_label ? `<span class="text-[10px] bg-[#221F1B] text-[#CFC9BF] border border-[#2C2823] px-2 py-0.5 rounded-full">${escapeHtml(b.reason_label)}</span>` : ''}
                    </div>
                    <div class="text-[11px] text-[#9E978D]">${_formatBookMetaLine(b)}</div>
                </div>
                <div class="flex items-center gap-1.5 shrink-0">
                    <button type="button" data-action="gr-sync-idx" data-book-idx="${b._idx}"
                        class="px-2.5 py-1 bg-[#6E9BC0]/15 text-[#9AC0DE] border border-[#6E9BC0]/35 rounded-lg text-[11px] font-semibold cursor-pointer">
                        Synk til Goodreads
                    </button>
                    <button type="button" data-action="gr-ignore-idx" data-book-idx="${b._idx}"
                        class="px-2.5 py-1 bg-[#221F1B] text-[#9E978D] border border-[#2C2823] rounded-lg text-[11px] cursor-pointer">
                        Ignorer
                    </button>
                </div>
            </div>
        `).join('');

    finishedList.innerHTML = finished.length === 0
        ? '<div class="py-4 text-[#7D766D] italic">Ingen færdiglæste bøger endnu.</div>'
        : finished.map(b => renderMatchedRow(b, true)).join('');

    ignoredList.innerHTML = ignored.length === 0
        ? '<div class="py-4 text-[#7D766D] italic">Ingen ignorerede bøger.</div>'
        : ignored.map(b => `
            <div class="py-3 flex items-center justify-between gap-3">
                <div class="min-w-0 space-y-0.5">
                    <div class="font-semibold text-[#CFC9BF] truncate">${escapeHtml(b.title || b.matched_title || b.book_key)}</div>
                    <div class="text-[11px] text-[#7D766D]">${_formatBookMetaLine(b)}</div>
                </div>
                <button type="button" data-action="gr-restore-idx" data-book-idx="${b._idx}"
                    class="px-2.5 py-1 bg-[#221F1B] text-[#CFC9BF] border border-[#2C2823] rounded-lg text-[11px] font-semibold shrink-0 cursor-pointer">
                    Gendan
                </button>
            </div>
        `).join('');

    const container = document.getElementById('gr-unified-books-container');
    if (container && !container.dataset.bound) {
        container.dataset.bound = '1';
        container.addEventListener('click', (ev) => {
            const btn = ev.target.closest('button[data-action]');
            if (!btn) return;
            const action = btn.dataset.action;
            if (action === 'gr-reopen') {
                window.reopenGoodreadsEditionPicker(btn.dataset.bookKey || '');
                return;
            }
            const idx = Number(btn.dataset.bookIdx);
            const book = Number.isInteger(idx) ? _grUnifiedBooks[idx] : null;
            if (!book) return;
            if (action === 'gr-sync-idx') {
                window.syncUnifiedBook(book, btn);
            } else if (action === 'gr-ignore-idx') {
                window.ignoreUnifiedBook(book);
            } else if (action === 'gr-restore-idx') {
                window.restoreUnifiedBook(book);
            }
        });
    }
}

window.syncUnifiedBook = async function (book, btnEl) {
    if (!book) return;
    if (btnEl) btnEl.disabled = true;
    _setGoodreadsActionStatus(`Synkroniserer "${book.title || 'bog'}"...`, 'muted');
    try {
        const res = await fetch('/api/v1/goodreads/books/sync', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                book_key: book.book_key || '',
                partial_md5: book.partial_md5 || '',
                title: book.title || '',
                author: book.author || '',
                percentage: book.display_pct,
                remote_timestamp: book.remote_timestamp || 0,
            }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            alert(data.detail || `Goodreads-synk fejlede (HTTP ${res.status})`);
            _setGoodreadsActionStatus(`⚠️ ${data.detail || 'Synk fejlede'}`, 'err');
            return;
        }
        if (data.status === 'needs_review') {
            _setGoodreadsActionStatus('Vælg Goodreads-udgave øverst', 'warn');
            await loadGoodreadsStatus();
            const box = document.getElementById('gr-pending-reviews-box');
            if (box) box.scrollIntoView({ behavior: 'smooth', block: 'center' });
            return;
        }
        if (data.status === 'needs_auth') {
            _setGoodreadsActionStatus('⚠️ Goodreads-session udløbet', 'err');
        } else if (data.status === 'disabled') {
            _setGoodreadsActionStatus('⚠️ Slå Goodreads-synk til i Opsætning først', 'warn');
        } else {
            _setGoodreadsActionStatus(`✓ Synket "${book.title || 'bog'}"`, 'ok');
        }
        loadGoodreadsStatus();
    } finally {
        if (btnEl) btnEl.disabled = false;
    }
};

window.ignoreUnifiedBook = async function (book) {
    if (!book) return;
    const res = await fetch('/api/v1/goodreads/books/ignore', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            book_key: book.book_key || '',
            partial_md5: book.partial_md5 || '',
            title: book.title || '',
            author: book.author || '',
        }),
    });
    if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        alert(err.detail || `Kunne ikke ignorere bog (HTTP ${res.status})`);
        return;
    }
    _setGoodreadsActionStatus(`Ignorerede "${book.title || 'bog'}"`, 'muted');
    loadGoodreadsStatus();
};

window.restoreUnifiedBook = async function (book) {
    if (!book) return;
    const res = await fetch('/api/v1/goodreads/books/restore', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            book_key: book.book_key || '',
            partial_md5: book.partial_md5 || '',
            title: book.title || '',
            author: book.author || '',
        }),
    });
    if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        alert(err.detail || `Kunne ikke gendanne bog (HTTP ${res.status})`);
        return;
    }
    _setGoodreadsActionStatus(`Gendannede "${book.title || 'bog'}"`, 'ok');
    loadGoodreadsStatus();
};

window.resolveGoodreadsCandidate = async function (bookKey, bookId) {
    if (!bookId) return;
    const res = await fetch('/api/v1/goodreads/mappings/resolve', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ book_key: bookKey, goodreads_book_id: bookId }),
    });
    if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        alert(err.detail || `Kunne ikke gemme Goodreads-udgave (HTTP ${res.status})`);
        return;
    }
    loadGoodreadsStatus();
};

window.resolveGoodreadsManualInput = async function (bookKey, explicitVal) {
    let val = (explicitVal !== undefined ? String(explicitVal) : '').trim();
    if (!val) {
        const input = document.getElementById(`gr-manual-id-${bookKey}`);
        val = (input?.value || '').trim();
    }
    if (!val) return;
    const res = await fetch('/api/v1/goodreads/mappings/resolve', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ book_key: bookKey, goodreads_book_id: val }),
    });
    if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        alert(err.detail || `Kunne ikke binde Goodreads-bog (HTTP ${res.status})`);
        return;
    }
    loadGoodreadsStatus();
};

window.ignoreGoodreadsMapping = async function (bookKey) {
    const res = await fetch(`/api/v1/goodreads/mappings/${encodeURIComponent(bookKey)}/ignore`, { method: 'POST' });
    if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        alert(err.detail || `Kunne ikke ignorere bog (HTTP ${res.status})`);
        return;
    }
    loadGoodreadsStatus();
};

window.deleteGoodreadsMapping = async function (bookKey) {
    const res = await fetch(`/api/v1/goodreads/mappings/${encodeURIComponent(bookKey)}`, { method: 'DELETE' });
    if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        alert(err.detail || `Kunne ikke slette mapping (HTTP ${res.status})`);
        return;
    }
    loadGoodreadsStatus();
};

window.syncCrossPointBook = async function (docHash) {
    const res = await fetch(`/api/v1/goodreads/crosspoint/books/${encodeURIComponent(docHash)}/sync`, { method: 'POST' });
    if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        alert(err.detail || `CrossPoint-synk fejlede (HTTP ${res.status})`);
        return;
    }
    loadGoodreadsStatus();
};

window.reopenGoodreadsEditionPicker = async function (bookKey) {
    const res = await fetch(`/api/v1/goodreads/mappings/${encodeURIComponent(bookKey)}/search`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ query: '' }),
    });
    if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        alert(err.detail || `Kunne ikke hente udgaver (HTTP ${res.status})`);
        return;
    }
    await loadGoodreadsStatus();
    const box = document.getElementById('gr-pending-reviews-box');
    if (box) box.scrollIntoView({ behavior: 'smooth', block: 'center' });
};

window.closeLibrarianModal = function () {
    const modal = document.getElementById('librarian-meta-modal');
    if (modal) modal.classList.add('hidden');
};

window.copyLibrarianText = async function (text, label) {
    const statusEl = document.getElementById('librarian-copy-status');
    try {
        await navigator.clipboard.writeText(text || '');
        if (statusEl) statusEl.textContent = `✓ Kopierede ${label || 'tekst'}`;
    } catch (e) {
        if (statusEl) statusEl.textContent = '⚠️ Kunne ikke kopiere automatisk';
    }
};

window.closeLibrarianModal = function () {
    const modal = document.getElementById('librarian-meta-modal');
    if (modal) modal.classList.add('hidden');
};

function _bindModalDismiss(modal, closeFn) {
    if (!modal || modal.dataset.backdropBound) return;
    modal.dataset.backdropBound = '1';
    modal.addEventListener('click', (ev) => {
        if (ev.target === modal) closeFn();
    });
    if (!window._ordModalEscBound) {
        window._ordModalEscBound = true;
        document.addEventListener('keydown', (ev) => {
            if (ev.key !== 'Escape') return;
            const libModal = document.getElementById('librarian-meta-modal');
            if (libModal && !libModal.classList.contains('hidden')) {
                window.closeLibrarianModal();
                return;
            }
            const convModal = document.getElementById('book-convert-modal');
            if (convModal && !convModal.classList.contains('hidden')) {
                window.closeBookConvertModal();
                return;
            }
            const pwdModal = document.getElementById('change-pwd-modal');
            if (pwdModal && !pwdModal.classList.contains('hidden') && typeof window.togglePasswordModal === 'function') {
                window.togglePasswordModal(false);
            }
        });
    }
}

window.showLibrarianMetadata = async function (md5) {
    const modal = document.getElementById('librarian-meta-modal');
    const body = document.getElementById('librarian-meta-body');
    const statusEl = document.getElementById('librarian-copy-status');
    const copyAllBtn = document.getElementById('librarian-copy-all-btn');
    if (!modal || !body) return;
    _bindModalDismiss(modal, window.closeLibrarianModal);
    if (statusEl) statusEl.textContent = '';
    body.innerHTML = '<div class="py-4 text-[#9E978D]">Henter EPUB-metadata...</div>';
    modal.classList.remove('hidden');

    try {
        const res = await fetch(`/api/books/${encodeURIComponent(md5)}/librarian-metadata`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const m = await res.json();
        const rows = [
            ['Titel', m.title],
            ['Forfatter', m.author],
            ['ISBN-13', m.isbn13],
            ['ISBN-10', m.isbn10],
            ['Forlag', m.publisher],
            ['Udgivet', m.pub_date],
            ['Sprog', m.language],
            ['Format', m.format],
            ['Forside i EPUB', m.has_cover ? 'Ja' : 'Nej'],
            ['Beskrivelse', m.description],
        ];
        const coverUrl = `/api/books/${encodeURIComponent(md5)}/cover`;
        const coverCardHtml = `
            <div class="p-2.5 rounded-lg hairline-box flex items-center gap-3.5" data-librarian-cover-box="1">
                <img src="${escapeHtml(coverUrl)}" alt=""
                    onerror="const box = this.closest('[data-librarian-cover-box]'); if(box) box.style.display='none';"
                    class="w-14 h-20 object-cover rounded border border-[#2C2823] shrink-0">
                <div class="min-w-0 space-y-1">
                    <div class="text-[10px] text-[#9E978D]">Bogforside</div>
                    <div class="text-xs text-[#EFECE6] truncate">${escapeHtml(m.title || '')}</div>
                    <a href="${escapeHtml(coverUrl)}" download="${escapeHtml((m.title || 'cover').replace(/[^a-zA-Z0-9_-]+/g, '_'))}.jpg"
                        class="inline-flex items-center gap-1 px-2 py-0.5 bg-[#221F1B] text-[#EFECE6] border border-[#2C2823] rounded text-[10px]">
                        <span>⬇</span><span>Hent forside (.jpg)</span>
                    </a>
                </div>
            </div>
        `;
        body.innerHTML = coverCardHtml + rows.map(([label, val], idx) => `
            <div class="p-2.5 rounded-lg hairline-box flex items-start justify-between gap-3">
                <div class="min-w-0">
                    <div class="text-[10px] text-[#9E978D]">${escapeHtml(label)}</div>
                    <div class="text-[#EFECE6] mt-0.5 break-words">${val ? escapeHtml(String(val)) : '<span class="text-[#7D766D] italic">-</span>'}</div>
                </div>
                ${val ? `<button type="button" data-copy-idx="${idx}" class="librarian-row-copy px-3 py-1.5 min-h-[34px] bg-[#221F1B] text-[#CFC9BF] border border-[#2C2823] rounded text-[11px] shrink-0 cursor-pointer">Kopiér</button>` : ''}
            </div>
        `).join('');
        body.querySelectorAll('.librarian-row-copy').forEach(btn => {
            btn.addEventListener('click', () => {
                const i = parseInt(btn.getAttribute('data-copy-idx'), 10);
                copyLibrarianText(String(rows[i][1] || ''), rows[i][0]);
            });
        });
        if (copyAllBtn) {
            copyAllBtn.onclick = () => copyLibrarianText(m.formatted_text || '', 'alle Librarian-felter');
        }
    } catch (err) {
        body.innerHTML = `<div class="py-4 text-red-400">Fejl: ${escapeHtml(err.message)}</div>`;
    }
};

let activeConvertBookMd5 = '';

window.openBookConvertModal = function (md5, title, isFxl) {
    activeConvertBookMd5 = md5 || '';
    const modal = document.getElementById('book-convert-modal');
    const titleEl = document.getElementById('convert-book-title');
    const hintEl = document.getElementById('convert-fxl-hint');
    const refetchEl = document.getElementById('convert-refetch-source');
    const statusEl = document.getElementById('convert-modal-status');
    const submitBtn = document.getElementById('convert-submit-btn');
    if (!modal) return;
    _bindModalDismiss(modal, window.closeBookConvertModal);
    if (titleEl) titleEl.textContent = title || md5;
    if (hintEl) hintEl.classList.toggle('hidden', !isFxl);
    if (refetchEl) refetchEl.checked = false;
    const pdfRadio = document.querySelector('input[name="convert-output-format"][value="pdf"]');
    if (pdfRadio) pdfRadio.checked = true;
    if (statusEl) {
        statusEl.className = 'text-[11px] text-[#9E978D] min-h-[1rem]';
        statusEl.textContent = '';
    }
    if (submitBtn) {
        submitBtn.disabled = false;
        submitBtn.textContent = 'Konvertér nu';
    }
    modal.classList.remove('hidden');
};

window.closeBookConvertModal = function () {
    const modal = document.getElementById('book-convert-modal');
    if (modal) modal.classList.add('hidden');
};

window.submitBookConversion = async function () {
    if (!activeConvertBookMd5) return;
    const statusEl = document.getElementById('convert-modal-status');
    const submitBtn = document.getElementById('convert-submit-btn');
    const refetchEl = document.getElementById('convert-refetch-source');
    const fmtRadio = document.querySelector('input[name="convert-output-format"]:checked');
    const outputFormat = fmtRadio ? fmtRadio.value : 'pdf';
    const refetchSource = !!(refetchEl && refetchEl.checked);

    if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.textContent = 'Sætter i kø...';
    }
    if (statusEl) {
        statusEl.className = 'text-[11px] text-amber-300 min-h-[1rem]';
        statusEl.textContent = 'Tilføjer konvertering til baggrundskøen...';
    }

    try {
        const res = await fetch(`/api/books/${encodeURIComponent(activeConvertBookMd5)}/convert`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                output_format: outputFormat,
                refetch_source: refetchSource,
                background: true,
            }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            throw new Error(data.detail || `HTTP ${res.status}`);
        }
        if (statusEl) {
            statusEl.className = 'text-[11px] text-emerald-400 min-h-[1rem]';
            statusEl.textContent = `✓ ${data.message || 'Sat i baggrundskø — du kan frit fortsætte.'}`;
        }
        window.pollBookJobs(true);
        setTimeout(() => window.closeBookConvertModal(), 700);
    } catch (err) {
        if (statusEl) {
            statusEl.className = 'text-[11px] text-red-400 min-h-[1rem]';
            statusEl.textContent = `⚠️ Fejl: ${err.message}`;
        }
    } finally {
        if (submitBtn) {
            submitBtn.disabled = false;
            submitBtn.textContent = 'Konvertér nu';
        }
    }
};

const _seenBookJobStatuses = new Map();
let _bookJobsPollTimer = null;

window.dismissBookJob = async function (jobId) {
    if (!jobId) return;
    try {
        await fetch(`/api/books/jobs/${encodeURIComponent(jobId)}`, { method: 'DELETE' });
    } catch (e) { }
    window.pollBookJobs(true);
};

window.queueBookDownload = async function (bookIdx, btnEl, convertTo = '') {
    const b = (window._lastBookSearchResults || [])[bookIdx];
    if (!b || !b.md5) return;
    const origHtml = btnEl ? btnEl.innerHTML : '';
    if (btnEl) {
        btnEl.disabled = true;
        btnEl.innerHTML = '<span>⏳</span><span>Sætter i kø...</span>';
    }
    try {
        const res = await fetch('/api/books/jobs/download', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                md5: b.md5,
                title: b.title || '',
                author: b.author || '',
                format: b.format || 'epub',
                convert_to: convertTo || '',
            }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
        if (btnEl) {
            if (convertTo === 'pdf') {
                btnEl.innerHTML = data.status === 'already_exists'
                    ? '<span>✓</span><span>PDF i arkiv</span>'
                    : '<span>✓</span><span>PDF i kø</span>';
            } else {
                btnEl.innerHTML = data.status === 'already_exists'
                    ? '<span>✓</span><span>I arkiv</span>'
                    : '<span>✓</span><span>I baggrundskø</span>';
            }
        }
        window.pollBookJobs(true);
    } catch (err) {
        if (btnEl) {
            btnEl.disabled = false;
            btnEl.innerHTML = origHtml || (convertTo === 'pdf' ? '<span>📄</span><span>Hent som PDF</span>' : '<span>⬇</span><span>Hent til arkiv</span>');
        }
        alert(`Kunne ikke sætte bogen i kø: ${err.message}`);
    }
};

window.pollBookJobs = async function (force = false) {
    if (force && _bookJobsPollTimer) {
        clearTimeout(_bookJobsPollTimer);
        _bookJobsPollTimer = null;
    }
    const tray = document.getElementById('book-jobs-tray');
    const listEl = document.getElementById('book-jobs-list');
    const badgeEl = document.getElementById('book-jobs-active-badge');
    if (!tray || !listEl) return;

    try {
        const res = await fetch('/api/books/jobs');
        if (!res.ok) return;
        const data = await res.json();
        const jobs = Array.isArray(data.jobs) ? data.jobs : [];
        const activeCount = Number(data.active_count || 0);

        let anyNewlyDone = false;
        let anyDiscoveryNewlyDone = false;
        for (const j of jobs) {
            const prev = _seenBookJobStatuses.get(j.id);
            if (prev && prev !== 'done' && j.status === 'done') {
                if (j.job_type === 'discovery') {
                    anyDiscoveryNewlyDone = true;
                } else {
                    anyNewlyDone = true;
                }
            }
            _seenBookJobStatuses.set(j.id, j.status);
        }
        if (anyNewlyDone) {
            loadBooksArchive();
        }
        if (anyDiscoveryNewlyDone && !window._discoveryOwnPollingActive && typeof window.loadDiscoveryTab === 'function') {
            window.loadDiscoveryTab();
        }

        const headerJobsPill = document.getElementById('header-jobs-pill');
        const headerJobsCount = document.getElementById('header-jobs-count');
        if (headerJobsPill && headerJobsCount) {
            if (activeCount > 0) {
                headerJobsCount.textContent = `${activeCount} aktive`;
                headerJobsPill.classList.remove('hidden');
                headerJobsPill.classList.add('inline-flex');
            } else {
                headerJobsPill.classList.add('hidden');
                headerJobsPill.classList.remove('inline-flex');
            }
        }

        if (jobs.length === 0) {
            tray.classList.add('hidden');
            listEl.innerHTML = '';
            return;
        }

        tray.classList.remove('hidden');
        if (badgeEl) {
            badgeEl.textContent = `${activeCount} aktive`;
        }

        listEl.innerHTML = jobs.slice(0, 8).map(j => {
            const isDone = j.status === 'done';
            const isFailed = j.status === 'failed';
            const pct = Math.max(0, Math.min(100, Number(j.progress_pct || 0)));
            const isDiscovery = j.job_type === 'discovery';
            const icon = isDiscovery ? '✨' : ((j.job_type === 'convert' || j.convert_to) ? '📄' : '⬇️');
            const fmtBadge = isDiscovery
                ? 'opdag'
                : (j.convert_to ? `${j.target_format || 'epub'} → ${j.convert_to}` : (j.target_format || ''));
            const isWarn = isDone && Boolean((j.result_meta && j.result_meta.status === 'rate_limited') || /kvote|429/i.test(String(j.stage || '')));
            const barClass = isFailed ? 'bg-red-500' : (isWarn ? 'bg-[#D4A359]' : (isDone ? 'bg-[#6BA384]' : 'bg-[#D4A359]'));
            const stageColor = isFailed ? 'text-red-400' : (isWarn ? 'text-[#E2A16F]' : (isDone ? 'text-[#8DC3A5]' : 'text-[#D4A359]'));
            return `
                <div class="p-2.5 rounded-xl bg-[#12110F]/80 border border-[#2C2823] space-y-1.5 overflow-hidden">
                    <div class="flex items-start justify-between gap-2 min-w-0">
                        <div class="flex items-center gap-1.5 min-w-0 flex-1 flex-wrap">
                            <span class="shrink-0">${icon}</span>
                            <span class="font-semibold text-[#EFECE6] break-words min-w-0">${escapeHtml(j.title)}</span>
                            <span class="px-1.5 py-0.5 rounded font-mono text-[9px] uppercase bg-[#221F1B] text-[#CFC9BF] border border-[#2C2823] shrink-0">${escapeHtml(fmtBadge)}</span>
                        </div>
                        ${(isDone || isFailed) ? `<button type="button" onclick="dismissBookJob('${escapeHtml(j.id)}')" class="text-[#9E978D] min-w-[28px] min-h-[28px] inline-flex items-center justify-center rounded-md cursor-pointer shrink-0 -mr-1 -mt-0.5" aria-label="Fjern">&times;</button>` : ''}
                    </div>
                    <div class="text-[11px] leading-snug break-words ${stageColor}">${escapeHtml(j.stage || j.status)}</div>
                    <div class="w-full h-1.5 bg-[#2C2823] rounded-full overflow-hidden">
                        <div class="${barClass} h-full transition-all duration-300" style="width: ${pct}%"></div>
                    </div>
                </div>
            `;
        }).join('');

        if (activeCount > 0) {
            if (_bookJobsPollTimer) clearTimeout(_bookJobsPollTimer);
            _bookJobsPollTimer = setTimeout(() => window.pollBookJobs(false), 2000);
        }
    } catch (e) { }
};

function initGoodreadsPanel() {
    const refreshBtn = document.getElementById('gr-refresh-btn');
    const saveBtn = document.getElementById('gr-save-btn');
    const wtrBtn = document.getElementById('gr-wtr-refresh-btn');
    const archiveWtrBtn = document.getElementById('archive-gr-wtr-btn');
    const flushBtn = document.getElementById('gr-flush-queue-btn');
    const cpSaveBtn = document.getElementById('cp-save-btn');
    const cpSyncBtn = document.getElementById('cp-sync-now-btn');
    const archiveCpSyncBtn = document.getElementById('archive-cp-sync-btn');
    const grEnableCheckbox = document.getElementById('gr-enabled-checkbox');
    const cpEnableCheckbox = document.getElementById('cp-enabled-checkbox');

    if (refreshBtn) refreshBtn.addEventListener('click', loadGoodreadsStatus);

    if (grEnableCheckbox) {
        grEnableCheckbox.addEventListener('change', async () => {
            const stEl = document.getElementById('gr-config-status');
            const res = await fetch('/api/v1/goodreads/config', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ enabled: !!grEnableCheckbox.checked, verify: false }),
            });
            if (!res.ok) {
                const err = await res.json().catch(() => ({}));
                if (stEl) {
                    stEl.className = 'text-[11px] text-red-400';
                    stEl.textContent = `⚠️ ${err.detail || `HTTP ${res.status}`}`;
                }
                return;
            }
            if (stEl) {
                stEl.className = 'text-[11px] text-emerald-400';
                stEl.textContent = grEnableCheckbox.checked ? '✓ Goodreads-synk aktiveret' : 'Goodreads-synk sat på pause';
            }
            loadGoodreadsStatus();
        });
    }

    if (cpEnableCheckbox) {
        cpEnableCheckbox.addEventListener('change', async () => {
            const stEl = document.getElementById('cp-config-status');
            const res = await fetch('/api/v1/goodreads/crosspoint/config', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ crosspoint_enabled: !!cpEnableCheckbox.checked, verify: false }),
            });
            if (!res.ok) {
                const err = await res.json().catch(() => ({}));
                if (stEl) {
                    stEl.className = 'text-[11px] text-red-400';
                    stEl.textContent = `⚠️ ${err.detail || `HTTP ${res.status}`}`;
                }
                return;
            }
            if (stEl) {
                stEl.className = 'text-[11px] text-blue-300';
                stEl.textContent = cpEnableCheckbox.checked ? '✓ CrossPoint-poller aktiveret' : 'CrossPoint-poller sat på pause';
            }
            loadGoodreadsStatus();
        });
    }

    if (saveBtn) {
        saveBtn.addEventListener('click', async () => {
            const stEl = document.getElementById('gr-config-status');
            if (stEl) {
                stEl.className = 'text-[11px] text-[#9E978D]';
                stEl.textContent = 'Gemmer og verificerer...';
            }
            saveBtn.disabled = true;
            try {
                const payload = {
                    enabled: !!document.getElementById('gr-enabled-checkbox')?.checked,
                    cookie_header: (document.getElementById('gr-cookie-input')?.value || '').trim() || null,
                    notify_webhook_url: (document.getElementById('gr-webhook-input')?.value || '').trim(),
                    start_threshold_pct: parseFloat(document.getElementById('gr-start-pct')?.value || '10'),
                    finish_threshold_pct: parseFloat(document.getElementById('gr-finish-pct')?.value || '98'),
                    min_progress_delta: parseFloat(document.getElementById('gr-delta-pct')?.value || '5'),
                    verify: true,
                };
                const res = await fetch('/api/v1/goodreads/config', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload),
                });
                const data = await res.json().catch(() => ({}));
                if (data.verification?.valid) {
                    if (stEl) {
                        stEl.className = 'text-[11px] text-emerald-400';
                        stEl.textContent = `✓ Verificeret (${data.verification.user_name})`;
                    }
                    const cookieInput = document.getElementById('gr-cookie-input');
                    if (cookieInput) cookieInput.value = '';
                } else if (data.verification) {
                    if (stEl) {
                        stEl.className = 'text-[11px] text-red-400';
                        stEl.textContent = `⚠️ ${data.verification.error}`;
                    }
                } else if (stEl) {
                    stEl.className = 'text-[11px] text-[#CFC9BF]';
                    stEl.textContent = 'Indstillinger gemt.';
                }
                loadGoodreadsStatus();
            } finally {
                saveBtn.disabled = false;
            }
        });
    }

    const runWtrRefresh = async (stEl) => {
        if (stEl) {
            stEl.className = 'text-[11px] text-[#9E978D]';
            stEl.textContent = 'Henter Want-to-Read...';
        }
        const res = await fetch('/api/v1/goodreads/want-to-read/refresh', { method: 'POST' });
        const data = await res.json().catch(() => ({}));
        if (stEl) {
            stEl.className = res.ok ? 'text-[11px] text-emerald-400' : 'text-[11px] text-red-400';
            stEl.textContent = res.ok ? `✓ Hentede ${data.count || 0} bøger` : `⚠️ ${data.detail || res.status}`;
        }
        loadGoodreadsStatus();
    };

    if (wtrBtn) wtrBtn.addEventListener('click', () => runWtrRefresh(document.getElementById('gr-config-status')));
    if (archiveWtrBtn) archiveWtrBtn.addEventListener('click', () => runWtrRefresh(document.getElementById('archive-cp-action-status')));

    if (flushBtn) {
        flushBtn.addEventListener('click', async () => {
            const stEl = document.getElementById('gr-config-status');
            const res = await fetch('/api/v1/goodreads/queue/flush', { method: 'POST' });
            if (!res.ok) {
                const err = await res.json().catch(() => ({}));
                if (stEl) {
                    stEl.className = 'text-[11px] text-red-400';
                    stEl.textContent = `⚠️ ${err.detail || `HTTP ${res.status}`}`;
                }
                return;
            }
            loadGoodreadsStatus();
        });
    }

    if (cpSaveBtn) {
        cpSaveBtn.addEventListener('click', async () => {
            const stEl = document.getElementById('cp-config-status');
            if (stEl) {
                stEl.className = 'text-[11px] text-[#9E978D]';
                stEl.textContent = 'Forbinder til CrossPoint Sync...';
            }
            cpSaveBtn.disabled = true;
            try {
                const rawUser = (document.getElementById('cp-username-input')?.value || '').trim();
                const rawPw = (document.getElementById('cp-password-input')?.value || '').trim();
                const payload = {
                    crosspoint_enabled: !!document.getElementById('cp-enabled-checkbox')?.checked,
                    crosspoint_url: (document.getElementById('cp-url-input')?.value || '').trim(),
                    crosspoint_username: rawUser || null,
                    crosspoint_password: rawPw || null,
                    crosspoint_poll_seconds: parseInt(document.getElementById('cp-poll-sec-input')?.value || '300', 10),
                    verify: true,
                    sync_now: true,
                };
                const res = await fetch('/api/v1/goodreads/crosspoint/config', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload),
                });
                const data = await res.json().catch(() => ({}));
                if (data.verification?.valid) {
                    if (stEl) {
                        stEl.className = 'text-[11px] text-emerald-400';
                        stEl.textContent = `✓ Forbundet (${data.verification.sample_count || 0} seneste bøger)`;
                    }
                    const pwEl = document.getElementById('cp-password-input');
                    if (pwEl) pwEl.value = '';
                } else if (data.verification) {
                    if (stEl) {
                        stEl.className = 'text-[11px] text-red-400';
                        stEl.textContent = `⚠️ ${data.verification.error}`;
                    }
                } else if (stEl) {
                    stEl.className = 'text-[11px] text-[#CFC9BF]';
                    stEl.textContent = 'Gemt.';
                }
                loadGoodreadsStatus();
            } finally {
                cpSaveBtn.disabled = false;
            }
        });
    }

    const runCpSyncNow = async (stEl) => {
        if (stEl) {
            stEl.className = 'text-[11px] text-[#9E978D]';
            stEl.textContent = 'Synkroniserer fra CrossPoint...';
        }
        const res = await fetch('/api/v1/goodreads/crosspoint/sync', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ include_old_finished: false, force_all: false }),
        });
        const data = await res.json().catch(() => ({}));
        if (stEl) {
            stEl.className = data.status === 'ok' ? 'text-[11px] text-emerald-400' : 'text-[11px] text-amber-300';
            stEl.textContent = data.status === 'ok'
                ? `✓ Hentet ${data.total_items || 0} · Synket ${data.synced_to_goodreads || 0} til Goodreads`
                : `⚠️ ${data.detail || data.status || 'fejl'}`;
        }
        loadGoodreadsStatus();
    };

    if (cpSyncBtn) cpSyncBtn.addEventListener('click', () => runCpSyncNow(document.getElementById('cp-config-status')));
    if (archiveCpSyncBtn) archiveCpSyncBtn.addEventListener('click', () => runCpSyncNow(document.getElementById('archive-cp-action-status')));

    const webhookTestBtn = document.getElementById('gr-webhook-test-btn');
    if (webhookTestBtn) {
        webhookTestBtn.addEventListener('click', async () => {
            const stEl = document.getElementById('gr-config-status');
            const url = (document.getElementById('gr-webhook-input')?.value || '').trim();
            if (stEl) {
                stEl.className = 'text-[11px] text-[#9E978D]';
                stEl.textContent = 'Sender test-webhook...';
            }
            const res = await fetch('/api/v1/goodreads/webhook/test', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ notify_webhook_url: url || null }),
            });
            const data = await res.json().catch(() => ({}));
            if (stEl) {
                stEl.className = res.ok ? 'text-[11px] text-emerald-400' : 'text-[11px] text-red-400';
                stEl.textContent = res.ok
                    ? `✓ Test-webhook sendt (HTTP ${data.http_status})`
                    : `⚠️ ${data.detail || 'Webhook fejlede'}`;
            }
        });
    }
}

document.addEventListener('DOMContentLoaded', initStore);

