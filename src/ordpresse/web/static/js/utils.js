/**
 * Shared utility functions for Ordpresse Web UI
 */

function escapeHtml(text) {
    if (text === null || text === undefined) return '';
    return String(text)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function safeHttpUrl(rawUrl) {
    if (!rawUrl) return '';
    try {
        const u = new URL(String(rawUrl).trim());
        if (u.protocol === 'http:' || u.protocol === 'https:') {
            return u.href;
        }
    } catch (e) { }
    return '';
}

function formatNumber(n) {
    if (typeof n === 'number') {
        return n.toLocaleString('da-DK');
    }
    return n;
}

function formatBytes(bytes) {
    if (!bytes || isNaN(bytes)) return '-';
    if (bytes >= 1024 * 1024 * 1024) {
        return (bytes / (1024 * 1024 * 1024)).toFixed(1) + ' GB';
    }
    if (bytes >= 1024 * 1024) {
        return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
    }
    if (bytes >= 1024) {
        return Math.round(bytes / 1024) + ' KB';
    }
    return bytes + ' B';
}

function formatDate(dateInput) {
    if (!dateInput) return '-';
    try {
        const d = new Date(dateInput);
        if (isNaN(d.getTime())) return dateInput;
        return d.toLocaleDateString('da-DK', {
            day: '2-digit',
            month: 'short',
            year: 'numeric'
        });
    } catch (e) {
        return dateInput;
    }
}

/**
 * Lightweight clipping-free fixed-position tooltip/popover engine for [data-tip].
 * Supports mouse hover & keyboard focus on fine pointers, and click/tap on .help-tip-btn.
 */
(function () {
    if (typeof window === 'undefined' || typeof document === 'undefined') return;
    let tipEl = null;
    let activeTrigger = null;

    function _ensureTipEl() {
        if (!tipEl) {
            tipEl = document.createElement('div');
            tipEl.className = 'ord-tooltip-popover hidden';
            tipEl.setAttribute('role', 'tooltip');
            document.body.appendChild(tipEl);
        }
        return tipEl;
    }

    function _position(trigger) {
        const el = _ensureTipEl();
        const rect = trigger.getBoundingClientRect();
        el.classList.remove('hidden');
        const tw = el.offsetWidth;
        const th = el.offsetHeight;
        const vw = window.innerWidth;
        const vh = window.innerHeight;
        let left = rect.left + rect.width / 2 - tw / 2;
        left = Math.max(12, Math.min(vw - tw - 12, left));
        let top = rect.bottom + 8;
        if (top + th > vh - 12 && rect.top - th - 8 > 12) {
            top = rect.top - th - 8;
        }
        el.style.left = `${Math.round(left)}px`;
        el.style.top = `${Math.round(top)}px`;
    }

    function showTip(trigger) {
        if (!trigger) return;
        let text = trigger.getAttribute('data-tip');
        if (!text) return;
        // Suppress native browser title tooltip so it never overlaps the custom popover
        if (trigger.hasAttribute('title')) {
            trigger.removeAttribute('title');
        }
        const el = _ensureTipEl();
        el.textContent = text;
        activeTrigger = trigger;
        _position(trigger);
    }

    function hideTip() {
        if (tipEl) tipEl.classList.add('hidden');
        activeTrigger = null;
    }

    window.hideOrdTooltip = hideTip;

    function initOrdTooltips() {
        const fineHover = window.matchMedia && window.matchMedia('(hover: hover) and (pointer: fine)').matches;
        if (fineHover) {
            document.addEventListener('pointerover', (e) => {
                const trigger = e.target.closest && e.target.closest('[data-tip]');
                if (trigger) showTip(trigger);
            });
            document.addEventListener('pointerout', (e) => {
                const trigger = e.target.closest && e.target.closest('[data-tip]');
                if (trigger && trigger === activeTrigger) hideTip();
            });
        }
        document.addEventListener('focusin', (e) => {
            const trigger = e.target.closest && e.target.closest('[data-tip]');
            if (!trigger) return;
            let isKeyboardFocus = fineHover;
            try {
                isKeyboardFocus = trigger.matches(':focus-visible');
            } catch (_) { }
            if (isKeyboardFocus) showTip(trigger);
        });
        document.addEventListener('focusout', (e) => {
            const trigger = e.target.closest && e.target.closest('[data-tip]');
            if (trigger && trigger === activeTrigger) hideTip();
        });
        function _closeTopModal(modal) {
            if (!modal) return;
            if (modal.id === 'change-pwd-modal' && typeof window.togglePasswordModal === 'function') {
                window.togglePasswordModal(false);
            } else if (modal.id === 'book-convert-modal' && typeof window.closeBookConvertModal === 'function') {
                window.closeBookConvertModal();
            } else if (modal.id === 'librarian-meta-modal' && typeof window.closeLibrarianModal === 'function') {
                window.closeLibrarianModal();
            } else {
                modal.classList.add('hidden');
            }
        }

        document.addEventListener('click', (e) => {
            const helpBtn = e.target.closest && e.target.closest('.help-tip-btn[data-tip]');
            if (helpBtn) {
                e.preventDefault();
                e.stopPropagation();
                if (activeTrigger === helpBtn) hideTip();
                else showTip(helpBtn);
                return;
            }
            if (e.target && e.target.classList && e.target.classList.contains('modal-overlay') && !e.target.classList.contains('hidden')) {
                _closeTopModal(e.target);
                return;
            }
            if (activeTrigger) hideTip();
        });
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') {
                if (activeTrigger) {
                    hideTip();
                    return;
                }
                const openModals = document.querySelectorAll('.modal-overlay:not(.hidden)');
                if (openModals.length > 0) {
                    _closeTopModal(openModals[openModals.length - 1]);
                }
            }
        });
        window.addEventListener('scroll', () => {
            if (activeTrigger) hideTip();
        }, { passive: true, capture: true });
    }

    document.addEventListener('DOMContentLoaded', initOrdTooltips);
})();

