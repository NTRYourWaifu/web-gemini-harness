// ==UserScript==
// @name         Web Gemini Harness - 對話擷取存本機
// @namespace    web-gemini-harness
// @version      1.1.0
// @description  每回合寫完，把這場對話全文送到本機 Harness（127.0.0.1:18791/turns）存檔。只讀畫面，不額外打 Google API。
// @match        https://gemini.google.com/*
// @grant        GM_xmlhttpRequest
// @connect      127.0.0.1
// @connect      localhost
// @run-at       document-idle
// ==/UserScript==
// 狀態寫在 <html data-harness-capture="…">，方便本機除錯。
// 選擇器與文字清理借自 davidmalko87/gemini-chat-exporter（MIT）。Gemini 改版抓不到時先改 SEL。
(function () {
  "use strict";
  const ENDPOINT = "http://127.0.0.1:18791/turns";
  const SEL = {
    container: ".conversation-container",
    user: ["user-query .query-text", "user-query", ".query-text"],
    model: ["model-response .markdown", ".model-response-text", "model-response"],
    raw: ["model-response"],
    stop: 'button[aria-label*="停止"], button[aria-label*="Stop"]',
    mode: 'button[aria-label*="模式挑選器"]',
  };
  const NBSP = new RegExp("[" + String.fromCharCode(0xa0, 0x202f) + "]", "g");
  const clean = (t) => !t ? "" : t.replace(NBSP, " ").replace(/\r\n?/g, "\n")
    .replace(/^\s*(you said|gemini said|你說了|gemini 說了)[:\s]*/i, "")
    .split("\n").map((l) => l.replace(/[ \t]+/g, " ").replace(/\s+$/, "")).join("\n")
    .replace(/\n{3,}/g, "\n\n").trim();
  const pick = (root, sels) => {
    for (const s of sels) { const el = root.querySelector(s); if (el && el.innerText && el.innerText.trim()) return el.innerText; }
    return "";
  };
  const convId = () => (location.pathname.match(/\/(?:app|gem\/[^/]+)\/([0-9a-zA-Z_-]+)/) || [])[1] || "";
  const now = () => { const d = new Date(), p = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`; };

  let lastConv = "", lastSig = "", seen = [], firstScrape = true;

  function scrape() {
    const turns = [];
    for (const c of document.querySelectorAll(SEL.container)) {
      turns.push({ user: clean(pick(c, SEL.user)), model: clean(pick(c, SEL.model)), raw: clean(pick(c, SEL.raw)) });
    }
    return turns;
  }

  const mark = (state) => { try {
    document.documentElement.setAttribute("data-harness-capture", JSON.stringify({ v: "1.1.0", t: now(), state }));
  } catch (e) {} };

  function send(payload) {
    mark("sending " + payload.turns.length);
    try {
      GM_xmlhttpRequest({ method: "POST", url: ENDPOINT, data: JSON.stringify(payload),
        headers: { "Content-Type": "application/json", "X-Hub": "1" }, timeout: 8000,
        onload: (r) => mark("sent " + r.status + " " + String(r.responseText || "").slice(0, 80)),
        onerror: (r) => mark("error " + JSON.stringify(r && (r.error || r.statusText || r.status) || "")),
        ontimeout: () => mark("timeout") });
    } catch (e) { mark("throw " + e); }
  }

  function tick() {
    const id = convId();
    if (!id) { lastConv = ""; return; }
    if (id !== lastConv) { lastConv = id; lastSig = ""; seen = []; firstScrape = true; }
    const turns = scrape();
    if (!turns.length) return;
    // 這個分頁裡第一次看到每一回合的時間；一進來就已經在畫面上的舊回合不給時間（伺服器沿用舊的）
    for (let i = seen.length; i < turns.length; i++) seen.push(firstScrape ? "" : now());
    firstScrape = false;
    if (document.querySelector(SEL.stop)) return;            // 還在寫，寫完再送
    if (convId() !== id) return;                             // 換頁中途不送
    const sig = id + ":" + turns.length + ":" + turns.reduce((a, t) => a + t.user.length + t.raw.length, 0);
    if (sig === lastSig) return;
    lastSig = sig;
    const mode = document.querySelector(SEL.mode);
    send({
      conv_id: id, url: location.href, title: document.title.replace(/\s*-\s*Google Gemini\s*$/, ""),
      model: mode ? (mode.getAttribute("aria-label") || "").replace(/^.*目前為「(.+)」模式.*$/, "$1") : "",
      turns: turns.map((t, i) => Object.assign(t, seen[i] ? { seen: seen[i], done: i === turns.length - 1 ? now() : "" } : {})),
    });
  }

  mark("started");
  setInterval(() => { try { tick(); } catch (e) { mark("tick error " + e); } }, 2000);
})();
