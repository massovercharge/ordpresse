/**
 * 5-Domain Tab & Sub-Tab Navigation Controller for Den Danske Ordpresse
 * Supports per-domain material themes (`data-domain`) and full backward compatibility
 * for legacy tab IDs and URL hashes.
 */

const VALID_TABS = [
    'tab-discovery',
    'tab-search',
    'tab-archive',
    'tab-dictionary',
    'tab-admin'
];

const TAB_DOMAIN_MAP = {
    'tab-discovery': 'discovery',
    'tab-search': 'search',
    'tab-archive': 'library',
    'tab-dictionary': 'dictionary',
    'tab-admin': 'settings'
};

// Map old top-level tab IDs to [newPrimaryTab, subTabId]
const LEGACY_TAB_ALIASES = {
    'tab-build': ['tab-dictionary', 'build'],
    'tab-devices': ['tab-admin', 'devices'],
    'tab-store': ['tab-admin', 'plugins']
};

const LEGACY_HASH_MAP = {
    '#discovery-section': ['tab-discovery', 'feeds'],
    '#discovery-taste-admin-section': ['tab-discovery', 'taste'],
    '#annas-search-section': ['tab-search', null],
    '#books-archive-section': ['tab-archive', 'books'],
    '#goodreads-sync-section': ['tab-archive', 'sync'],
    '#articles-and-udklip-section': ['tab-archive', 'articles'],
    '#build-form': ['tab-dictionary', 'build'],
    '#tab-build': ['tab-dictionary', 'build'],
    '#koreader-plugin-section': ['tab-admin', 'devices'],
    '#tab-devices': ['tab-admin', 'devices'],
    '#plugin-store-section': ['tab-admin', 'plugins'],
    '#tab-store': ['tab-admin', 'plugins'],
    '#goodreads-crosspoint-settings-section': ['tab-admin', 'integrations']
};

function isValidTab(tabId) {
    if (VALID_TABS.includes(tabId)) return true;
    const el = document.getElementById(tabId);
    return !!(el && el.classList && el.classList.contains('tab-panel'));
}

function _triggerSubTabLoaders(group, subId) {
    if (group === 'discovery' && subId === 'taste') {
        if (typeof window.loadDiscoveryTasteSection === 'function') window.loadDiscoveryTasteSection();
    } else if (group === 'archive') {
        if (subId === 'books' && typeof window.loadBooksArchive === 'function') window.loadBooksArchive();
        if (subId === 'sync' && typeof window.loadGoodreadsStatus === 'function') window.loadGoodreadsStatus();
        if (subId === 'articles') {
            if (typeof window.loadSavedArticles === 'function') window.loadSavedArticles();
            if (typeof window.loadUdklipData === 'function') window.loadUdklipData();
        }
    } else if (group === 'dictionary') {
        if (subId === 'lookup' && !window._previewInitialLoaded && typeof window.doPreviewLookup === 'function') {
            window.doPreviewLookup('lægdslemmer');
        } else if (subId === 'build') {
            if (typeof window.loadArchivePickerBooks === 'function') window.loadArchivePickerBooks();
            if (typeof window.loadLookupMisses === 'function') window.loadLookupMisses();
        }
    } else if (group === 'settings') {
        if (subId === 'integrations') {
            if (typeof window.loadGoodreadsStatus === 'function') window.loadGoodreadsStatus();
            if (typeof window.loadDiscoveryConfigSection === 'function') window.loadDiscoveryConfigSection();
        } else if (subId === 'devices') {
            if (typeof window.loadApiKeys === 'function') window.loadApiKeys();
        } else if (subId === 'plugins') {
            if (!window._storeMirrorsLoaded && typeof window.loadStoreMirrors === 'function') window.loadStoreMirrors(false);
        } else if (subId === 'system') {
            if (typeof window.loadAdminStats === 'function') window.loadAdminStats();
        }
    }
}

function switchSubTab(group, subId, triggerLoaders = true) {
    if (!group || !subId) return;

    document.querySelectorAll(`.subtab-panel[data-subtab-group="${group}"]`).forEach(panel => {
        if (panel.getAttribute('data-subtab-panel') === subId) {
            panel.classList.remove('hidden');
        } else {
            panel.classList.add('hidden');
        }
    });

    document.querySelectorAll(`[data-subtab-group="${group}"][data-subtab]`).forEach(btn => {
        const isAct = btn.getAttribute('data-subtab') === subId;
        btn.classList.toggle('active', isAct);
        btn.setAttribute('aria-selected', isAct ? 'true' : 'false');
        if (isAct && typeof btn.scrollIntoView === 'function') {
            btn.scrollIntoView({ behavior: 'smooth', inline: 'nearest', block: 'nearest' });
        }
    });

    if (triggerLoaders) {
        _triggerSubTabLoaders(group, subId);
    }

    if (group === 'discovery') {
        if (subId === 'taste') {
            document.querySelectorAll('.discovery-pill').forEach(btn => {
                btn.className = 'discovery-pill px-3.5 py-1.5 rounded-full text-xs font-medium border border-[#2C2823] bg-[#1A1815] text-[#CFC9BF] whitespace-nowrap cursor-pointer tap-feedback';
            });
        } else if (typeof window._refreshDiscoveryPillStyles === 'function') {
            window._refreshDiscoveryPillStyles();
        }
    }
}

window.toggleArchiveDrawer = function (drawerName) {
    const uploadDrawer = document.getElementById('archive-upload-drawer');
    const opdsDrawer = document.getElementById('archive-opds-drawer');
    const booksPanel = document.querySelector('.subtab-panel[data-subtab-group="archive"][data-subtab-panel="books"]');
    const isOnBooks = booksPanel && !booksPanel.classList.contains('hidden');
    const target = drawerName === 'opds' ? opdsDrawer : uploadDrawer;
    const other = drawerName === 'opds' ? uploadDrawer : opdsDrawer;

    if (other) other.classList.add('hidden');
    if (target) {
        if (!isOnBooks) {
            switchSubTab('archive', 'books', false);
            target.classList.remove('hidden');
        } else {
            target.classList.toggle('hidden');
        }
    }

    const upBtn = document.getElementById('btn-toggle-archive-upload');
    const opBtn = document.getElementById('btn-toggle-archive-opds');
    if (upBtn) upBtn.classList.toggle('domain-pill-active', !!(uploadDrawer && !uploadDrawer.classList.contains('hidden')));
    if (opBtn) opBtn.classList.toggle('domain-pill-active', !!(opdsDrawer && !opdsDrawer.classList.contains('hidden')));
};

function switchTab(tabId, updateHash = true, subTabId = null) {
    // Resolve legacy tab aliases transparently
    if (LEGACY_TAB_ALIASES[tabId]) {
        const [mappedTab, mappedSub] = LEGACY_TAB_ALIASES[tabId];
        tabId = mappedTab;
        if (!subTabId) subTabId = mappedSub;
    }

    if (!isValidTab(tabId)) {
        tabId = 'tab-discovery';
    }

    // Apply per-domain material theme to <body>
    const domain = TAB_DOMAIN_MAP[tabId] || 'discovery';
    if (document.body && document.body.dataset) {
        document.body.dataset.domain = domain;
    }

    // Update top-level panels
    document.querySelectorAll('.tab-panel').forEach(panel => {
        if (panel.id === tabId) {
            panel.classList.remove('hidden');
        } else {
            panel.classList.add('hidden');
        }
    });

    // Update both desktop tabs and native mobile bottom nav buttons
    document.querySelectorAll('.tab-btn, .bottom-tab-btn').forEach(btn => {
        const target = btn.getAttribute('data-target');
        const isActive = target === tabId;
        btn.classList.toggle('active', isActive);
        btn.setAttribute('aria-selected', isActive ? 'true' : 'false');
    });

    // Switch sub-tab if requested
    const groupMap = {
        'tab-discovery': 'discovery',
        'tab-archive': 'archive',
        'tab-dictionary': 'dictionary',
        'tab-admin': 'settings'
    };
    if (subTabId && groupMap[tabId]) {
        switchSubTab(groupMap[tabId], subTabId, false);
    } else if (tabId === 'tab-discovery') {
        switchSubTab('discovery', 'feeds', false);
    }

    // Sync URL hash
    if (updateHash) {
        if (history.replaceState) {
            history.replaceState(null, null, '#' + tabId);
        } else {
            window.location.hash = '#' + tabId;
        }
    }

    // Contextual data loaders when entering a domain
    if (tabId === 'tab-discovery') {
        if (subTabId === 'taste') {
            if (typeof window.loadDiscoveryTasteSection === 'function') window.loadDiscoveryTasteSection();
        } else if (typeof window.loadDiscoveryTab === 'function') {
            window.loadDiscoveryTab();
        }
    } else if (tabId === 'tab-search') {
        if (typeof window.loadBooksArchive === 'function') window.loadBooksArchive();
        if (!window._storeMirrorsLoaded && typeof window.loadStoreMirrors === 'function') window.loadStoreMirrors(false);
    } else if (tabId === 'tab-archive') {
        let activeArchiveSub = subTabId;
        if (!activeArchiveSub) {
            const actBtn = document.querySelector('[data-subtab-group="archive"][data-subtab].active');
            activeArchiveSub = actBtn ? actBtn.getAttribute('data-subtab') : 'books';
        }
        _triggerSubTabLoaders('archive', activeArchiveSub);
    } else if (tabId === 'tab-dictionary') {
        let activeDictSub = subTabId;
        if (!activeDictSub) {
            const actBtn = document.querySelector('[data-subtab-group="dictionary"][data-subtab].active');
            activeDictSub = actBtn ? actBtn.getAttribute('data-subtab') : 'lookup';
        }
        _triggerSubTabLoaders('dictionary', activeDictSub);
    } else if (tabId === 'tab-admin') {
        let activeSettingsSub = subTabId;
        if (!activeSettingsSub) {
            const actBtn = document.querySelector('[data-subtab-group="settings"][data-subtab].active');
            activeSettingsSub = actBtn ? actBtn.getAttribute('data-subtab') : 'integrations';
        }
        _triggerSubTabLoaders('settings', activeSettingsSub);
    }
}

window.switchTab = switchTab;
window.switchSubTab = switchSubTab;

function initTabs() {
    // Primary desktop + mobile bottom tab clicks
    document.querySelectorAll('.tab-btn, .bottom-tab-btn').forEach(btn => {
        btn.addEventListener('click', (e) => {
            e.preventDefault();
            const target = btn.getAttribute('data-target');
            if (target) {
                switchTab(target);
                window.scrollTo({ top: 0, behavior: 'auto' });
            }
        });
    });

    // Sub-tab / settings-rail delegation + cross-tab [data-tab-switch]
    document.addEventListener('click', (e) => {
        const switchTrigger = e.target.closest('[data-tab-switch]');
        if (switchTrigger) {
            e.preventDefault();
            const target = switchTrigger.getAttribute('data-tab-switch');
            const sub = switchTrigger.getAttribute('data-subtab') || null;
            if (target) {
                switchTab(target, true, sub);
                const scrollTarget = switchTrigger.getAttribute('data-scroll-to');
                if (scrollTarget) {
                    const el = document.getElementById(scrollTarget);
                    if (el) el.scrollIntoView({ behavior: 'smooth' });
                } else {
                    window.scrollTo({ top: 0, behavior: 'auto' });
                }
            }
            return;
        }

        const subTrigger = e.target.closest('[data-subtab-group][data-subtab]');
        if (subTrigger) {
            e.preventDefault();
            const group = subTrigger.getAttribute('data-subtab-group');
            const subId = subTrigger.getAttribute('data-subtab');
            switchSubTab(group, subId, true);
        }
    });

    // Determine initial tab from hash (defaults to tab-discovery)
    const initialHash = window.location.hash;
    if (LEGACY_HASH_MAP[initialHash]) {
        const [tab, sub] = LEGACY_HASH_MAP[initialHash];
        switchTab(tab, true, sub);
    } else if (initialHash && initialHash.startsWith('#')) {
        const cleanId = initialHash.substring(1);
        if (LEGACY_TAB_ALIASES[cleanId]) {
            const [tab, sub] = LEGACY_TAB_ALIASES[cleanId];
            switchTab(tab, true, sub);
        } else if (isValidTab(cleanId)) {
            switchTab(cleanId, false);
        } else {
            switchTab('tab-discovery', false);
        }
    } else {
        switchTab('tab-discovery', false);
    }

    // Handle browser back/forward
    window.addEventListener('hashchange', () => {
        const hash = window.location.hash;
        if (LEGACY_HASH_MAP[hash]) {
            const [tab, sub] = LEGACY_HASH_MAP[hash];
            switchTab(tab, false, sub);
        } else if (hash && hash.startsWith('#')) {
            const cleanId = hash.substring(1);
            if (LEGACY_TAB_ALIASES[cleanId]) {
                const [tab, sub] = LEGACY_TAB_ALIASES[cleanId];
                switchTab(tab, false, sub);
            } else if (isValidTab(cleanId)) {
                switchTab(cleanId, false);
            }
        }
    });
}

document.addEventListener('DOMContentLoaded', initTabs);
