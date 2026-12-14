// ==UserScript==
// @name         Web Gemini Harness - 浮動面板與自動喚醒
// @namespace    web-gemini-harness
// @version      1.15.3
// @description  右下角星圖小視窗＋對話內步驟列投影：定時／背景工作完成自動喚醒、常駐 MCP 快捷插入與清單管理（新增／改名／刪除）、自動偵測本機 MCP 扳手行改寫為工具動作與目的、即時上下文預估、開場按鈕、自動按始終允許、背景完成提醒。
// @match        https://gemini.google.com/*
// @grant        GM_xmlhttpRequest
// @connect      127.0.0.1
// @run-at       document-idle
// ==/UserScript==
// 使用前請在下方常駐列的「管理」面板填入你在 Gemini 網頁端設定的 MCP 連接器名稱（預設佔位：My Local Harness）。
(function () {
  "use strict";
  const HARNESS = "http://127.0.0.1:18791";
  const SEL = {
    editor: "rich-textarea .ql-editor",
    stop: 'button[aria-label*="停止"], button[aria-label*="Stop"]',
    send: 'button[aria-label="傳送訊息"], button[aria-label="Send message"], button[aria-label="发送消息"], button.send-button',
    query: "user-query",
  };

  const pad = (n) => String(n).padStart(2, "0");
  const now = () => { const d = new Date();
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`; };
  // 這個分頁是哪個帳號：從右上帳號鈕讀信箱（不同設定檔可能都是 /u/0，認網址分不開）；額度照它分開記
  const acct = () => { const a = document.querySelector('a[aria-label*="@"]'); const m = a && (a.getAttribute("aria-label") || "").match(/[\w.+-]+@[\w.-]+/); return encodeURIComponent(m ? m[0].toLowerCase() : ""); };
  const convId = () => (location.pathname.match(/\/(?:app|gem\/[^/]+)\/([0-9a-zA-Z_-]+)/) || [])[1] || "";
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function get(path) {
    return new Promise((res) => {
      try {
        GM_xmlhttpRequest({ method: "GET", url: HARNESS + path, headers: { "X-Hub": "1" }, timeout: 5000,
          onload: (r) => { try { res(JSON.parse(r.responseText)); } catch (e) { res(null); } },
          onerror: () => res(null), ontimeout: () => res(null) });
      } catch (e) { res(null); }
    });
  }

  function post(path, headers, data) {
    return new Promise((res) => {
      try {
        const hdr = Object.assign({ "X-Hub": "1" }, headers || {});
        GM_xmlhttpRequest({ method: "POST", url: HARNESS + path, timeout: 15000, headers: hdr, data: data || "",
          onload: (r) => { try { res(JSON.parse(r.responseText)); } catch (e) { res(null); } },
          onerror: () => res(null), ontimeout: () => res(null) });
      } catch (e) { res(null); }
    });
  }

  // ---------- 右下角小視窗 ----------
  // 膠囊：現在在幹嘛。點開：這個分頁的工具，照他每一句分組（他那句靠右、工具靠左，像 VS Code）。
  // 新對話：膠囊上面出開場按鈕（由後端 GET /topics 提供），按了自動 @ 連接器並填〔標籤〕，start 即可依標籤灌入對應專案上下文。
  // 資料：連接器 GET /live（分頁看得到時每 2 秒問一次）、GET /topics（開場按鈕）
  const TOOL_ZH = { start: "開場", read_file: "讀檔", grep: "搜尋", glob: "找檔", edit_file: "改檔", write_file: "寫檔",
    delete_path: "刪除", run_command: "指令", job_status: "看工作", job_kill: "關工作",
    schedule_wake: "排定喚醒", cancel_wake: "取消喚醒" };
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const secs = (n) => (n >= 60 ? `${Math.floor(n / 60)} 分 ${n % 60} 秒` : `${n} 秒`);
  const dur = (ms) => (ms >= 60000 ? `${Math.round(ms / 60000)} 分` : ms >= 1000 ? `${(ms / 1000).toFixed(1)} 秒` : `${ms} ms`);
  const DOT = (c) => `<span class="yp-dot" style="background:${c}"></span>`;
  const SPIN = '<span class="yp-spin"></span>';
  let box, pill, acBtn, body, strip, mcpBar, mcpMgr, liveData = null, liveOk = null, liveAt = 0, usagePct = null, usageAt = 0, topics = null, showOtherTabs = false;
  let wakesData = [], wakeAt = 0, wakeBusy = false, wakeNote = "";
  let mcpMgrOpen = false, mcpEditIdx = -1, mcpBusyName = "";
  const MCP_STORE_KEY = "harness-mcp-list-v1";
  const DEFAULT_MCP_NAME = "My Local Harness";
  const openRows = new Set(), openUsers = new Set(), moreTurns = new Set(), openInlineRows = new Set();
  const isOpen = () => localStorage.getItem("harness-panel-open") === "1";
  // Gemini 頁面強制 Trusted Types：innerHTML 直接塞字串會丟錯（1.3.0 踩到，整支計時器跟著停），要先過自己的 policy
  let TT = null;
  try { TT = window.trustedTypes && trustedTypes.createPolicy ? trustedTypes.createPolicy("harness-panel", { createHTML: (s) => s }) : null; } catch (e) {}
  const H = (s) => (TT ? TT.createHTML(s) : s);
  const CSS = `
#harness-panel{--yp-paper:#121019;--yp-panel:#1b1824;--yp-panel-2:#221e2e;--yp-chip:#272333;--yp-wash:#3c295d;
  --yp-rule:#2f2b3c;--yp-ink:#eceaf3;--yp-ink-2:#a39fb4;--yp-ink-3:#6f6a82;--yp-orbit:#9859ff;--yp-orbit-soft:#c9aeff;
  --yp-flare:#d1ff57;--yp-on-flare:#1a1726;--yp-cyan:#62d4f5;--yp-ok:#7ee29a;--yp-bad:#f46b6b;--yp-warn:#f5b942;
  position:fixed;right:18px;bottom:96px;z-index:2147483000;width:436px;max-width:calc(100vw - 36px);pointer-events:none;
  font:12.5px/1.45 'Microsoft JhengHei UI','PingFang TC',system-ui,sans-serif;color:var(--yp-ink);
  display:flex;flex-direction:column;align-items:flex-end;gap:8px;font-variant-numeric:tabular-nums}
#harness-panel>*{pointer-events:auto}
#harness-panel .yp-body{width:100%;box-sizing:border-box;background:var(--yp-panel);border:1px solid var(--yp-rule);
  border-top:2px solid var(--yp-orbit);border-radius:6px;padding:10px 12px 12px;max-height:62vh;overflow:auto;
  box-shadow:0 12px 32px rgba(0,0,0,.62);scrollbar-width:thin;scrollbar-color:#3b3550 transparent}
#harness-panel .yp-pill{display:flex;align-items:center;gap:8px;background:var(--yp-panel);border:1px solid var(--yp-rule);
  border-left:3px solid var(--yp-orbit);border-radius:6px;padding:6px 10px;
  box-shadow:0 6px 20px rgba(0,0,0,.5);cursor:pointer;max-width:100%;box-sizing:border-box;transition:background .15s,border-color .15s}
#harness-panel .yp-pill:hover{background:var(--yp-panel-2);border-color:var(--yp-orbit)}
#harness-panel .yp-now{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0;color:var(--yp-ink)}
#harness-panel .yp-pill-ctx{flex:none;font-size:11px;color:var(--yp-cyan);background:var(--yp-chip);border:1px solid var(--yp-rule);
  border-radius:5px;padding:1px 6px;letter-spacing:.02em}
#harness-panel .yp-dot{display:inline-block;width:7px;height:7px;border-radius:2px;flex:none}
#harness-panel .yp-spin{display:inline-block;width:7px;height:7px;border-radius:50%;border:2px solid var(--yp-cyan);border-right-color:transparent;
  flex:none;animation:yp-r .9s linear infinite}
@keyframes yp-r{to{transform:rotate(360deg)}}
#harness-panel .yp-top{display:flex;gap:8px;align-items:center;color:var(--yp-ink-2);font-size:11.5px;padding-bottom:7px;
  margin-bottom:8px;border-bottom:1px solid var(--yp-rule)}
#harness-panel .yp-top .yp-sp{flex:1}
#harness-panel .yp-slash{color:var(--yp-orbit);font-weight:700;margin-right:3px}
#harness-panel .yp-badge{background:var(--yp-chip);border:1px solid var(--yp-rule);border-radius:5px;padding:1px 6px;
  font-size:11px;color:var(--yp-ink-2)}
#harness-panel .yp-ctx{background:var(--yp-paper);border:1px solid var(--yp-rule);border-left:3px solid var(--yp-cyan);
  border-radius:6px;padding:8px 10px;margin-bottom:9px}
#harness-panel .yp-ctx-head{display:flex;align-items:baseline;justify-content:space-between;gap:8px;margin-bottom:5px}
#harness-panel .yp-ctx-lbl{font-size:11.5px;color:var(--yp-ink-2);font-weight:600}
#harness-panel .yp-ctx-val{font-size:12.5px;color:var(--yp-flare);font-weight:700}
#harness-panel .yp-ctx-val small{font-weight:400;color:var(--yp-ink-2);font-size:11px}
#harness-panel .yp-ctx-bar{display:flex;height:8px;border-radius:4px;overflow:hidden;background:#14111d;border:1px solid #3c3652;margin-bottom:6px;box-sizing:border-box}
#harness-panel .yp-ctx-seg-chat{background:var(--yp-cyan);height:100%;transition:width .25s}
#harness-panel .yp-ctx-seg-tool{background:linear-gradient(90deg,#62d4f5,#a9ff57);height:100%;box-shadow:0 0 8px rgba(98,212,245,.4);transition:width .25s}
#harness-panel .yp-ctx-seg-band{background:rgba(209,255,87,.42);border-right:1px solid rgba(209,255,87,.85);height:100%;box-sizing:border-box;transition:width .25s}
#harness-panel .yp-ctx-seg-warn{background:linear-gradient(90deg,#f5b942,#ffe066);height:100%;transition:width .25s}
#harness-panel .yp-ctx-seg-bad{background:linear-gradient(90deg,#f46b6b,#ff8585);height:100%;transition:width .25s}
#harness-panel .yp-ctx-sub{display:flex;flex-wrap:wrap;gap:6px;align-items:center;font-size:11px;color:var(--yp-ink-2)}
#harness-panel .yp-ctx-sub .yp-k-chat{color:var(--yp-cyan)}
#harness-panel .yp-ctx-sub .yp-k-tool{color:var(--yp-orbit-soft)}
#harness-panel .yp-ctx-sub .yp-k-note{margin-left:auto;color:var(--yp-ink-3);font-size:10.5px}
#harness-panel .yp-note{color:var(--yp-warn);background:rgba(245,185,66,.08);border:1px solid rgba(245,185,66,.28);
  border-radius:5px;padding:4px 8px;font-size:11.5px;margin:2px 0 8px}
#harness-panel .yp-turn{margin-top:10px}
#harness-panel .yp-turn:first-of-type{margin-top:2px}
#harness-panel .yp-user{margin-left:auto;max-width:86%;width:fit-content;background:var(--yp-panel-2);color:var(--yp-ink);
  border:1px solid var(--yp-rule);border-right:3px solid var(--yp-orbit);border-radius:6px;
  padding:5px 10px;cursor:pointer;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#harness-panel .yp-user:hover{border-color:var(--yp-orbit)}
#harness-panel .yp-user.full{white-space:pre-wrap;word-break:break-word}
#harness-panel .yp-user.none{background:transparent;border:0;color:var(--yp-ink-3);padding:0 2px;cursor:default;font-size:11.5px}
#harness-panel .yp-calls{margin-top:5px;display:flex;flex-direction:column;gap:2px}
#harness-panel .yp-row{display:flex;align-items:baseline;gap:8px;padding:4px 7px;border-radius:5px;cursor:pointer;
  border-left:3px solid var(--yp-rule);background:rgba(255,255,255,.015);transition:background .12s,border-color .12s}
#harness-panel .yp-row.st-ok{border-left-color:var(--yp-ok)}
#harness-panel .yp-row.st-run{border-left-color:var(--yp-cyan);background:rgba(98,212,245,.06)}
#harness-panel .yp-row.st-bad{border-left-color:var(--yp-bad);background:rgba(244,107,107,.07)}
#harness-panel .yp-row:hover{background:var(--yp-panel-2);border-left-color:var(--yp-orbit)}
#harness-panel .yp-row>.yp-spin{position:relative;top:-1px}
#harness-panel .yp-tool{color:var(--yp-orbit-soft);flex:none;font-size:11.5px;width:38px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#harness-panel .yp-desc{color:var(--yp-ink);flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#harness-panel .yp-mono{font:11.5px Consolas,monospace;color:var(--yp-cyan)}
#harness-panel .yp-t{color:var(--yp-ink-3);flex:none;font-size:11px;text-align:right;min-width:38px}
#harness-panel .yp-bad{color:var(--yp-bad);flex:none;font-size:11px;font-weight:600}
#harness-panel .yp-detail{margin:2px 0 6px 10px;padding-left:8px;border-left:1px solid var(--yp-rule)}
#harness-panel .yp-detail .yp-in{font:11.5px Consolas,monospace;color:var(--yp-cyan);word-break:break-all;margin-bottom:4px}
#harness-panel pre{margin:0;padding:6px 8px;background:var(--yp-paper);border:1px solid var(--yp-rule);border-radius:5px;
  color:var(--yp-ink-2);white-space:pre-wrap;word-break:break-all;max-height:180px;overflow:auto;font:11.5px Consolas,monospace}
#harness-panel .yp-more{color:var(--yp-cyan);font-size:11.5px;padding:3px 6px 0 12px;cursor:pointer}
#harness-panel .yp-more:hover{color:var(--yp-orbit-soft)}
#harness-panel .yp-kill{border:1px solid rgba(244,107,107,.4);background:rgba(244,107,107,.14);color:#ffb3b3;border-radius:5px;
  padding:1px 8px;font:inherit;font-size:11px;cursor:pointer;flex:none}
#harness-panel .yp-kill:hover{background:rgba(244,107,107,.28)}
#harness-panel .yp-sec{color:var(--yp-ink-2);font-size:11.5px;font-weight:600;margin:6px 0 4px}
#harness-panel .yp-strip{width:100%;box-sizing:border-box;background:var(--yp-panel);border:1px solid var(--yp-rule);
  border-top:2px solid var(--yp-orbit);border-radius:6px;padding:10px 12px;box-shadow:0 12px 32px rgba(0,0,0,.62)}
#harness-panel .yp-strip .yp-g{display:flex;gap:6px;align-items:baseline;margin-top:6px}
#harness-panel .yp-strip .yp-gn{color:var(--yp-ink-3);font-size:11px;flex:none;width:58px;text-align:right}
#harness-panel .yp-strip .yp-gc{display:flex;flex-wrap:wrap;gap:5px}
#harness-panel .yp-chip{border:1px solid var(--yp-rule);border-radius:6px;background:var(--yp-chip);color:var(--yp-ink);
  padding:2px 9px;font:inherit;font-size:12px;cursor:pointer;transition:background .12s,border-color .12s}
#harness-panel .yp-chip:hover{background:var(--yp-panel-2);border-color:var(--yp-orbit)}
#harness-panel .yp-chip.sel{background:var(--yp-wash);border-color:var(--yp-orbit);color:var(--yp-ink)}
#harness-panel .yp-chip.main{background:var(--yp-flare);border-color:var(--yp-flare);color:var(--yp-on-flare);font-weight:600}
#harness-panel .yp-dim{color:var(--yp-ink-3)}
#harness-panel .yp-other-btn{border:1px solid var(--yp-rule);background:var(--yp-chip);color:var(--yp-ink-2);border-radius:5px;
  padding:2px 8px;font:inherit;font-size:11.5px;cursor:pointer;margin-top:6px;transition:border-color .12s,color .12s}
#harness-panel .yp-other-btn:hover{border-color:var(--yp-orbit);color:var(--yp-ink)}
#harness-panel .yp-mcp-bar{display:flex;flex-wrap:wrap;justify-content:flex-end;align-items:center;gap:5px;max-width:100%}
#harness-panel .yp-mcp-btn{display:inline-flex;align-items:center;gap:4px;border:1px solid var(--yp-rule);border-radius:6px;
  background:var(--yp-panel);color:var(--yp-ink);padding:4px 9px;font:inherit;font-size:12px;cursor:pointer;
  box-shadow:0 4px 14px rgba(0,0,0,.45);transition:background .12s,border-color .12s,color .12s}
#harness-panel .yp-mcp-btn:hover{background:var(--yp-panel-2);border-color:var(--yp-orbit)}
#harness-panel .yp-mcp-btn.on{background:var(--yp-wash);border-color:var(--yp-orbit);color:var(--yp-ink)}
#harness-panel .yp-mcp-btn.busy{border-color:var(--yp-cyan);color:var(--yp-cyan)}
#harness-panel .yp-mcp-at{color:var(--yp-orbit-soft);font-weight:700}
#harness-panel .yp-mcp-btn.on .yp-mcp-at{color:var(--yp-flare)}
#harness-panel .yp-mcp-gear{border:1px solid var(--yp-rule);border-radius:6px;background:var(--yp-paper);color:var(--yp-ink-2);
  padding:4px 8px;font:inherit;font-size:11.5px;cursor:pointer;box-shadow:0 4px 14px rgba(0,0,0,.42);transition:border-color .12s,color .12s}
#harness-panel .yp-mcp-gear:hover,#harness-panel .yp-mcp-gear.open{border-color:var(--yp-orbit);color:var(--yp-ink)}
#harness-panel .yp-mcp-mgr{width:100%;box-sizing:border-box;background:var(--yp-panel);border-top:2px solid var(--yp-orbit);
  border-radius:6px;padding:10px 12px;box-shadow:0 12px 32px rgba(0,0,0,.62)}
#harness-panel .yp-mcp-tbl{width:100%;border-collapse:collapse;table-layout:fixed}
#harness-panel .yp-mcp-tbl td{padding:5px 4px;border-bottom:1px solid var(--yp-rule);vertical-align:middle}
#harness-panel .yp-mcp-tbl tr:last-child td{border-bottom:0}
#harness-panel .yp-mcp-tbl .c-def{width:58px;text-align:center;white-space:nowrap}
#harness-panel .yp-mcp-tbl .c-act{width:108px;text-align:right;white-space:nowrap}
#harness-panel .yp-mcp-name{display:block;width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;cursor:pointer;color:var(--yp-ink)}
#harness-panel .yp-mcp-name:hover{color:var(--yp-cyan)}
#harness-panel .yp-mcp-inp{width:100%;box-sizing:border-box;background:var(--yp-paper);color:var(--yp-ink);border:1px solid var(--yp-orbit);
  border-radius:4px;padding:3px 7px;font:inherit;font-size:12px;outline:none}
#harness-panel .yp-mcp-add{display:flex;gap:6px;margin-top:8px;padding-top:8px;border-top:1px solid var(--yp-rule)}
#harness-panel .yp-mcp-add .yp-mcp-inp{flex:1;border-color:var(--yp-rule)}
#harness-panel .yp-mcp-add .yp-mcp-inp:focus{border-color:var(--yp-orbit)}
#harness-panel .yp-mini{border:0;border-radius:4px;background:var(--yp-chip);color:var(--yp-ink-2);padding:2px 7px;
  font:inherit;font-size:11px;cursor:pointer;margin-left:3px;transition:background .12s,color .12s}
#harness-panel .yp-mini:hover{background:var(--yp-wash);color:var(--yp-ink)}
#harness-panel .yp-mini.def{background:var(--yp-flare);color:var(--yp-on-flare);font-weight:700}
#harness-panel .yp-mini.del:hover{background:rgba(244,107,107,.24);color:#ffb3b3}
#harness-panel .yp-mini.save{background:var(--yp-orbit);color:#fff}
.step-row.harness-step-enhanced>.step-text{display:none!important}
.step-row.harness-step-enhanced{align-items:flex-start!important}
.harness-step-body{flex:1;min-width:0;display:flex;flex-direction:column;gap:3px;font-variant-numeric:tabular-nums;
  font-family:'Microsoft JhengHei UI','PingFang TC',system-ui,sans-serif}
.harness-step-item{display:flex;align-items:baseline;gap:8px;padding:2px 6px;margin-left:-6px;border-radius:5px;cursor:pointer;
  transition:background .12s;line-height:1.45}
.harness-step-item:hover{background:rgba(152,89,255,.12)}
.harness-step-tag{flex:none;font-size:11.5px;font-weight:600;color:#c9aeff;background:rgba(152,89,255,.16);
  border:1px solid rgba(152,89,255,.32);border-radius:4px;padding:0 5px;line-height:1.4}
.harness-step-item.st-run .harness-step-tag{color:#62d4f5;background:rgba(98,212,245,.14);border-color:rgba(98,212,245,.38)}
.harness-step-item.st-bad .harness-step-tag{color:#f46b6b;background:rgba(244,107,107,.14);border-color:rgba(244,107,107,.38)}
.harness-step-desc{flex:1;min-width:0;color:inherit;word-break:break-word}
.harness-step-desc.harness-mono{font:12px/1.45 Consolas,monospace;color:#62d4f5}
.harness-step-bad{flex:none;font-size:11px;font-weight:600;color:#f46b6b}
.harness-step-t{flex:none;font-size:11.5px;color:#8e8a9e;margin-left:auto;white-space:nowrap}
.harness-step-detail{margin:2px 0 4px 4px;padding:5px 8px;border-left:2px solid #9859ff;background:rgba(18,16,25,.85);
  border-radius:0 5px 5px 0;font:11.5px/1.45 Consolas,monospace;color:#a39fb4}
.harness-step-detail .harness-in{color:#62d4f5;word-break:break-all;margin-bottom:4px}
.harness-step-detail pre{margin:0;white-space:pre-wrap;word-break:break-all;max-height:180px;overflow:auto;color:#c7c3d6;font:inherit}`;

  function ensureButton() {
    if (!document.body || (box && document.body.contains(box))) return;
    if (!document.getElementById("harness-panel-css")) {
      const css = document.createElement("style");
      css.id = "harness-panel-css";
      css.textContent = CSS;
      document.head.appendChild(css);
    }
    box = document.createElement("div");
    box.id = "harness-panel";
    body = document.createElement("div");
    body.className = "yp-body";
    strip = document.createElement("div");
    strip.className = "yp-strip";
    strip.style.display = "none";
    mcpMgr = document.createElement("div");
    mcpMgr.className = "yp-mcp-mgr";
    mcpMgr.style.display = "none";
    mcpBar = document.createElement("div");
    mcpBar.className = "yp-mcp-bar";
    mcpBar.style.display = "none";
    pill = document.createElement("div");
    pill.className = "yp-pill";
    pill.title = "點一下展開／收起";
    pill.innerHTML = H('<span class="yp-ico"></span><span class="yp-now"></span><span class="yp-pill-ctx" style="display:none"></span>');
    pill.addEventListener("click", () => {
      if (isNewChat()) { stripClosed = !stripClosed; return drawStrip(); }   // 新對話沒有工具可看：膠囊改成叫出／收起開場按鈕
      localStorage.setItem("harness-panel-open", isOpen() ? "0" : "1"); drawBody();
    });
    body.addEventListener("click", async (e) => {
      const k = e.target.closest("[data-kill]");
      if (k) {
        const jid = k.getAttribute("data-kill");
        if (!confirm(`停掉背景工作 ${jid}？（整箱關掉，跑到一半的結果會沒有）`)) return;
        k.textContent = "關閉中…";
        const r = await post("/jobs/kill?id=" + encodeURIComponent(jid), { "X-Hub": "1" });
        k.textContent = (r && r.msg) || "沒回應";
        return poll(true);
      }
      const wc = e.target.closest("[data-wake-cancel]");
      if (wc) {
        const wid = wc.getAttribute("data-wake-cancel");
        wc.textContent = "取消中…";
        await post("/wake/cancel", { "Content-Type": "application/json", "X-Hub": "1" }, JSON.stringify({ id: wid, conv: convId() }));
        wakeNote = "";
        return checkWake(true);
      }
      const wn = e.target.closest("[data-wake-now]");
      if (wn) {
        const wid = wn.getAttribute("data-wake-now");
        wn.textContent = "喚醒中…";
        await post("/wake/run_now", { "Content-Type": "application/json", "X-Hub": "1" }, JSON.stringify({ id: wid }));
        wakeNote = "";
        return checkWake(true);
      }
      if (e.target.closest("[data-other]")) { showOtherTabs = !showOtherTabs; return drawBody(); }
      for (const [attr, set] of [["data-row", openRows], ["data-user", openUsers], ["data-more", moreTurns]]) {
        const el = e.target.closest(`[${attr}]`);
        if (el) {
          const v = el.getAttribute(attr);
          set.has(v) ? set.delete(v) : set.add(v);
          return drawBody();
        }
      }
    });
    strip.addEventListener("click", (e) => {
      if (e.target.closest("[data-close]")) { stripClosed = true; return drawStrip(); }
      const c = e.target.closest("[data-tag]");
      if (c) pickTopic(c.getAttribute("data-tag"));
    });
    mcpBar.addEventListener("mousedown", (e) => {
      if (e.target.closest("[data-mcp-insert]")) e.preventDefault();   // 避免點快捷鈕先搶走輸入框狀態
    });
    mcpBar.addEventListener("click", (e) => {
      const ins = e.target.closest("[data-mcp-insert]");
      if (ins) return triggerMcpInsert(ins.getAttribute("data-mcp-insert"));
      if (e.target.closest("[data-mcp-mgr]")) {
        mcpMgrOpen = !mcpMgrOpen;
        mcpEditIdx = -1;
        drawMcpMgr();
        drawMcpBar();
      }
    });
    mcpMgr.addEventListener("click", (e) => {
      if (e.target.closest("[data-mcp-close]")) { mcpMgrOpen = false; mcpEditIdx = -1; drawMcpMgr(); return drawMcpBar(); }
      const ins = e.target.closest("[data-mcp-use]");
      if (ins) { mcpMgrOpen = false; mcpEditIdx = -1; drawMcpMgr(); drawMcpBar(); return triggerMcpInsert(ins.getAttribute("data-mcp-use")); }
      const defBtn = e.target.closest("[data-mcp-def]");
      if (defBtn) { setDefaultMcp(Number(defBtn.getAttribute("data-mcp-def"))); return; }
      const editBtn = e.target.closest("[data-mcp-edit]");
      if (editBtn) {
        mcpEditIdx = Number(editBtn.getAttribute("data-mcp-edit"));
        drawMcpMgr();
        const inp = mcpMgr.querySelector("[data-mcp-edit-inp]");
        if (inp) { inp.focus(); inp.select(); }
        return;
      }
      if (e.target.closest("[data-mcp-cancel]")) { mcpEditIdx = -1; return drawMcpMgr(); }
      const saveBtn = e.target.closest("[data-mcp-save]");
      if (saveBtn) {
        const inp = mcpMgr.querySelector("[data-mcp-edit-inp]");
        if (inp) renameMcp(Number(saveBtn.getAttribute("data-mcp-save")), inp.value);
        return;
      }
      const delBtn = e.target.closest("[data-mcp-del]");
      if (delBtn) { removeMcp(Number(delBtn.getAttribute("data-mcp-del"))); return; }
      if (e.target.closest("[data-mcp-add]")) {
        const inp = mcpMgr.querySelector("[data-mcp-add-inp]");
        if (inp) addMcp(inp.value);
      }
    });
    mcpMgr.addEventListener("keydown", (e) => {
      if (e.target.matches("[data-mcp-edit-inp]")) {
        if (e.key === "Enter") { e.preventDefault(); renameMcp(mcpEditIdx, e.target.value); }
        else if (e.key === "Escape") { e.preventDefault(); mcpEditIdx = -1; drawMcpMgr(); }
      } else if (e.target.matches("[data-mcp-add-inp]")) {
        if (e.key === "Enter") { e.preventDefault(); addMcp(e.target.value); }
      }
    });
    box.appendChild(body);
    box.appendChild(strip);
    box.appendChild(mcpMgr);
    box.appendChild(mcpBar);
    box.appendChild(pill);
    document.body.appendChild(box);
    drawBody();
    drawMcpBar();
  }
  // 點小視窗以外的地方就收起（capture 階段聽，Gemini 自己攔掉事件也收得到；自動按權限視窗用 .click()，不會觸發）
  // 開場按鈕也一樣：點外面就收起，點膠囊再叫出來；換到另一個新對話才自己再出現
  let stripClosed = false, stripPath = "";
  document.addEventListener("pointerdown", (e) => {
    if (!box || box.contains(e.target)) return;
    if (strip && strip.style.display !== "none") { stripClosed = true; drawStrip(); }
    if (mcpMgrOpen) { mcpMgrOpen = false; mcpEditIdx = -1; drawMcpMgr(); drawMcpBar(); }
    if (!isOpen()) return;
    localStorage.setItem("harness-panel-open", "0");
    drawBody();
  }, true);

  const editor = () => document.querySelector(SEL.editor);
  const LEAD_RE = /^(?:\s*(?:你說了|You said)[:：\s]*)+/i;
  const queryText = (el) => {
    if (!el) return "";
    const lines = el.querySelectorAll(".query-text-line");
    const raw = lines.length
      ? [...lines].map((n) => (n.innerText || n.textContent || "").trim()).filter(Boolean).join("\n")
      : ((el.querySelector(".query-text") || el).innerText || (el.querySelector(".query-text") || el).textContent || "");
    return raw.replace(LEAD_RE, "").trim().slice(0, 300);
  };
  const firstMsg = () => {
    for (const q of document.querySelectorAll(SEL.query)) { const t = queryText(q); if (t) return t; }
    return "";
  };
  const lastMsg = () => { const q = document.querySelectorAll(SEL.query); return q.length ? queryText(q[q.length - 1]) : ""; };
  // o200k 粗估（跟包殼 est_tokens 同公式）：中日韓字 0.9、其他 3.6 字一個 token
  const CJK_RE = /[\u3000-\u9fff\uac00-\ud7af\uff00-\uffef]/g;
  const estTokens = (s) => {
    if (!s) return 0;
    const m = s.match(CJK_RE);
    const cjk = m ? m.length : 0;
    return cjk * 0.9 + (s.length - cjk) / 3.6;
  };
  function domChatTokens() {
    let tot = 0;
    for (const q of document.querySelectorAll("user-query")) {
      const lines = q.querySelectorAll(".query-text-line");
      const t = lines.length ? [...lines].map((n) => n.innerText || "").join("\n") : ((q.querySelector(".query-text") || q).innerText || "");
      tot += estTokens(t.replace(LEAD_RE, ""));
    }
    for (const m of document.querySelectorAll("model-response")) {
      const t = (m.querySelector(".markdown") || m).innerText || "";
      tot += estTokens(t);
    }
    return Math.round(tot);
  }
  const fmtTok = (n) => (n >= 10000 ? `${Math.round(n / 1000)}K` : n >= 1000 ? `${(n / 1000).toFixed(1)}K` : String(n));
  // 粗估上下文用量公式（僅供趨勢參考，非官方精確值）：16.8K + 2.3K*輪數 + 130*呼叫數 + 1.48*可見字數，區間 0.83x–1.10x
  function computeCtx(d) {
    const c = (d && d.ctx) || {};
    const domTok = domChatTokens();
    const turnsTok = typeof c.turns_tokens === "number" ? c.turns_tokens : 0;
    const chatTok = Math.max(domTok, turnsTok);
    const toolTok = typeof c.tool_tokens === "number" ? c.tool_tokens : 0;
    const startTok = typeof c.start_tokens === "number" ? c.start_tokens : 0;
    const toolCalls = typeof c.tool_calls === "number" ? c.tool_calls : 0;
    const backendTurns = typeof c.turns_count === "number" ? c.turns_count : 0;
    const turnsCount = Math.max(document.querySelectorAll("user-query").length, backendTurns, Array.isArray(d && d.turns) ? d.turns.length : 0, 1);
    const limit = 512000;
    const vis = chatTok + toolTok;
    const pred = 16800 + 2300 * turnsCount + 130 * toolCalls + 1.48 * vis;
    const lo = Math.round(pred * 0.83);
    const hi = Math.round(pred * 1.10);
    const mid = Math.round(pred * 0.96);
    const pctLo = Math.min(100, (lo / limit) * 100);
    const pctHi = Math.min(100, (hi / limit) * 100);
    const pct = Math.min(100, (mid / limit) * 100);
    return { chatTok, toolTok, startTok, toolCalls, turnsCount, vis, lo, hi, mid, limit, pctLo, pctHi, pct };
  }
  // 只有新對話空白頁（/app、/u/1/app、Gem 的新對話）才算；設定頁、連接器頁不算（1.6.1 在連接器頁也冒出來）
  const isNewChat = () => /^\/(u\/\d+\/)?(app|gem\/[^/]+)\/?$/.test(location.pathname) && !document.querySelector(SEL.query) && !!editor();

  // ---------- MCP 快捷清單管理與快速插入（1.14.0）----------
  const cleanMcpName = (s) => String(s || "").trim().replace(/^@+/, "").replace(/\s+/g, " ").trim();
  function loadMcpState() {
    try {
      const raw = localStorage.getItem(MCP_STORE_KEY);
      if (raw) {
        const d = JSON.parse(raw);
        if (d && Array.isArray(d.items)) {
          const items = [...new Set(d.items.map(cleanMcpName).filter(Boolean))];
          const def = items.includes(d.def) ? d.def : (items[0] || DEFAULT_MCP_NAME);
          return { items, def };
        }
      }
    } catch (e) {}
    return { items: [DEFAULT_MCP_NAME], def: DEFAULT_MCP_NAME };
  }
  let mcpState = loadMcpState();
  function saveMcpState() {
    if (mcpState.items.length && !mcpState.items.includes(mcpState.def)) mcpState.def = mcpState.items[0];
    try { localStorage.setItem(MCP_STORE_KEY, JSON.stringify(mcpState)); } catch (e) {}
    drawMcpMgr();
    drawMcpBar();
    drawStrip();
  }
  const getDefaultMcp = () => mcpState.def || mcpState.items[0] || DEFAULT_MCP_NAME;
  function addMcp(rawName) {
    const name = cleanMcpName(rawName);
    if (!name) return;
    if (!mcpState.items.includes(name)) mcpState.items.push(name);
    if (!mcpState.def) mcpState.def = name;
    saveMcpState();
    const inp = mcpMgr && mcpMgr.querySelector("[data-mcp-add-inp]");
    if (inp) { inp.value = ""; inp.focus(); }
  }
  function renameMcp(idx, rawName) {
    const name = cleanMcpName(rawName);
    if (!name || idx < 0 || idx >= mcpState.items.length) { mcpEditIdx = -1; return drawMcpMgr(); }
    const old = mcpState.items[idx];
    if (name !== old && mcpState.items.includes(name)) { mcpEditIdx = -1; return drawMcpMgr(); }
    mcpState.items[idx] = name;
    if (mcpState.def === old) mcpState.def = name;
    mcpEditIdx = -1;
    saveMcpState();
  }
  function removeMcp(idx) {
    if (idx < 0 || idx >= mcpState.items.length) return;
    const old = mcpState.items[idx];
    mcpState.items.splice(idx, 1);
    if (mcpState.def === old) mcpState.def = mcpState.items[0] || "";
    mcpEditIdx = -1;
    saveMcpState();
  }
  function setDefaultMcp(idx) {
    if (idx < 0 || idx >= mcpState.items.length) return;
    mcpState.def = mcpState.items[idx];
    saveMcpState();
  }
  window.addEventListener("storage", (e) => {
    if (e.key !== MCP_STORE_KEY) return;
    mcpState = loadMcpState();
    mcpEditIdx = -1;
    drawMcpMgr();
    drawMcpBar();
    drawStrip();
  });

  function hasMcpChip(ed, name) {
    if (!ed) return false;
    const chips = [...ed.querySelectorAll("[data-at-mention-chip]")];
    if (!chips.length) return false;
    if (!name) return true;
    const target = cleanMcpName(name).toLowerCase();
    return chips.some((c) => (c.innerText || c.textContent || "").replace(/[\u200b\ufeff\u00a0]/g, " ").trim().replace(/^@+/, "").toLowerCase() === target);
  }
  function caretToStart(ed) {
    const r = document.createRange();
    r.setStart(ed.firstChild || ed, 0);
    r.collapse(true);
    const s = getSelection();
    s.removeAllRanges();
    s.addRange(r);
  }
  function caretToEnd(ed) {
    const r = document.createRange();
    r.selectNodeContents(ed);
    r.collapse(false);
    const s = getSelection();
    s.removeAllRanges();
    s.addRange(r);
  }
  function caretForMention(ed) {
    const chips = ed.querySelectorAll("[data-at-mention-chip]");
    if (!chips.length) return caretToStart(ed);
    const last = chips[chips.length - 1];
    const r = document.createRange();
    if (last.nextSibling && last.nextSibling.nodeType === 3) {
      r.setStart(last.nextSibling, Math.min(1, last.nextSibling.nodeValue.length));
    } else {
      const tn = document.createTextNode(" ");
      last.parentNode.insertBefore(tn, last.nextSibling);
      r.setStart(tn, 1);
    }
    r.collapse(true);
    const s = getSelection();
    s.removeAllRanges();
    s.addRange(r);
  }
  function typeSpaceKey(ed) {
    const opts = { key: " ", code: "Space", keyCode: 32, which: 32, bubbles: true, cancelable: true };
    ed.dispatchEvent(new KeyboardEvent("keydown", opts));
    ed.dispatchEvent(new KeyboardEvent("keypress", opts));
    document.execCommand("insertText", false, " ");
    ed.dispatchEvent(new KeyboardEvent("keyup", opts));
  }
  function findMentionMenuItem(name) {
    const target = cleanMcpName(name).toLowerCase();
    const items = [...document.querySelectorAll("button.at-mentions-v2-item")];
    if (!items.length) return null;
    const norm = (el) => (el.textContent || "").replace(/\s+/g, " ").trim().toLowerCase();
    const isConn = (el) => /連接器|连接器|Connector/i.test((el.closest(".at-mentions-v2-group") || {}).textContent || "");
    return items.find((x) => norm(x).includes(target) && isConn(x)) || items.find((x) => norm(x).includes(target)) || null;
  }
  // 12-09 快速插入：一次整串貼入 @<完整名稱>（不逐字敲、不覆蓋剪貼簿），再模擬鍵盤輸入空格觸發轉成粗體標籤；若跳出選單則自動補點
  async function ensureMention(ed, mcpName) {
    const name = cleanMcpName(mcpName || getDefaultMcp());
    if (!name) return false;
    if (hasMcpChip(ed, name)) return true;
    ed.focus();
    caretForMention(ed);
    // 一次整串插入 @<名稱>（單次原子操作，不會重複貼入也不動系統剪貼簿）
    const full = "@" + name;
    document.execCommand("insertText", false, full);
    await sleep(60);
    // 模擬鍵盤在後方輸入空格觸發前面那串轉成粗體連接器標籤
    typeSpaceKey(ed);
    await sleep(160);
    if (hasMcpChip(ed, name)) { caretToEnd(ed); return true; }
    // 兜底：若頁面跳出 @ 選單但還沒自動轉標籤，自動點擊對應項目
    let item = findMentionMenuItem(name);
    for (let i = 0; i < 10 && !item && !hasMcpChip(ed, name); i++) {
      await sleep(100);
      item = findMentionMenuItem(name);
    }
    if (hasMcpChip(ed, name)) { caretToEnd(ed); return true; }
    if (item) {
      item.click();
      await sleep(220);
      caretToEnd(ed);
      return hasMcpChip(ed, name);
    }
    caretToEnd(ed);
    return false;
  }
  let picking = false;
  async function triggerMcpInsert(name) {
    const ed = editor();
    if (!ed || picking) return;
    picking = true;
    mcpBusyName = name;
    drawMcpBar();
    try {
      await ensureMention(ed, name);
      ed.focus();
    } finally {
      picking = false;
      mcpBusyName = "";
      drawMcpBar();
      drawStrip();
    }
  }
  function drawMcpBar() {
    if (!mcpBar) return;
    const ed = editor();
    if (!ed) { mcpBar.style.display = "none"; return; }
    mcpBar.style.display = "";
    const activeFlags = mcpState.items.map((n) => hasMcpChip(ed, n));
    const k = JSON.stringify([mcpState.items, mcpState.def, activeFlags, mcpMgrOpen, mcpBusyName]);
    if (mcpBar.dataset.k === k) return;
    mcpBar.dataset.k = k;
    let h = mcpState.items.map((n, i) => {
      const on = activeFlags[i];
      const busy = mcpBusyName === n;
      const cls = `yp-mcp-btn${on ? " on" : ""}${busy ? " busy" : ""}`;
      return `<button class="${cls}" data-mcp-insert="${esc(n)}" title="點一下快速插入 @${esc(n)}${on ? "（已在輸入框）" : ""}">` +
        `<span class="yp-mcp-at">@</span><span>${esc(n)}</span></button>`;
    }).join("");
    h += `<button class="yp-mcp-gear${mcpMgrOpen ? " open" : ""}" data-mcp-mgr="1" title="新增、改名或刪除 MCP 快捷按鈕">管理</button>`;
    mcpBar.innerHTML = H(h);
  }
  function drawMcpMgr() {
    if (!mcpMgr) return;
    if (!mcpMgrOpen) { mcpMgr.style.display = "none"; return; }
    mcpMgr.style.display = "";
    let rows = "";
    if (!mcpState.items.length) {
      rows = '<tr><td colspan="3" class="yp-dim" style="padding:8px 4px">目前還沒有存任何 MCP，從下方新增一筆即可</td></tr>';
    } else {
      rows = mcpState.items.map((n, i) => {
        const isDef = n === mcpState.def;
        const defCell = `<td class="c-def"><button class="yp-mini${isDef ? " def" : ""}" data-mcp-def="${i}" title="${isDef ? "目前預設（開場專案按鈕使用）" : "設為預設 MCP"}">${isDef ? "預設" : "設預設"}</button></td>`;
        if (mcpEditIdx === i) {
          return `<tr>${defCell}` +
            `<td><input class="yp-mcp-inp" data-mcp-edit-inp="1" value="${esc(n)}" placeholder="輸入 MCP 名稱"></td>` +
            `<td class="c-act"><button class="yp-mini save" data-mcp-save="${i}">儲存</button><button class="yp-mini" data-mcp-cancel="1">取消</button></td></tr>`;
        }
        return `<tr>${defCell}` +
          `<td><span class="yp-mcp-name" data-mcp-use="${esc(n)}" title="點一下直接插入 @${esc(n)}">${esc(n)}</span></td>` +
          `<td class="c-act"><button class="yp-mini" data-mcp-edit="${i}">改名</button><button class="yp-mini del" data-mcp-del="${i}">刪除</button></td></tr>`;
      }).join("");
    }
    const h = `<div class="yp-top"><span><span class="yp-slash">//</span>MCP 名稱清單</span><span class="yp-sp"></span>` +
      '<button class="yp-mini" data-mcp-close="1">收起</button></div>' +
      `<table class="yp-mcp-tbl"><tbody>${rows}</tbody></table>` +
      '<div class="yp-mcp-add"><input class="yp-mcp-inp" data-mcp-add-inp="1" placeholder="輸入完整 MCP 連接器名稱（按 Enter 新增）">' +
      '<button class="yp-mini save" data-mcp-add="1">＋ 新增</button></div>';
    mcpMgr.innerHTML = H(h);
  }
  async function pickTopic(tag) {
    const ed = editor();
    if (!ed || picking) return;
    picking = true;
    try {
      const ok = await ensureMention(ed, getDefaultMcp());
      if (tag && !ed.innerText.includes(`〔${tag}〕`)) {
        ed.focus();
        if (!ok) caretToStart(ed);
        document.execCommand("insertText", false, `〔${tag}〕 `);
      }
      const tags = [...ed.innerText.matchAll(/〔([^〕]{1,24})〕/g)].map((m) => m[1]);
      await post("/opening", { "Content-Type": "application/json" }, JSON.stringify({ tags }));   // Gemini 沒照抄標籤時 start 照樣領得到
      ed.focus();
    } finally { picking = false; drawMcpBar(); drawStrip(); }
  }
  async function loadTopics() {
    if (topics) return;
    const r = await get("/topics");
    if (r && Array.isArray(r.groups)) topics = r.groups;
  }
  function drawStrip() {
    if (!strip) return;
    const ed = editor();
    const nc = isNewChat();
    if (nc && location.pathname !== stripPath) { stripPath = location.pathname; stripClosed = false; }
    if (!nc) stripPath = "";
    const show = nc && !stripClosed && liveOk === true && topics;
    strip.style.display = show ? "" : "none";
    if (!show) return;
    const text = ed ? ed.innerText : "";
    const defMcp = getDefaultMcp();
    const hasMention = hasMcpChip(ed, defMcp);
    const k = JSON.stringify([text, hasMention, defMcp]);
    if (strip.dataset.k === k) return;
    strip.dataset.k = k;
    let h = `<div class="yp-top"><span>開場：選專案，記憶直接灌給它</span><span class="yp-sp"></span>` +
      `<button class="yp-chip ${hasMention ? "sel" : "main"}" data-tag="">${hasMention ? "已接連接器" : "只接連接器"}</button>` +
      '<button class="yp-chip" data-close="1" title="點外面也會收起；點右下角膠囊再叫出來">收起</button></div>';
    for (const g of topics) {
      h += `<div class="yp-g"><span class="yp-gn">${esc(g.name)}</span><span class="yp-gc">` +
        g.items.map((i) => `<button class="yp-chip${text.includes(`〔${i.tag}〕`) ? " sel" : ""}" data-tag="${esc(i.tag)}" ` +
          `title="${esc(i.project + (i.aliases.length ? "｜也叫：" + i.aliases.join("、") : ""))}">${esc(i.label)}</button>`).join("") +
        "</span></div>";
    }
    strip.innerHTML = H(h);
  }

  // ---------- 膠囊那一行 ----------
  const label = (r) => r.desc || `${TOOL_ZH[r.tool] || r.tool} ${r.brief}`;
  function nowLine() {
    if (liveOk === false) return [DOT("#f14c4c"), "連接器沒回應"];
    if (liveOk === "old") return [DOT("#cca700"), "連接器是舊版，要重開"];
    const d = liveData;
    if (!d) return [DOT("#6e6e6e"), "連線中…"];
    const tail = (d.jobs.length ? ` · 背景 ${d.jobs.length}` : "");
    if (d.live.length) {
      const r = d.live[0];
      return [SPIN, `${label(r)} · ${secs(r.sec)}` + (d.live.length > 1 ? ` ＋${d.live.length - 1}` : "") + tail];
    }
    if (document.querySelector(SEL.stop)) {
      const quiet = d.req_age != null && d.req_age > 60 ? ` · ${secs(d.req_age)}沒動靜` : "";
      return [DOT("#cca700"), "Gemini 在想" + quiet + tail];
    }
    if (wakesData.length) {
      const w0 = wakesData[0];
      const wt = w0.job_id ? `等 ${w0.job_id}` : (w0.rem_sec != null ? secs(w0.rem_sec) : "即將喚醒");
      return [DOT("#62d4f5"), `排程喚醒 · ${wt}` + (wakesData.length > 1 ? ` ＋${wakesData.length - 1}` : "") + tail];
    }
    return [DOT("#6e6e6e"), (isNewChat() ? (stripClosed ? "新對話 · 點這裡選專案" : "新對話") : "閒著") + tail];
  }

  // ---------- 展開的清單 ----------
  function callRow(r) {
    const k = `${r.at}|${r.tool}|${r.brief}`;
    const stCls = r.running ? "st-run" : (r.state === "denied" || r.state === "error" ? "st-bad" : "st-ok");
    const main = r.desc ? `<span class="yp-desc" title="${esc(r.brief)}">${esc(r.desc)}</span>`
      : `<span class="yp-desc yp-mono" title="${esc(r.brief)}">${esc(r.brief)}</span>`;
    const bad = r.state === "denied" ? '<span class="yp-bad">被擋</span>' : r.state === "error" ? '<span class="yp-bad">出錯</span>' : "";
    let h = `<div class="yp-row ${stCls}" data-row="${esc(k)}">${r.running ? SPIN : ""}` +
      `<span class="yp-tool">${esc(TOOL_ZH[r.tool] || r.tool)}</span>${main}${bad}` +
      `<span class="yp-t" title="${esc(r.ts || "")}">${r.running ? secs(r.sec) : dur(r.ms || 0)}</span></div>`;
    if (openRows.has(k))
      h += `<div class="yp-detail">${r.desc ? `<div class="yp-in">${esc(r.brief)}</div>` : ""}` +
        (r.running ? "" : `<pre>${esc(r.out || "（沒有回傳）")}${r.out_len > 800 ? `\n…（共 ${r.out_len} 字，只顯示前 800）` : ""}</pre>`) + "</div>";
    return h;
  }
  const SHOW_CALLS = 8;
  function drawBody() {
    if (!body) return;
    drawStrip();
    body.style.display = isOpen() ? "" : "none";
    if (!isOpen()) return;
    const d = liveData;
    if (!d) {
      body.innerHTML = H(`<div class="yp-dim">${liveOk === false ? "連接器沒回應（請確認本機 launcher.py 是否已啟動）" : liveOk === "old" ? "連接器是舊版，重開後才有清單" : "讀取中…"}</div>`);
      return;
    }
    const ctx = computeCtx(d);
    let h = `<div class="yp-top">${DOT("#7ee29a")}<span><span class="yp-slash">//</span>連接器</span>` +
      (usagePct != null ? `<span class="yp-badge">5h ${usagePct}%</span>` : "") +
      (d.other_live ? `<span class="yp-badge">他頁 ${d.other_live} 支</span>` : "") +
      `<span class="yp-sp"></span><span class="yp-dim">${d.scope === "conv" ? "本分頁" : d.scope === "new" ? "新對話" : (showOtherTabs ? "全部" : "未對到")}</span></div>`;
    if (d.scope !== "new") {
      const barCls = ctx.pctHi >= 85 ? "yp-ctx-seg-bad" : ctx.pctHi >= 65 ? "yp-ctx-seg-warn" : "yp-ctx-seg-tool";
      const bandW = Math.max(0, ctx.pctHi - ctx.pctLo);
      const pctStr = `${Math.round(ctx.pctLo)}–${Math.round(ctx.pctHi)}%`;
      const toolDetail = ctx.toolCalls ? `（${ctx.toolCalls} 次 · ${ctx.turnsCount} 輪）` : `（${ctx.turnsCount} 輪）`;
      h += `<div class="yp-ctx" title="粗估公式：16.8K 基底＋2.3K×輪數＋130×呼叫數＋1.48×可見字數（對話 ${fmtTok(ctx.chatTok)}＋工具 ${fmtTok(ctx.toolTok)}），顯示 P15–P85 範圍">` +
        `<div class="yp-ctx-head"><span class="yp-ctx-lbl"><span class="yp-slash">//</span>上下文預估</span>` +
        `<span class="yp-ctx-val">${fmtTok(ctx.lo)}–${fmtTok(ctx.hi)} <small>/ 512K · ${pctStr}</small></span></div>` +
        `<div class="yp-ctx-bar"><span class="${barCls}" style="width:${ctx.pctLo.toFixed(2)}%"></span>` +
        `<span class="yp-ctx-seg-band" style="width:${bandW.toFixed(2)}%"></span></div>` +
        `<div class="yp-ctx-sub"><span class="yp-k-chat">對話 ${fmtTok(ctx.chatTok)}</span>` +
        `<span class="yp-k-tool">工具 ${fmtTok(ctx.toolTok)}${toolDetail}</span>` +
        `<span class="yp-k-note">經驗估計區間</span></div></div>`;
    }
    if (wakesData.length || wakeNote) {
      h += '<div class="yp-sec"><span class="yp-slash">//</span>喚醒排程</div>';
      if (wakeNote) h += `<div class="yp-dim" style="color:#f5c542;padding:2px 4px">${esc(wakeNote)}</div>`;
      for (const w of wakesData) {
        const cond = w.job_id ? `等 ${w.job_id}` : (w.rem_sec != null ? `剩 ${secs(w.rem_sec)}` : "待命");
        const rep = w.repeat_sec >= 30 ? ` · 每 ${secs(w.repeat_sec)}（${w.runs}/${w.max_runs}）` : "";
        h += `<div class="yp-row st-run" style="cursor:default"><span class="yp-desc" title="${esc(w.prompt)}">${esc(w.prompt.slice(0, 48))}</span>` +
          `<span class="yp-t">${esc(cond + rep)}</span>` +
          `<button class="yp-kill" style="border-color:#62d4f5;color:#62d4f5" data-wake-now="${esc(w.id)}">立刻</button>` +
          `<button class="yp-kill" data-wake-cancel="${esc(w.id)}">取消</button></div>`;
      }
    }
    if (d.jobs.length) {
      h += '<div class="yp-sec"><span class="yp-slash">//</span>背景工作</div>';
      for (const j of d.jobs) {
        const last = String(j.tail || "").trim().split("\n").pop() || "";
        h += `<div class="yp-row st-run" style="cursor:default">${SPIN}<span class="yp-desc yp-mono" title="${esc(j.command)}">${esc(last || j.command)}</span>` +
          `<span class="yp-t">${secs(j.elapsed)} · ${((j.mem_mb || 0) / 1024).toFixed(1)} GB${j.quiet_sec >= 30 ? " · " + secs(j.quiet_sec) + "沒輸出" : ""}</span>` +
          `<button class="yp-kill" data-kill="${esc(j.id)}">停掉</button></div>`;
      }
    }
    if (d.scope === "new") h += '<div class="yp-dim">這場還沒叫過工具</div>';
    else if (d.scope === "all") {
      const otherN = (d.live ? d.live.length : 0) + (d.recent ? d.recent.length : 0);
      h += '<div class="yp-dim">這場還沒叫過本機工具（尚未對到分頁開場）</div>';
      if (otherN) {
        h += `<button class="yp-other-btn" data-other="1">${showOtherTabs ? "隱藏其他分頁紀錄" : `顯示其他分頁（${otherN} 筆）`}</button>`;
        if (showOtherTabs) {
          h += '<div style="margin-top:6px">';
          for (const r of d.live) h += callRow(Object.assign({ running: true }, r));
          for (const r of d.recent) h += callRow(r);
          h += "</div>";
        }
      }
    } else {
      (d.turns || []).forEach((g, gi) => {
        const uk = String(gi) + "|" + g.user.slice(0, 40);
        h += '<div class="yp-turn">' + (g.user
          ? `<div class="yp-user${openUsers.has(uk) ? " full" : ""}" data-user="${esc(uk)}" title="${esc(g.user)}">${esc(g.user)}</div>`
          : `<div class="yp-user none">${g.now ? "這一輪" : "（沒抓到他那句）"}</div>`);
        const all = moreTurns.has(uk), calls = all ? g.calls : g.calls.slice(0, SHOW_CALLS);
        h += '<div class="yp-calls">' + (calls.map(callRow).join("") || '<div class="yp-dim" style="padding-left:4px">沒叫工具</div>') + "</div>";
        if (g.calls.length > SHOW_CALLS) h += `<div class="yp-more" data-more="${esc(uk)}">${all ? "收起" : `還有 ${g.calls.length - SHOW_CALLS} 支`}</div>`;
        h += "</div>";
      });
    }
    const keep = body.scrollTop;
    body.innerHTML = H(h);
    body.scrollTop = keep;
  }

  let polling = false;
  async function poll(force) {
    if (polling || (!force && (document.visibilityState !== "visible" || Date.now() - liveAt < 1800))) return;
    polling = true; liveAt = Date.now();
    try {
      const busy = document.querySelector(SEL.stop) ? "1" : "0";
      const title = (document.title || "").replace(/\s*[-–—|]\s*Google\s*Gemini.*$/i, "").trim().slice(0, 60);
      const r = await get(`/live?conv=${encodeURIComponent(convId())}&first=${encodeURIComponent(firstMsg())}&cur=${encodeURIComponent(lastMsg())}&busy=${busy}&title=${encodeURIComponent(title)}`);
      if (!r) { liveOk = false; liveData = null; }
      else if (!Array.isArray(r.live)) { liveOk = "old"; liveData = null; }
      else {
        liveOk = true; liveData = r;
        if (r.connector_name && !localStorage.getItem(MCP_STORE_KEY)) {
          const cn = cleanMcpName(r.connector_name);
          if (cn && (mcpState.def !== cn || !mcpState.items.includes(cn))) {
            mcpState = { items: [cn], def: cn };
            drawMcpBar(); drawMcpMgr();
          }
        }
      }
      if (liveOk === true) await loadTopics();
      if (Date.now() - usageAt > 60000) {
        usageAt = Date.now();
        const u = await get("/usage?acct=" + acct());
        usagePct = u && typeof u.pct === "number" && u.age_min != null && u.age_min < 60 ? u.pct : null;
      }
      render();
      drawBody();
      projectSteps();
    } finally { polling = false; }
  }

  function render() {
    ensureButton();
    if (!box) return;
    const [ico, txt] = nowLine();
    const now_ = pill.querySelector(".yp-now");
    const icoEl = pill.querySelector(".yp-ico");
    const ctxEl = pill.querySelector(".yp-pill-ctx");
    if (icoEl.dataset.k !== ico) { icoEl.dataset.k = ico; icoEl.innerHTML = H(ico); }   // 不重畫就不會打斷轉圈動畫
    now_.textContent = txt; now_.title = txt;
    if (ctxEl) {
      if (liveData && liveData.scope !== "new") {
        const ctx = computeCtx(liveData);
        ctxEl.textContent = `${fmtTok(ctx.lo)}–${fmtTok(ctx.hi)}`;
        ctxEl.title = `上下文預估（P15–P85）：${fmtTok(ctx.lo)}–${fmtTok(ctx.hi)} / 512K（${Math.round(ctx.pctLo)}–${Math.round(ctx.pctHi)}%）`;
        ctxEl.style.display = "";
      } else ctxEl.style.display = "none";
    }
    drawMcpBar();
    drawStrip();
    const ver = (typeof GM_info !== "undefined" && GM_info.script && GM_info.script.version) || "1.15.3";
    document.documentElement.setAttribute("data-harness-autocontinue", JSON.stringify({ v: ver, conv: convId(), live: liveOk, wakes: wakesData.length }));
  }

  // ---------- 1.15.0（12-10）：MCP schedule_wake 自動喚醒（四道防呆：生成中／輸入框有字／5h 額度煞車／分頁 conv_id 隔離） ----------
  function findVisibleSend() {
    for (const b of document.querySelectorAll(SEL.send)) {
      if (b.disabled || b.getAttribute("aria-disabled") === "true") continue;
      const r = b.getBoundingClientRect();
      if (r.width > 0 && r.height > 0) return b;
    }
    return null;
  }

  async function executeWake(w) {
    if (wakeBusy || !w || !w.id) return;
    wakeBusy = true;
    try {
      // 防呆 1：正在生成中就先退回排隊
      if (document.querySelector(SEL.stop)) {
        await post("/wake/ack", { "Content-Type": "application/json" }, JSON.stringify({ id: w.id, ok: false, reason: "busy" }));
        return;
      }
      // 防呆 2：5 小時額度 >= 90% 煞車
      if (usagePct != null && usagePct >= 90) {
        wakeNote = `5h 額度已達 ${usagePct}%，暫緩自動喚醒（可手動點「立刻」）`;
        await post("/wake/ack", { "Content-Type": "application/json" }, JSON.stringify({ id: w.id, ok: false, reason: "quota" }));
        render(); drawBody();
        return;
      }
      // 防呆 3：輸入框不存在或使用者正在打字，絕不覆蓋草稿
      const ed = editor();
      if (!ed) {
        await post("/wake/ack", { "Content-Type": "application/json" }, JSON.stringify({ id: w.id, ok: false, reason: "no_editor" }));
        return;
      }
      const existing = (ed.innerText || "").replace(/\u200b/g, "").trim();
      if (existing) {
        wakeNote = "輸入框有未送出文字，已暫緩自動喚醒";
        await post("/wake/ack", { "Content-Type": "application/json" }, JSON.stringify({ id: w.id, ok: false, reason: "draft" }));
        render(); drawBody();
        return;
      }
      wakeNote = "";
      // 填入 @ 連接器（視設定）與喚醒提示詞
      if (w.mention !== false) {
        await ensureMention(ed, (mcpState && mcpState.def) || DEFAULT_MCP_NAME);
        await sleep(120);
      }
      ed.focus();
      caretToEnd(ed);
      const prefix = (w.mention !== false && (ed.innerText || "").trim()) ? " " : "";
      document.execCommand("insertText", false, prefix + String(w.prompt || ""));
      ed.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: w.prompt || "" }));
      await sleep(280);
      const sendBtn = findVisibleSend();
      if (!sendBtn) {
        wakeNote = "找不到可點的送出按鈕，已暫緩重試";
        await post("/wake/ack", { "Content-Type": "application/json" }, JSON.stringify({ id: w.id, ok: false, reason: "no_send_btn" }));
        render(); drawBody();
        return;
      }
      sendBtn.click();
      await post("/wake/ack", { "Content-Type": "application/json" }, JSON.stringify({ id: w.id, ok: true }));
      wakesData = wakesData.filter((x) => x.id !== w.id);
      render(); drawBody();
    } catch (e) {
      await post("/wake/ack", { "Content-Type": "application/json" }, JSON.stringify({ id: w.id, ok: false, reason: String(e).slice(0, 40) }));
    } finally {
      wakeBusy = false;
    }
  }

  async function checkWake(force) {
    const cid = convId();
    if (!cid || wakeBusy) return;
    const minGap = document.visibilityState === "visible" ? 1800 : 4800;
    if (!force && Date.now() - wakeAt < minGap) return;
    wakeAt = Date.now();
    const busy = document.querySelector(SEL.stop) ? "1" : "0";
    const title = (document.title || "").replace(/\s*[-–—|]\s*Google\s*Gemini.*$/i, "").trim().slice(0, 60);
    const r = await get(`/wake?conv=${encodeURIComponent(cid)}&first=${encodeURIComponent(firstMsg())}&busy=${busy}&title=${encodeURIComponent(title)}`);
    if (!r || !r.ok) return;
    wakesData = Array.isArray(r.pending) ? r.pending : [];
    if (Array.isArray(r.due) && r.due.length) {
      await executeWake(r.due[0]);
    } else if (isOpen()) {
      drawBody();
    }
  }

  // ---------- 選配：連接器權限詢問自動按「始終允許」（預設關閉；需要時於 Console 執行 localStorage.setItem("harness-auto-allow","1") 啟用） ----------
  const AUTO_ALLOW_KEY = "harness-auto-allow";
  const ALLOW_TEXT = ["始終允許", "始终允许", "一律允許", "一律允许", "Always allow"];
  function knownMcpNames() {
    const items = (mcpState && Array.isArray(mcpState.items) && mcpState.items.length) ? mcpState.items : [DEFAULT_MCP_NAME];
    return items.filter(Boolean);
  }
  function autoAllow() {
    if (localStorage.getItem(AUTO_ALLOW_KEY) !== "1") return;
    const names = knownMcpNames();
    for (const b of document.querySelectorAll("button")) {
      if (!ALLOW_TEXT.includes((b.innerText || "").trim()) || b.disabled) continue;
      let box = b, hit = false;
      for (let i = 0; i < 8 && box; i++, box = box.parentElement) {
        const txt = box.innerText || "";
        if (names.some((n) => txt.includes(n))) { hit = true; break; }
      }
      if (!hit) continue;
      b.click();
      document.documentElement.setAttribute("data-harness-autoallow", now() + " " + (box.innerText || "").replace(/\s+/g, " ").slice(0, 80));
    }
  }
  // ---------- 1.9.0（12-05）：偵測停止輸出，只在 Chrome 沒前景或切到別的分頁時叫本機播音效＋閃工作列 ----------
  let lastConvForNotify = convId();
  let wasBusy = false, busyTitle = "", idleSince = 0;
  function checkDoneNotify(fromTitleChange) {
    const cid = convId();
    if (cid !== lastConvForNotify) {
      lastConvForNotify = cid;
      wasBusy = false; busyTitle = ""; idleSince = 0;
      return;
    }
    const stopBtn = Boolean(document.querySelector(SEL.stop));
    const toolRunning = Boolean(liveData && Array.isArray(liveData.live) && liveData.live.length > 0);
    const busy = stopBtn || toolRunning;
    if (busy) {
      if (!wasBusy) busyTitle = document.title || "";
      wasBusy = true;
      idleSince = 0;
      return;
    }
    if (!wasBusy) return;
    const t = Date.now();
    if (!idleSince) idleSince = t;
    const titleChanged = Boolean(busyTitle && document.title && document.title !== busyTitle);
    const quietMs = t - idleSince;
    // 連續閒置滿 2.5 秒（或標題改變＋閒置 1 秒），避免工具交接瞬間誤觸發
    if (quietMs < 2500 && !(titleChanged && (fromTitleChange || quietMs >= 1000))) return;

    wasBusy = false; busyTitle = ""; idleSince = 0;
    const tabHidden = document.hidden || !document.hasFocus();
    if (!tabHidden) {
      document.documentElement.setAttribute("data-harness-notify", now() + " skipped:focused");
      return;
    }
    const payload = JSON.stringify({
      title: (document.title || "").replace(/\s*-\s*Google Gemini\s*$/, ""),
      tab_hidden: true,
      conv: cid,
      reason: titleChanged ? "title+stop" : "stop",
    });
    post("/notify", { "Content-Type": "application/json" }, payload).then((r) => {
      document.documentElement.setAttribute("data-harness-notify", now() + " " + JSON.stringify(r || {}));
    });
  }

  // 監聽分頁標題變動：即使在背景分頁被降頻，任務完成改標題也能即時觸發檢查
  const titleEl = document.querySelector("title");
  if (titleEl) {
    new MutationObserver(() => { try { checkDoneNotify(true); } catch (e) {} })
      .observe(titleEl, { childList: true, characterData: true, subtree: true });
  }

  // ---------- 偵測 Gemini 原生「🔧 <MCP 名稱>」步驟行，原位投影工具動作與目的 ----------
  const escRe = (s) => String(s).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const normKey = (s) => {
    let out = String(s || "").replace(LEAD_RE, "");
    for (const n of knownMcpNames()) {
      out = out.replace(new RegExp("^[\\s\\uFEFF]*@?" + escRe(n) + "[\\s\\uFEFF]*", "i"), "");
    }
    return out.replace(/[^\w\u4e00-\u9fff]+/g, "").slice(0, 60);
  };
  function isHarnessStepRow(row) {
    if (!row || !row.matches || !row.matches(".step-row")) return false;
    if (!row.querySelector('mat-icon[fonticon="build"], mat-icon[data-mat-icon-name="build"]')) return false;
    const st = row.querySelector(":scope > .step-text");
    const txt = st ? (st.textContent || "").trim() : "";
    return Boolean(txt && knownMcpNames().includes(txt));
  }
  function clusterWaves(calls, targetCount) {
    if (!calls.length || targetCount <= 0) return [];
    const sorted = calls.slice().sort((a, b) => (a.at || 0) - (b.at || 0));
    const waves = [];
    for (const c of sorted) {
      const cStart = c.at || 0;
      const last = waves[waves.length - 1];
      if (last) {
        const prevEnd = Math.max(...last.map((x) => (x.at || 0) + (x.running ? (x.sec || 0) : (x.ms || 0) / 1000)));
        if ((c.running && last.some((x) => x.running)) || (cStart > 0 && prevEnd > 0 && cStart <= prevEnd + 0.65)) {
          last.push(c);
          continue;
        }
      }
      waves.push([c]);
    }
    while (waves.length > targetCount) {
      let bestI = 0, bestGap = Infinity;
      for (let i = 0; i < waves.length - 1; i++) {
        const endA = Math.max(...waves[i].map((x) => (x.at || 0) + (x.running ? (x.sec || 0) : (x.ms || 0) / 1000)));
        const startB = Math.min(...waves[i + 1].map((x) => x.at || 0));
        const gap = startB - endA;
        if (gap < bestGap) { bestGap = gap; bestI = i; }
      }
      waves.splice(bestI, 2, waves[bestI].concat(waves[bestI + 1]));
    }
    return waves;
  }
  function inlineCallHtml(r) {
    const k = `${r.at || 0}|${r.tool}|${r.brief}`;
    const stCls = r.running ? "st-run" : (r.state === "denied" || r.state === "error" ? "st-bad" : "st-ok");
    const desc = r.desc
      ? `<span class="harness-step-desc" title="${esc(r.brief)}">${esc(r.desc)}</span>`
      : `<span class="harness-step-desc harness-mono" title="${esc(r.brief)}">${esc(r.brief)}</span>`;
    const bad = r.state === "denied" ? '<span class="harness-step-bad">被擋</span>' : r.state === "error" ? '<span class="harness-step-bad">出錯</span>' : "";
    const tStr = r.running ? `執行中 ${secs(r.sec || 0)}` : dur(r.ms || 0);
    let h = `<div class="harness-step-item ${stCls}" data-inline-row="${esc(k)}">` +
      `<span class="harness-step-tag">${esc(TOOL_ZH[r.tool] || r.tool)}</span>${desc}${bad}` +
      `<span class="harness-step-t" title="${esc(r.ts || "")}">${tStr}</span></div>`;
    if (openInlineRows.has(k)) {
      h += `<div class="harness-step-detail">${r.desc ? `<div class="harness-in">${esc(r.brief)}</div>` : ""}` +
        (r.running ? "" : `<pre>${esc(r.out || "（沒有回傳）")}${r.out_len > 800 ? `\n…（共 ${r.out_len} 字，只顯示前 800）` : ""}</pre>`) + "</div>";
    }
    return h;
  }
  function projectSteps() {
    if (!liveData || liveData.scope !== "conv" || !Array.isArray(liveData.turns) || !liveData.turns.length) return;
    ensureButton(); // 確保樣式已注入
    const resps = Array.from(document.querySelectorAll("model-response"));
    if (!resps.length) return;
    const queries = Array.from(document.querySelectorAll("user-query"));
    const turns = liveData.turns;
    const usedTurns = new Set();
    const pending = [];
    const applyTurnToRows = (harnessRows, matched) => {
      const seen = new Set(), calls = [];
      for (const g of matched) {
        for (const c of (g.calls || [])) {
          const ck = `${c.at || 0}|${c.tool}|${c.brief}|${c.running ? 1 : 0}`;
          if (!seen.has(ck)) { seen.add(ck); calls.push(c); }
        }
      }
      if (!calls.length) return;
      const waves = clusterWaves(calls, harnessRows.length);
      for (let wi = 0; wi < waves.length && wi < harnessRows.length; wi++) {
        const row = harnessRows[wi], wave = waves[wi];
        const sig = wave.map((c) => {
          const k = `${c.at || 0}|${c.tool}|${c.brief}`;
          return `${k}|${c.state || ""}|${c.running ? c.sec : c.ms}|${c.desc || ""}|${openInlineRows.has(k) ? 1 : 0}`;
        }).join(";;");
        let wrap = row.querySelector(":scope > .harness-step-body");
        if (wrap && wrap.dataset.harnessSig === sig) continue;
        row.classList.add("harness-step-enhanced");
        if (!wrap) {
          wrap = document.createElement("div");
          wrap.className = "harness-step-body";
          row.appendChild(wrap);
        }
        wrap.dataset.harnessSig = sig;
        wrap.innerHTML = H(wave.map(inlineCallHtml).join(""));
      }
    };
    for (let ri = 0; ri < resps.length; ri++) {
      const harnessRows = Array.from(resps[ri].querySelectorAll("spark-thinking-steps .step-row")).filter(isHarnessStepRow);
      if (!harnessRows.length) continue;
      let matched = [];
      if (queries[ri]) {
        const qk = normKey(queryText(queries[ri]));
        if (qk) matched = turns.filter((g) => !usedTurns.has(g) && g.calls && g.calls.length && normKey(g.user) && (qk.includes(normKey(g.user)) || normKey(g.user).includes(qk)));
      }
      if (!matched.length && ri === resps.length - 1) matched = turns.filter((g) => !usedTurns.has(g) && g.now && g.calls && g.calls.length);
      if (matched.length) {
        matched.forEach((g) => usedTurns.add(g));
        applyTurnToRows(harnessRows, matched);
      } else {
        pending.push(harnessRows);
      }
    }
    // 兜底：若尚有未對上的扳手回合與未配對的有工具回合（例：擷取檔漏字或舊版包殼無 turn_idx），從最新往回依序配對
    if (pending.length) {
      const unused = turns.filter((g) => !usedTurns.has(g) && g.calls && g.calls.length); // turns 原本就是新在前
      for (let i = 0; i < pending.length && i < unused.length; i++) {
        applyTurnToRows(pending[pending.length - 1 - i], [unused[i]]);
      }
    }
  }

  // 點擊投影出的工具行展開／收起參數與回傳（不讓事件冒泡去收合 Gemini 步驟區塊）
  document.addEventListener("click", (e) => {
    const item = e.target && e.target.closest ? e.target.closest(".harness-step-item[data-inline-row]") : null;
    if (!item) return;
    e.stopPropagation();
    const k = item.getAttribute("data-inline-row");
    openInlineRows.has(k) ? openInlineRows.delete(k) : openInlineRows.add(k);
    projectSteps();
  }, true);

  // MutationObserver：偵測到新的「🔧 <MCP 名稱>」步驟行立刻拉一次 /live 並投影，不傻等輪詢
  let stepPollTimer = 0;
  function onStepMutation(muts) {
    let sawHarness = false;
    for (const m of muts) {
      if (m.target && m.target.closest && m.target.closest("#harness-panel, .harness-step-body")) continue;
      for (const n of m.addedNodes) {
        if (n.nodeType !== 1) continue;
        if (isHarnessStepRow(n)) { sawHarness = true; break; }
        if (n.querySelector && n.querySelector('spark-thinking-steps .step-row, mat-icon[fonticon="build"], mat-icon[data-mat-icon-name="build"]')) {
          const rows = n.matches && n.matches(".step-row") ? [n] : Array.from(n.querySelectorAll(".step-row"));
          if (rows.some(isHarnessStepRow)) { sawHarness = true; break; }
        }
      }
      if (sawHarness) break;
    }
    if (!sawHarness) return;
    projectSteps();
    clearTimeout(stepPollTimer);
    stepPollTimer = setTimeout(() => { poll(true); }, 120);
  }
  if (document.body) {
    new MutationObserver(onStepMutation).observe(document.body, { childList: true, subtree: true });
  }

  function tick() {
    autoAllow();
    checkDoneNotify(false);
    render();
  }

  document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") { poll(true); checkWake(true); } });
  setInterval(() => { try { tick(); poll(false); checkWake(false); } catch (e) {
    document.documentElement.setAttribute("data-harness-autocontinue-error", String(e)); } }, 1000);
})();
