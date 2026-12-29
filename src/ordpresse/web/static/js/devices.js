/**
 * KOReader Devices & API Keys Management Controller
 */

async function loadApiKeys() {
    const apiKeysTbody = document.getElementById('api-keys-tbody');
    if (!apiKeysTbody) return;

    try {
        const res = await fetch('/api/v1/keys');
        if (res.status === 401) {
            apiKeysTbody.innerHTML = '<tr class="block sm:table-row"><td colspan="6" class="block sm:table-cell py-4 px-3 text-center text-amber-400">Log ind påkrævet for at se enhedsnøgler.</td></tr>';
            return;
        }
        const keys = await res.json();
        if (!Array.isArray(keys) || keys.length === 0) {
            apiKeysTbody.innerHTML = '<tr class="block sm:table-row"><td colspan="6" class="block sm:table-cell py-6 px-3 text-center text-[#7D766D] italic">Ingen enhedsnøgler oprettet endnu. Generer en ovenfor!</td></tr>';
            return;
        }

        apiKeysTbody.innerHTML = keys.map(k => {
            const isActive = k.is_active === 1;
            const statusBadge = isActive
                ? '<span class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-semibold bg-emerald-500/10 text-emerald-400 border border-emerald-500/20">● Aktiv</span>'
                : '<span class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-semibold bg-red-500/10 text-red-400 border border-red-500/20">○ Tilbagekaldt</span>';

            let lastUsedStr = "Aldrig brugt";
            if (k.last_used_at) {
                try {
                    const d = new Date(k.last_used_at);
                    lastUsedStr = d.toLocaleDateString('da-DK', { day: '2-digit', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' });
                } catch (e) {
                    lastUsedStr = k.last_used_at;
                }
            }

            const actionBtn = isActive
                ? `<button type="button" onclick="revokeApiKey(${k.id})" class="px-3 py-1.5 min-h-[36px] bg-red-500/15 text-red-300 border border-red-500/30 rounded-lg text-[11px] font-medium cursor-pointer">Tilbagekald</button>`
                : `<button type="button" onclick="deleteApiKey(${k.id})" class="px-3 py-1.5 min-h-[36px] bg-[#221F1B] text-[#9E978D] border border-[#2C2823] rounded-lg text-[11px] font-medium cursor-pointer">Slet</button>`;

            const lookups = (typeof k.lookup_count === 'number') ? k.lookup_count.toLocaleString('da-DK') : (k.lookup_count || 0);

            return `
                <tr class="block sm:table-row p-3 sm:p-0 space-y-2 sm:space-y-0">
                    <td class="block sm:table-cell sm:py-2.5 sm:px-3 font-medium text-[#EFECE6]">
                        <div class="flex items-center justify-between gap-2 sm:block">
                            <span class="break-words">${escapeHtml(k.device_name)}</span>
                            <span class="sm:hidden shrink-0">${statusBadge}</span>
                        </div>
                    </td>
                    <td class="block sm:table-cell sm:py-2.5 sm:px-3">
                        <div class="flex items-center justify-between gap-2 sm:block">
                            <span class="font-mono text-[11px] bg-[#12110F] text-[#D4A359] px-2 py-0.5 rounded border border-[#2C2823]">${escapeHtml(k.key_prefix)}...</span>
                            <span class="sm:hidden text-[11px] text-[#9E978D]">${lookups} opslag</span>
                        </div>
                    </td>
                    <td class="sm:py-2.5 sm:px-3 hidden sm:table-cell">${statusBadge}</td>
                    <td class="sm:py-2.5 sm:px-3 text-[#CFC9BF] font-mono hidden sm:table-cell">${lookups}</td>
                    <td class="sm:py-2.5 sm:px-3 text-[#9E978D] text-[11px] hidden md:table-cell">${lastUsedStr}</td>
                    <td class="block sm:table-cell sm:py-2.5 sm:px-3 sm:text-right">
                        <div class="flex items-center justify-between gap-2 sm:justify-end">
                            <span class="sm:hidden text-[10px] text-[#7D766D]">${lastUsedStr}</span>
                            ${actionBtn}
                        </div>
                    </td>
                </tr>
            `;
        }).join('');
    } catch (err) {
        console.error("Fejl ved hentning af API-nøgler:", err);
        apiKeysTbody.innerHTML = `<tr class="block sm:table-row"><td colspan="6" class="block sm:table-cell py-4 px-3 text-center text-red-400">Kunne ikke hente enhedsnøgler: ${escapeHtml(err.message)}</td></tr>`;
    }
}

window.revokeApiKey = async function (keyId) {
    if (!confirm("Er du sikker på, at du vil tilbagekalde denne API-nøgle? Enheden vil ikke længere have adgang til online opslag.")) return;
    try {
        const res = await fetch(`/api/v1/keys/${keyId}/revoke`, { method: 'POST' });
        if (res.ok) {
            loadApiKeys();
        } else {
            alert("Kunne ikke tilbagekalde nøgle.");
        }
    } catch (e) {
        alert("Fejl ved tilbagekaldelse: " + e.message);
    }
};

window.deleteApiKey = async function (keyId) {
    if (!confirm("Vil du slette denne nøgle permanent fra databasen?")) return;
    try {
        const res = await fetch(`/api/v1/keys/${keyId}`, { method: 'DELETE' });
        if (res.ok) {
            loadApiKeys();
        } else {
            alert("Kunne ikke slette nøgle.");
        }
    } catch (e) {
        alert("Fejl ved sletning: " + e.message);
    }
};

function initDevices() {
    const provisionForm = document.getElementById('provision-form');
    const deviceNameInput = document.getElementById('device-name-input');
    const endpointUrlInput = document.getElementById('endpoint-url-input');
    const provisionSubmitBtn = document.getElementById('provision-submit-btn');
    const provisionFeedback = document.getElementById('provision-feedback');
    const refreshKeysBtn = document.getElementById('refresh-keys-btn');

    if (refreshKeysBtn) {
        refreshKeysBtn.addEventListener('click', () => loadApiKeys());
    }

    if (provisionForm) {
        provisionForm.addEventListener('submit', async (e) => {
            e.preventDefault();
            const deviceName = deviceNameInput.value.trim();
            const endpointUrl = endpointUrlInput.value.trim() || `${window.location.origin}/api/v1/koreader/lookup`;

            if (!deviceName) return;

            provisionSubmitBtn.disabled = true;
            provisionSubmitBtn.classList.add('opacity-50', 'cursor-not-allowed');
            provisionFeedback.className = 'text-xs p-3 rounded-lg bg-blue-500/10 border border-blue-500/30 text-blue-300 block';
            provisionFeedback.textContent = '⚡ Genererer API-nøgle og pakker ordpresse.koplugin.zip...';

            try {
                const customKeyEl = document.getElementById('custom-key-input');
                const customKeyVal = customKeyEl ? customKeyEl.value.trim() : null;

                const res = await fetch('/api/v1/keys/provision', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        device_name: deviceName,
                        endpoint_url: endpointUrl,
                        custom_key: customKeyVal || undefined
                    })
                });

                if (!res.ok) {
                    const err = await res.json().catch(() => ({ detail: 'Ukendt serverfejl' }));
                    throw new Error(err.detail || `HTTP ${res.status}`);
                }

                const blob = await res.blob();
                const contentDisp = res.headers.get('Content-Disposition') || '';
                let filename = `ordpresse-koplugin-${deviceName.toLowerCase().replace(/[^a-z0-9_-]+/g, '-')}.zip`;
                const match = contentDisp.match(/filename="?([^";]+)"?/);
                if (match && match[1]) filename = match[1];

                const url = window.URL.createObjectURL(blob);
                const a = document.createElement('a');
                a.href = url;
                a.download = filename;
                document.body.appendChild(a);
                a.click();
                a.remove();
                window.URL.revokeObjectURL(url);

                const pluginVer = res.headers.get('X-Plugin-Version') || window.ordpressePluginVersion || '1.2.6';
                const rawKeyHeader = res.headers.get('X-Raw-Api-Key');
                if (rawKeyHeader) {
                    try {
                        localStorage.setItem('ordpresse_api_key', rawKeyHeader);
                        const opdsApiKeyInput = document.getElementById('opds-api-key-input');
                        if (opdsApiKeyInput) {
                            opdsApiKeyInput.value = rawKeyHeader;
                            if (typeof updateOpdsUrl === 'function') updateOpdsUrl();
                        }
                    } catch (e) { }
                }
                provisionFeedback.className = 'text-xs p-3 rounded-lg bg-emerald-500/10 border border-emerald-500/30 text-emerald-300 block';
                provisionFeedback.textContent = `✅ API-nøgle oprettet for "${deviceName}", og "${filename}" (Plugin v${pluginVer}) er hentet!`;
                deviceNameInput.value = '';

                loadApiKeys();
            } catch (err) {
                provisionFeedback.className = 'text-xs p-3 rounded-lg bg-red-500/10 border border-red-500/30 text-red-300 block';
                provisionFeedback.textContent = `Fejl under generering: ${err.message}`;
            } finally {
                provisionSubmitBtn.disabled = false;
                provisionSubmitBtn.classList.remove('opacity-50', 'cursor-not-allowed');
            }
        });
    }

    // Loaded lazily when entering Opsætning -> Enheder & Nøgler
}
window.loadApiKeys = loadApiKeys;

document.addEventListener('DOMContentLoaded', initDevices);

