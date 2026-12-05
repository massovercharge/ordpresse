// Ordpresse Lyn-Henter (Userscript / Bookmarklet worker)
(async function() {
  const m = location.hash.match(/ordpresse_id=([^&]+)/);
  const o = location.hash.match(/ordpresse_origin=([^&]+)/);
  const l = location.hash.match(/limit=(\d+)/);
  const tk = location.hash.match(/ordpresse_token=([^&]+)/);
  const tok = tk ? decodeURIComponent(tk[1]) : "";
  const authH = tok ? {"X-Ordpresse-Token": tok} : {};
  const bid = m ? m[1] : prompt("Indtast Ordpresse Build-ID:");
  const host = o ? decodeURIComponent(o[1]) : window.location.origin;
  if (!bid) return;
  if (!/^https?:\/\/[^/\s]+/i.test(host)) return;
  if (!location.hostname.includes("ordnet.dk")) {
    location.href = "https://ordnet.dk/ods/ordbog?query=ordbog#ordpresse_id=" + bid + "&ordpresse_origin=" + encodeURIComponent(location.origin) + (tok ? "&ordpresse_token=" + encodeURIComponent(tok) : "") + (l ? "&limit=" + l[1] : "");
    return;
  }
  const box = document.createElement("div");
  box.style = "position:fixed;bottom:20px;right:20px;z-index:999999;background:#111827;color:#fef3c7;padding:16px 20px;border:2px solid #f59e0b;border-radius:12px;font-family:sans-serif;box-shadow:0 10px 25px rgba(0,0,0,0.5);min-width:300px;max-width:400px;";
  document.body.appendChild(box);

  let stopped = false;
  const stopBtn = document.createElement("button");
  stopBtn.innerText = "⏹ Stop & afslut ordbog nu";
  stopBtn.style = "margin-top:10px;padding:6px 12px;background:#b91c1c;color:#fff;border:none;border-radius:6px;font-weight:bold;cursor:pointer;font-size:12px;display:block;width:100%;";
  stopBtn.onclick = async () => {
    stopped = true;
    box.innerHTML = "<b>⏹ Stopper...</b> Sender afslutning til serveren...";
    try {
      await fetch(host + "/api/build/" + bid + "/skip-queue", { method: "POST", headers: authH });
    } catch(e) {}
    box.innerHTML = "<b>✅ Stoppet!</b> Ordbogen færdiggøres nu med de hentede ord.<br>Du kan lukke denne fane.";
  };

  const url = host + "/api/build/" + bid + "/missing-words" + (l ? "?limit=" + l[1] : "");
  const res = await fetch(url, { headers: authH });
  const data = await res.json();
  const items = data.items || (data.words || []).map(w => ({word: w, target: "ods", priority: 1}));

  if (items.length === 0) {
    box.innerHTML = "<b>✅ Ingen ord mangler!</b> Alle ord er allerede fundet.";
    return;
  }

  const contentDiv = document.createElement("div");
  box.appendChild(contentDiv);
  box.appendChild(stopBtn);

  // Progressive pacing and jitter based on batch size
  let baseDelay = 350;
  let jitterRange = 150;
  if (items.length > 500) {
    baseDelay = 1100;
    jitterRange = 700;
  } else if (items.length > 250) {
    baseDelay = 650;
    jitterRange = 450;
  } else if (items.length > 100) {
    baseDelay = 450;
    jitterRange = 250;
  }

  async function fetchOrdnetRetry(fetchUrl) {
    while (!stopped) {
      const res = await fetch(fetchUrl);
      if (res.status === 429) {
        contentDiv.innerHTML = "<b>⚠️ ordnet.dk bad om en pause (HTTP 429).</b><br>Venter 20 sekunder før automatisk genoptagelse...";
        baseDelay += 400;
        jitterRange += 300;
        await new Promise(r => setTimeout(r, 20000));
        continue;
      }
      return res;
    }
    return null;
  }

  for (let i = 0; i < items.length; i++) {
    if (stopped) break;
    const it = items[i];
    const w = typeof it === "string" ? it : it.word;
    const target = (it && it.target === "ddo") ? "ddo" : "ods";
    const prio = (it && it.priority) ? it.priority : 1;
    const fallbackWord = (it && it.fallback_word) ? it.fallback_word : w;
    const prioLabel = prio === 2 ? " [Prio 2: DDO]" : (target === "ddo" ? " [Prio 1: DDO]" : " [Prio 1: ODS]");
    contentDiv.replaceChildren();
    const titleB = document.createElement("b");
    titleB.textContent = "⚡ Ordpresse Lyn-Henter";
    contentDiv.appendChild(titleB);
    contentDiv.appendChild(document.createElement("br"));
    contentDiv.appendChild(document.createTextNode("Henter "));
    const countB = document.createElement("b");
    countB.textContent = (i + 1) + " / " + items.length;
    contentDiv.appendChild(countB);
    contentDiv.appendChild(document.createTextNode(prioLabel + ": "));
    const codeEl = document.createElement("code");
    codeEl.style.color = "#f59e0b";
    codeEl.style.fontSize = "14px";
    codeEl.textContent = w;
    contentDiv.appendChild(codeEl);

    try {
      const primaryEndpoint = target === "ddo" ? "https://ordnet.dk/ddo/ordbog?query=" : "https://ordnet.dk/ods/ordbog?query=";
      const r = await fetch(primaryEndpoint + encodeURIComponent(w));

      if (r.status === 429) {
        contentDiv.innerHTML = "<b>⚠️ ordnet.dk bad om en pause (HTTP 429).</b><br>Venter 20 sekunder før automatisk genoptagelse...";
        baseDelay += 400;
        jitterRange += 300;
        await new Promise(res => setTimeout(res, 20000));
        i--;
        continue;
      }

      if (r.ok) {
        const html = await r.text();
        const isPrio1 = prio === 1;
        const subRes = await fetch(host + "/api/cache/submit", {
          method: "POST",
          headers: Object.assign({"Content-Type": "application/json"}, authH),
          body: JSON.stringify({word: w, html: html, build_id: bid, final: !isPrio1})
        });
        let subData = {};
        try { subData = await subRes.json(); } catch(e) {}

        if (isPrio1 && !subData.found && !stopped) {
          await new Promise(res => setTimeout(res, 250));
          const secondaryEndpoint = target === "ddo" ? "https://ordnet.dk/ods/ordbog?query=" : "https://ordnet.dk/ddo/ordbog?query=";
          const r2 = await fetchOrdnetRetry(secondaryEndpoint + encodeURIComponent(fallbackWord));
          if (r2 && r2.ok && !stopped) {
            const html2 = await r2.text();
            await fetch(host + "/api/cache/submit", {
              method: "POST",
              headers: Object.assign({"Content-Type": "application/json"}, authH),
              body: JSON.stringify({word: w, html: html2, build_id: bid, fallback_word: fallbackWord, final: true})
            });
          } else if (!stopped) {
            await fetch(host + "/api/cache/submit", {
              method: "POST",
              headers: Object.assign({"Content-Type": "application/json"}, authH),
              body: JSON.stringify({word: w, html: html, build_id: bid, final: true})
            });
          }
        }
      } else {
        console.warn("Uventet HTTP status for " + w + ": " + r.status);
      }
    } catch (e) {
      console.error("Fejl under hentning af " + w + ":", e);
    }

    const progressiveExtra = (i > 500) ? Math.min(500, Math.floor((i - 500) / 100) * 50) : 0;
    const actualDelay = baseDelay + progressiveExtra + Math.floor(Math.random() * jitterRange);
    await new Promise(r => setTimeout(r, actualDelay));
  }

  if (!stopped) {
    try {
      await fetch(host + "/api/build/" + bid + "/skip-queue", { method: "POST", headers: authH });
    } catch(e) {}
    box.innerHTML = "<b>✅ Færdig!</b> Alle " + items.length + " ord er sendt til Ordpresse.<br>Serveren kompilerer nu din ordbog færdig.";
  }
})();
