# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=1.10,<2", "send2trash>=1.8", "psutil>=5.9"]
# ///
"""網頁版 Gemini 的本機 MCP 包殼（Harness）。

透過自訂 MCP 連接器讓網頁版 Gemini 安全操作 Windows 本機，包含三大核心：
  1. 工具：start（開場規則）、read_file（含一次性暫時看圖連結）、grep、glob、edit_file、write_file、
     delete_path、run_command、job_status、job_kill、schedule_wake、cancel_wake。
     run_command 一律放進 Windows Job Object 工作箱執行（jobs.py），最多等 FG_WAIT 秒，未完成自動轉背景。
     全部工具皆以 @threaded 丟執行緒執行，避免單一呼叫阻塞 FastMCP 事件迴圈。
  2. 守門：內建通用安全守門（擋金鑰檔、刪檔強制走 delete_path 丟回收筒、擋無管線整份讀檔與遞迴列檔），
     並留有 [Extension Point] 供使用者接入自訂 PreToolUse / PostToolUse hooks。
  3. 本機側邊通道：於 127.0.0.1:18791 提供給篡改猴使用的 HTTP API（/live、/turns、/topics、/wake、/notify 等），
     另於隔離埠 127.0.0.1:18792 提供一次性亂碼暫時圖片連結（/img）。

由 mcp-auth-proxy 以 stdio 啟動（見 launcher.py），所有環境路徑與選配介面由 config.json 設定。
"""
import ctypes
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import uuid
import winsound
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import functools
import inspect
from typing import Annotated

import anyio
from pydantic import Field
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from send2trash import send2trash

import jobs

HERE = Path(__file__).resolve().parent


def _load_config() -> dict:
    p = HERE / "config.json"
    if not p.exists():
        p = HERE / "config.example.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


CFG = _load_config()
CONNECTOR_NAME = str(CFG.get("connector_name") or "My Local Harness")
LOGS = Path(os.environ.get("HARNESS_LOGS") or HERE / "logs")
CALLS = LOGS / "calls"
TURNS = LOGS / "turns"
JOB_LOGS = LOGS / "jobs"
FG_WAIT = 50   # run_command 最多等幾秒就轉背景（Google 等太久會放棄重送，導致 MCP 斷線假象）
HOME = Path.home()
PY = sys.executable
import shutil
RG = shutil.which("rg") or "rg"
NOWIN = 0x08000000
DEFAULT_CWD = str(CFG.get("default_cwd") or str(HOME))
CAPTURE_PORT = int(os.environ.get("HARNESS_PORT") or CFG.get("capture_port") or 18791)
NO_HOOKS = bool(os.environ.get("HARNESS_NOHOOKS"))
# 回傳會整段留在對話上下文裡反覆重讀，因此強制截斷上限
MAX_OUT = 20_000
RUN_MAX = 8_000
READ_DEFAULT = 400
IDLE_NEW_SESSION = 30 * 60

# 金鑰、憑證類檔案：預設禁止雲端代理存取
SECRET_RE = re.compile(
    r"(\.secrets\b|credentials?\.json|\.credentials|storage-state|state_\d+\.json"
    r"|(?<![\w.])\.env(?![\w])|id_rsa|id_ed25519|[/\\]\.ssh[/\\]|keyring|Get-StoredCredential|CredRead|cmdkey)",
    re.I)
SECRET_NAME = re.compile(r"(secret|credential|apikey|api_key|password|(^|[._-])tokens?\.(json|txt)$)", re.I)
# 刪除一律走 delete_path（丟資源回收筒）；git rm 有版控放行
DELETE_RE = re.compile(r"(?<![\w.-])(Remove-Item|rmdir|rd|del|erase|ri|rm|Clear-RecycleBin|Format-Volume)(?![\w-])", re.I)

READ_CMD = re.compile(r"^(cat|type|gc|Get-Content)\b", re.I)
LIST_CMD = re.compile(r"^(Get-ChildItem|gci|ls|dir)\b.*\s-(Recurse|r|s)\b", re.I)


def bulk_read(cmd):
    """指令裡有沒有「整份讀檔」或「整棵遞迴列檔」且沒接管線縮小：回 'read'／'list'／''"""
    for st in re.split(r"[;\n]|&&|\|\|", cmd):
        st = st.strip()
        if "|" in st:
            continue
        if READ_CMD.match(st) and not re.search(r"-(TotalCount|Head|Tail|First|Last)\b", st, re.I):
            return "read"
        if LIST_CMD.match(st):
            return "list"
    return ""


mcp = FastMCP(
    "local-harness",
    instructions=(f"Tools on the user's Windows PC (default workspace: {DEFAULT_CWD}). Call start first in every new chat. "
                  "Paths are absolute Windows paths. Shell is PowerShell 7."),
)

_session = {"sid": "", "last": 0.0}
_lock = threading.Lock()
# 11-30：他同時開好幾個 Gemini 分頁，全域一個 sid 會混在一起。start 回一串代碼，Gemini 之後每次叫工具帶
# session=那串（threaded 自動幫每支工具加這個參數），就照它分場；沒帶的才退回「最近一次 start、閒置 30 分換新」。
SID_RE = re.compile(r"^gw-\d{8}-\d{6}(-\d+)?$")
CUR = threading.local()      # 這次呼叫的 description／session（threaded 在工作執行緒裡設）
START_FIRST = {}             # sid → start 帶的第一句（正規化），小視窗靠它對到分頁


# ---------- 共用 ----------
def sid(new=False):
    want = getattr(CUR, "session", "")
    with _lock:
        now = time.time()
        if not new and SID_RE.match(want or ""):
            return want
        if not new:
            # 壓縮後模型偶爾漏帶 session：若此刻剛好只有 1 個正在生成的活躍分頁且已有綁定 sid，優先歸回該分頁
            sole = _sole_busy_conv()
            if sole:
                _load_conv_sids()
                bound = CONV_SIDS.get(sole) or []
                if bound:
                    return bound[-1]
        if new or not _session["sid"] or now - _session["last"] > IDLE_NEW_SESSION:
            s = base = "gw-" + time.strftime("%Y%m%d-%H%M%S")
            i = 2
            while s in START_FIRST:   # 兩個分頁同一秒叫 start
                s, i = f"{base}-{i}", i + 1
            _session["sid"] = s
        _session["last"] = now
        return _session["sid"]


def run(cmd, payload=None, timeout=20, cwd=None):
    r = subprocess.run(cmd, input=json.dumps(payload or {}, ensure_ascii=False).encode("utf-8"),
                       capture_output=True, timeout=timeout, creationflags=NOWIN, cwd=cwd)
    return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")


def log_call(rec):
    try:
        _acc_sid_stats(rec)
    except Exception:
        pass
    try:
        CALLS.mkdir(parents=True, exist_ok=True)
        with (CALLS / (time.strftime("%Y-%m-%d") + ".jsonl")).open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def clip(s, n=MAX_OUT):
    return s if len(s) <= n else s[:n] + f"\n…（後面還有 {len(s) - n} 字，被截掉了；請縮小範圍或分段讀）"


def norm(p):
    return os.path.abspath(os.path.expanduser(p or ""))


def guard(script, payload):
    """跑 Claude 的 PreToolUse 守門腳本；擋下回理由（exit 2＋stderr 或 JSON deny 都認）。"""
    try:
        rc, so, se = run([PY, "-I", str(script)], payload, timeout=10)
    except Exception as e:
        return f"守門腳本 {script.name} 執行失敗（{e!r}），為了安全先擋下。"
    if rc == 2 and se.strip():
        return se.strip()
    if so.strip():
        try:
            spec = json.loads(so).get("hookSpecificOutput", {})
        except ValueError:
            return ""
        if spec.get("permissionDecision") == "deny":
            return spec.get("permissionDecisionReason", "") or "被守門規則擋下。"
    return ""


def localize(why):
    """[Extension Point] 將外部 hook 回傳的拒絕原因轉為本連接器的工具名提示。"""
    return (why.replace("Grep", "grep")
               .replace("Read", "read_file"))


_HARNESS_DATA = str((HERE / "data").resolve()).lower()
_HARNESS_CFG = str((HERE / "config.json").resolve()).lower()


def secret_hit(*texts):
    for t in texts:
        if not t:
            continue
        if SECRET_RE.search(t):
            return True
        low = t.replace("/", "\\").lower()
        if _HARNESS_DATA in low or _HARNESS_CFG in low:
            return True
        try:
            rp = str(Path(t).resolve()).lower()
            if rp == _HARNESS_CFG or rp == _HARNESS_DATA or rp.startswith(_HARNESS_DATA + "\\"):
                return True
        except OSError:
            pass
    return False


def precheck(tool, tin, cwd):
    """回傳擋下的理由；空字串＝放行。可於此擴充自訂 PreToolUse 守門規則。"""
    if tool in ("job_status", "job_kill", "schedule_wake", "cancel_wake"):   # 只看／關工作箱與本對話喚醒排程
        return ""
    path = tin.get("file_path") or tin.get("path") or ""
    cmd = tin.get("command") or ""
    if secret_hit(path, cmd) or (path and SECRET_NAME.search(os.path.basename(path))):
        return "⛔ 這是金鑰或登入狀態類的檔案，雲端代理不准存取。請改用其他做法，或由使用者手動處理。"
    if cmd:
        m = DELETE_RE.search(cmd)
        if m and not re.search(r"\bgit\s+rm\b", cmd, re.I):
            return f"⛔ 指令裡有刪除（{m.group(1)}）。刪檔一律用 delete_path 工具（丟資源回收筒，可還原），不要用指令刪。"
        kind = bulk_read(cmd)
        if kind == "read":
            return ("⛔ 不要用 run_command 整份讀檔：回傳會整段留在對話裡，之後每一步都重吃額度。"
                    "改用 read_file（大檔先 grep 找行號，再帶 offset／limit 讀那段）。")
        if kind == "list":
            return "⛔ 不要用 run_command 遞迴列整棵資料夾：改用 glob（帶 pattern 與 head_limit），或接 | Select-Object -First N。"
    # [Extension Point] 若你有自己的 PreToolUse hook（例如特定目錄保護、大檔守門），可於此呼叫 guard(...)
    return ""


def change_log(event, s, tid, claude_tool, tin, cwd):
    """[Extension Point] 工具呼叫前後的改動紀錄介面（預設為空，可接入你自己的稽核／快照系統）。"""
    if NO_HOOKS:
        return


def after_write(path):
    """[Extension Point] 寫檔後置 hook（可接入自動 linter、編碼修正、自動快照等）；回傳的字串清單會附在工具回傳尾端。"""
    return []


def after_command(cmd, cwd):
    """[Extension Point] 指令執行後置 hook；回傳的字串清單會附在工具回傳尾端。"""
    return []


def call(tool, tin, body, writes=None, claude_tool=None):
    """一次工具呼叫的外框：守門 → 改動紀錄（前）→ 做事 → 改動紀錄（後）→ 體檢 → 記 log"""
    s, tid, t0 = sid(), "gw_" + uuid.uuid4().hex[:16], time.time()
    CUR.sid = s
    cwd = tin.get("cwd") or DEFAULT_CWD
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "sid": s, "tid": tid, "tool": tool, "args": tin}
    if getattr(CUR, "desc", ""):
        rec["desc"] = CUR.desc
    why = precheck(tool, tin, cwd)
    if not why:
        try:
            why = must_gate(s, tool, tin)
            if why:
                rec["gate"] = True
        except Exception:
            why = ""
    if why:
        rec.update(denied=why[:300], ms=int((time.time() - t0) * 1000))
        log_call(rec)
        return why
    if claude_tool:
        change_log("PreToolUse", s, tid, claude_tool, writes or tin, cwd)
    try:
        out, notes = body()
        err = False
    except Exception as e:
        out, notes, err = f"錯誤：{type(e).__name__}: {e}", [], True
    if claude_tool:
        change_log("PostToolUse", s, tid, claude_tool, writes or tin, cwd)
    if notes:
        out += "\n\n【後置檢查】\n" + "\n".join(notes)
    extra = ""
    if not err:
        try:
            if tool == "read_file" and os.path.normcase(norm(tin["file_path"])).startswith(os.path.normcase(str(PROJECTS))):
                DELIVERED.setdefault(s, set()).add(os.path.normcase(norm(tin["file_path"])))   # 它自己讀了記憶檔
            extra = "\n\n".join(x for x in (auto_attach(s, tin), related_attach(s, tool, tin)) if x)
        except Exception:
            pass
    if extra:
        rec["attached"] = len(extra)
    rec.update(ms=int((time.time() - t0) * 1000), error=err, result=out[:20_000], out_len=len(out))
    log_call(rec)
    return clip(out) + ("\n\n" + extra if extra else "")


# ---------- 工具 ----------
# 11-30：他要像 VS Code 那樣每支工具有一句白話說明（看得出 Gemini 有沒有懂他的意思），也要分得出是哪個分頁叫的。
# 不在每支工具各寫一次：threaded 幫 start 以外的工具在參數簽名最後補這兩個，叫之前拿掉、放進 CUR。
EXTRA_PARAMS = [
    inspect.Parameter("description", inspect.Parameter.KEYWORD_ONLY, default="", annotation=Annotated[str, Field(
        description="One short sentence telling the user what this call does and why "
                    "(e.g. Read README.md to check setup steps). Always fill it; the user reads it in the live panel.")]),
    inspect.Parameter("session", inspect.Parameter.KEYWORD_ONLY, default="", annotation=Annotated[str, Field(
        description="The session code that start returned for this chat (gw-...). Always pass it unchanged.")]),
]


def threaded(fn):
    """FastMCP 1.x 的同步工具直接在事件迴圈跑，一支卡住整個連接器全卡（11-28 踩過）；包成丟執行緒的非同步版。
    FastMCP 讀 __signature__（有設就不往 __wrapped__ 找），所以補上的兩個參數會出現在給 Google 的工具定義裡。"""
    extra = fn.__name__ != "start"

    @functools.wraps(fn)
    async def wrapper(*a, **kw):
        desc = re.sub(r"\s+", " ", str(kw.pop("description", "") or "")).strip()[:200] if extra else ""
        sess = str(kw.pop("session", "") or "").strip() if extra else ""
        key = live_begin(fn.__name__, kw, desc, sess)
        out = None

        def in_thread():
            CUR.desc, CUR.session, CUR.sid = desc, sess, ""
            try:
                return fn(*a, **kw)
            finally:
                CUR.desc = CUR.session = CUR.sid = ""
        try:
            out = await anyio.to_thread.run_sync(in_thread)
            return out
        finally:
            live_end(key, out)
    if extra:
        sig = inspect.signature(fn)
        wrapper.__signature__ = sig.replace(parameters=list(sig.parameters.values()) + EXTRA_PARAMS)
    return wrapper


# ---------- 給網頁小視窗看「現在在跑什麼」（GET /live）：calls 紀錄要等跑完才寫，這裡記在跑的 ----------
LIVE, RECENT, LIVE_LOCK = {}, [], threading.Lock()
RECENT_KEEP = 300   # 好幾個分頁共用，留多一點再照分頁篩
RECENT_SHOW = 15
TURN_SHOW = 20         # 小視窗與對話投影最多列幾輪
CALLS_PER_TURN = 40


def brief(tool, a):
    """一行重點：檔名、行數、指令開頭"""
    base = lambda p: os.path.basename(str(p or "").rstrip("\\/")) or str(p or "")
    if tool == "read_file":
        off, lim = a.get("offset") or 0, a.get("limit") or 0
        return base(a.get("file_path")) + (f" 第 {off or 1}–{(off or 1) + lim - 1} 行" if lim else (f" 從第 {off} 行" if off else ""))
    if tool == "grep":
        return f"「{str(a.get('pattern', ''))[:60]}」 {base(a.get('path'))}"
    if tool == "glob":
        return f"{a.get('pattern', '')} {base(a.get('path'))}"
    if tool in ("edit_file", "write_file"):
        return base(a.get("file_path"))
    if tool == "delete_path":
        return base(a.get("path"))
    if tool == "run_command":
        return ("〔背景〕" if a.get("background") else "") + re.sub(r"\s+", " ", str(a.get("command", "")))[:160]
    if tool in ("job_status", "job_kill"):
        return str(a.get("job_id") or "全部")
    if tool == "schedule_wake":
        if a.get("job_id"):
            return f"等 {a.get('job_id')}"
        if a.get("at"):
            return str(a.get("at"))
        if a.get("delay_sec"):
            return f"{a.get('delay_sec')} 秒後"
        if a.get("repeat_sec"):
            return f"每 {a.get('repeat_sec')} 秒"
        return str(a.get("prompt") or "")[:40]
    if tool == "cancel_wake":
        return str(a.get("wake_id") or "查清單")
    if tool == "start":
        return str(a.get("first_message", ""))[:60]
    return ""


def live_begin(tool, kw, desc="", sess=""):
    key = uuid.uuid4().hex[:12]
    with LIVE_LOCK:
        LIVE[key] = {"tool": tool, "brief": brief(tool, kw), "desc": desc, "t0": time.time(),
                     "sid": sess if SID_RE.match(sess) else _session["sid"]}
    return key


def live_end(key, out):
    with LIVE_LOCK:
        r = LIVE.pop(key, None)
        if not r:
            return
        s = out if isinstance(out, str) else ""
        state = "error" if out is None or s.startswith("錯誤：") else ("denied" if s.startswith("⛔") else "ok")
        RECENT.append({"tool": r["tool"], "brief": r["brief"], "desc": r["desc"], "at": r["t0"],
                       "sid": _session["sid"] if r["tool"] == "start" else r["sid"],
                       "ts": time.strftime("%H:%M:%S", time.localtime(r["t0"])),
                       "ms": int((time.time() - r["t0"]) * 1000), "state": state, "out_len": len(s), "out": s[:800]})
        del RECENT[:-RECENT_KEEP]


CONV_SIDS_FILE = LOGS / "conv_sids.json"
CONV_SIDS: dict[str, list[str]] = {}   # conv_id → 已綁定的 sid 清單（持久化，捲動或重開不遺失）
SID_STATS: dict[str, dict] = {}        # sid → {calls, chars, tokens, start_tokens}


def _load_conv_sids():
    if CONV_SIDS or not CONV_SIDS_FILE.exists():
        return
    try:
        d = json.loads(CONV_SIDS_FILE.read_text(encoding="utf-8", errors="replace"))
        if isinstance(d, dict):
            for k, v in d.items():
                if isinstance(k, str) and isinstance(v, list):
                    CONV_SIDS[k] = [x for x in v if isinstance(x, str)]
    except Exception:
        pass


def _save_conv_sids():
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        # 只留最近 200 個對話的綁定
        items = list(CONV_SIDS.items())[-200:]
        CONV_SIDS_FILE.write_text(json.dumps(dict(items), ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _call_tokens(r: dict) -> tuple[int, float]:
    args = json.dumps(r.get("args") or {}, ensure_ascii=False)
    out_n = r.get("out_len") or 0
    if r.get("tool") != "start":
        out_n = min(out_n, MAX_OUT + 200)
    out_n += r.get("attached") or 0
    sample = args + (r.get("result") or r.get("denied") or "")
    ratio = est_tokens(sample) / len(sample) if len(sample) > 200 else 0.6
    chars = len(args) + out_n
    return chars, chars * ratio


def _acc_sid_stats(r: dict):
    s = r.get("sid") or ""
    if not s:
        return
    chars, tok = _call_tokens(r)
    with LIVE_LOCK:
        st = SID_STATS.setdefault(s, {"calls": 0, "chars": 0, "tokens": 0.0, "start_tokens": 0.0})
        st["calls"] += 1
        st["chars"] += chars
        st["tokens"] += tok
        if r.get("tool") == "start":
            st["start_tokens"] += tok


def _sid_ts(s: str) -> float:
    m = re.match(r"^gw-(\d{8}-\d{6})", s or "")
    if not m:
        return 0.0
    try:
        return time.mktime(time.strptime(m.group(1), "%Y%m%d-%H%M%S"))
    except Exception:
        return 0.0


def first_match(fm, u):
    """start 帶的第一句 fm 跟畫面上第一則 u（都已正規化）算不算同一場：
    要求較短那側整段被包含在較長那側（容忍 DOM 重複貼字或單側截斷），
    避免多張同目錄工單因前 24～60 字相同而互撞；只有兩側都長於 80 字才放寬前 80 字比對。"""
    if len(fm) < 8 or len(u) < 8:
        return False
    if fm in u or u in fm:
        return True
    if len(fm) >= 80 and len(u) >= 80 and (fm[:80] in u or u[:80] in fm):
        return True
    return False


HIST_CACHE: dict[tuple, list[dict]] = {}


def _jsonl_row_to_recent(r: dict) -> dict:
    res = r.get("denied") or r.get("result") or ""
    return {"tool": r.get("tool", ""), "brief": brief(r.get("tool", ""), r.get("args") or {}),
            "desc": r.get("desc", ""), "sid": r.get("sid") or "", "at": _secs(r.get("ts") or "") or 0,
            "ts": (r.get("ts") or "")[11:19], "ms": r.get("ms") or 0,
            "state": "denied" if r.get("denied") else ("error" if r.get("error") else "ok"),
            "out_len": r.get("out_len") or len(res), "out": res[:800]}


def hist_calls_for_sids(sids: set[str], expected_total: int) -> list[dict]:
    """舊對話的呼叫已掉出記憶體 RECENT 時，按需從近 14 天 calls/*.jsonl 回撈並快取"""
    if not sids:
        return []
    key = (tuple(sorted(sids)), expected_total)
    if key in HIST_CACHE:
        return HIST_CACHE[key]
    out = []
    now_t = time.time()
    for days_ago in range(13, -1, -1):
        p = CALLS / (time.strftime("%Y-%m-%d", time.localtime(now_t - days_ago * 86400)) + ".jsonl")
        if not p.exists():
            continue
        try:
            for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
                if not any(s in ln for s in sids):
                    continue
                try:
                    r = json.loads(ln)
                except Exception:
                    continue
                if (r.get("sid") or "") in sids:
                    out.append(_jsonl_row_to_recent(r))
        except Exception:
            pass
    out.reverse()  # 新在前，跟 recent 一致
    if len(HIST_CACHE) > 40:
        HIST_CACHE.clear()
    HIST_CACHE[key] = out
    return out


def seed_recent():
    """包殼剛重開時 RECENT、START_FIRST、SID_STATS 是空的：從近 14 天 calls 紀錄補索引與統計"""
    _load_conv_sids()
    lines = []
    now_t = time.time()
    for days_ago in range(13, -1, -1):
        p = CALLS / (time.strftime("%Y-%m-%d", time.localtime(now_t - days_ago * 86400)) + ".jsonl")
        if not p.exists():
            continue
        try:
            lines += p.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception:
            pass
    rows = []
    new_stats: dict[str, dict] = {}
    for ln in lines:
        try:
            r = json.loads(ln)
        except Exception:
            continue
        s = r.get("sid") or ""
        if r.get("tool") == "start" and s:
            START_FIRST.setdefault(s, _norm_text((r.get("args") or {}).get("first_message")))
        if s:
            chars, tok = _call_tokens(r)
            st = new_stats.setdefault(s, {"calls": 0, "chars": 0, "tokens": 0.0, "start_tokens": 0.0})
            st["calls"] += 1
            st["chars"] += chars
            st["tokens"] += tok
            if r.get("tool") == "start":
                st["start_tokens"] += tok
        rows.append(_jsonl_row_to_recent(r))
    with LIVE_LOCK:
        if not RECENT:
            RECENT.extend(rows[-RECENT_KEEP:])
        for s, st in new_stats.items():
            SID_STATS.setdefault(s, st)
    _reconcile_conv_sids()


def _reconcile_conv_sids():
    """啟動時清掉 conv_sids.json 裡的跨對話重複綁定，確保一個 sid 只屬於一個對話。
    注意：長對話虛擬捲動時 turns 檔或畫面可能不含第一句，因此不再因 cands 未命中而撤銷既有綁定。"""
    if not CONV_SIDS:
        return
    changed = False
    # 若同一個 sid 被多個對話共享，依精準命中與時間最接近選出唯一歸屬
    sid_to_convs: dict[str, list[str]] = {}
    for c, sids in CONV_SIDS.items():
        for s in sids:
            sid_to_convs.setdefault(s, []).append(c)
    for s, convs in sid_to_convs.items():
        if len(convs) <= 1:
            continue
        st = _sid_ts(s)
        fm = START_FIRST.get(s, "")

        def _score(c):
            cands = conv_first_candidates(c)
            hit = 1 if (fm and cands and any(first_match(fm, u) for u in cands)) else 0
            ts_list = [d for _, d in conv_turns(c) if d]
            dt = min((abs(d - st) for d in ts_list), default=1e9) if st else 1e9
            return (hit, -dt)

        best = max(convs, key=_score)
        for c in convs:
            if c != best:
                CONV_SIDS[c] = [x for x in CONV_SIDS.get(c, []) if x != s]
                if not CONV_SIDS[c]:
                    CONV_SIDS.pop(c, None)
                changed = True
    if changed:
        _save_conv_sids()


def conv_turns(conv):
    """擷取檔裡這場的回合 [(他那句, 寫完的秒數)]；擷取是回合寫完才送，所以 seen 也是寫完時，分組用 done"""
    if not (conv and re.fullmatch(r"[0-9a-zA-Z_-]+", conv)):
        return []
    try:
        d = json.loads((TURNS / f"{conv}.json").read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return []
    return [(t.get("user") or "", _secs(t.get("done") or t.get("seen") or "") or 0) for t in d.get("turns", [])]


def conv_turns_tokens(conv) -> int:
    """從擷取檔算這場對話目前已存的文字 token（user + model），用來補畫面虛擬捲動漏掉的舊回合"""
    if not (conv and re.fullmatch(r"[0-9a-zA-Z_-]+", conv)):
        return 0
    try:
        d = json.loads((TURNS / f"{conv}.json").read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return 0
    tot = 0.0
    for t in d.get("turns", []):
        tot += est_tokens((t.get("user") or "") + "\n" + (t.get("model") or ""))
    return int(tot)


def conv_first_candidates(conv, first=""):
    """候選第一則清單：畫面送來的 first＋擷取檔所有非空 user 回合（避免長對話捲動或擷取檔序錯位時單一字串對不到）"""
    cands = []
    nf = _norm_text(first)
    if nf:
        cands.append(nf)
    for u, _ in conv_turns(conv):
        nu = _norm_text(u)
        if nu and nu not in cands:
            cands.append(nu)
    return cands


def conv_first(conv, first=""):
    """這個分頁的第一則：畫面或擷取檔第一個非空文字"""
    cands = conv_first_candidates(conv, first)
    return cands[0] if cands else ""


MENTION_RE = re.compile(r"^[\s\ufeff]*@?" + re.escape(CONNECTOR_NAME) + r"[\s\ufeff]*", re.I)   # 畫面上的提及前後夾零寬字元


def group_turns(conv, cur, live, recent):
    """把工具照他哪一句分組：每支歸給「寫完時間在它之後的第一個回合」，都沒有就是正在跑的這一輪（他那句用畫面上最後一則）。
    回傳新的在前，最多 TURN_SHOW 組。"""
    turns = [(u, d) for u, d in conv_turns(conv) if d]
    groups = [{"user": MENTION_RE.sub("", u)[:400], "calls": [], "turn_idx": idx} for idx, (u, d) in enumerate(turns)]
    tail = {"user": MENTION_RE.sub("", cur or "")[:400], "calls": [], "now": True, "turn_idx": len(turns)}
    for r in sorted(recent, key=lambda r: r.get("at") or 0):
        i = next((k for k, (_, d) in enumerate(turns) if (r.get("at") or 0) <= d + 2), None)
        (groups[i] if i is not None else tail)["calls"].append(r)
    tail["calls"] += live
    if tail["calls"] or not groups:
        if groups and _norm_text(tail["user"]) == _norm_text(groups[-1]["user"]):
            tail["user"] = ""   # 畫面最後一則就是已寫完的那輪：這些是之後多出來的（例如續跑）
            tail["turn_idx"] = groups[-1]["turn_idx"]
        groups.append(tail)
    out = [g for g in groups if g["calls"] or g is groups[-1]][-TURN_SHOW:]
    for g in out:
        g["calls"] = list(reversed(g["calls"]))[:CALLS_PER_TURN]
    return list(reversed(out))


_seeded = False


ACTIVE_LOCK = threading.Lock()
ACTIVE_TABS: dict[str, dict] = {}   # conv_id → {"ts": float, "busy": bool, "cur": str, "title": str}


def _touch_active_tab(conv: str, busy: bool = False, cur: str = "", title: str = ""):
    if not (conv and re.fullmatch(r"[0-9a-zA-Z_-]+", conv)):
        return
    now_ts = time.time()
    with ACTIVE_LOCK:
        rec = ACTIVE_TABS.get(conv) or {}
        rec["ts"] = now_ts
        rec["busy"] = bool(busy)
        if cur:
            rec["cur"] = cur[:400]
        if title:
            rec["title"] = title[:80]
        ACTIVE_TABS[conv] = rec
        # 清掉超過 5 分鐘沒心跳的舊分頁
        for k in [k for k, v in ACTIVE_TABS.items() if now_ts - v.get("ts", 0) > 300]:
            ACTIVE_TABS.pop(k, None)


def _sole_busy_conv(window_sec: float = 20.0) -> str:
    now_ts = time.time()
    with ACTIVE_LOCK:
        busy = [c for c, v in ACTIVE_TABS.items() if v.get("busy") and now_ts - v.get("ts", 0) <= window_sec]
    return busy[0] if len(busy) == 1 else ""


def _bind_sid_to_conv(s: str, conv: str):
    if not (s and conv):
        return
    _load_conv_sids()
    cur = list(CONV_SIDS.get(conv, []))
    if s not in cur:
        cur.append(s)
        CONV_SIDS[conv] = sorted(cur)
        _save_conv_sids()


def _resolve_active_conv(s: str, hint_text: str = "") -> tuple[str, list[dict]]:
    """將未綁定的 sid（如 compact 或重啟後重叫 start 寫摘要）歸隊到正確分頁。
    回傳 (conv_id, candidates)；若有多頁同時在跑且無法唯一判定，conv_id 為空並回傳候選清單供模型選擇。"""
    cid = sid_to_conv(s)
    if cid:
        return cid, []
    now_ts = time.time()
    with ACTIVE_LOCK:
        recent = [(c, dict(v)) for c, v in ACTIVE_TABS.items() if now_ts - v.get("ts", 0) <= 25.0]
    busy = [(c, v) for c, v in recent if v.get("busy")]
    pool = busy or recent
    # 1. 先拿 hint_text 比對各活躍分頁的 cur 與歷史 turns
    nh = _norm_text(hint_text)
    if nh and pool:
        hits = []
        for c, v in pool:
            cands = conv_first_candidates(c, v.get("cur", ""))
            if any(first_match(nh, u) for u in cands):
                hits.append(c)
        if len(hits) == 1:
            _bind_sid_to_conv(s, hits[0])
            return hits[0], []
    # 2. 若此刻剛好只有 1 個正在生成的分頁，直接自動歸隊
    if len(busy) == 1:
        _bind_sid_to_conv(s, busy[0][0])
        return busy[0][0], []
    # 3. 無法唯一判定：整理候選分頁（含原本綁定的 session 代碼）給呼叫端
    _load_conv_sids()
    cands_out = []
    for c, v in pool:
        cands_out.append({
            "conv_id": c,
            "title": v.get("title") or (v.get("cur") or "")[:36] or c,
            "busy": bool(v.get("busy")),
            "sids": CONV_SIDS.get(c, []),
        })
    return "", cands_out


def sid_to_conv(s: str) -> str:
    """從持久綁定反查某個 sid 屬於哪個 conv_id（多對話隔離用）"""
    if not s:
        return ""
    _load_conv_sids()
    for c, sids in CONV_SIDS.items():
        if s in sids:
            return c
    return ""


def mine_sids(conv, first):
    """這個分頁屬於哪幾場：先讀持久綁定，再拿畫面＋擷取檔所有候選比對 START_FIRST，命中就寫回綁定檔。
    強制一個 sid 最多只屬於一個 conv_id，避免多對話互混；不因長對話虛擬捲動缺第一句而撤銷既有綁定。"""
    _load_conv_sids()
    changed = False
    sids = set(CONV_SIDS.get(conv, [])) if conv else set()
    cands = conv_first_candidates(conv, first)
    other_owner: dict[str, str] = {}
    for oc, osids in CONV_SIDS.items():
        if oc != conv:
            for os_ in osids:
                other_owner[os_] = oc
    if cands:
        for s, fm in list(START_FIRST.items()):
            if not any(first_match(fm, c) for c in cands):
                continue
            oc = other_owner.get(s)
            if oc:
                oc_cands = conv_first_candidates(oc)
                if oc_cands and not any(first_match(fm, c) for c in oc_cands):
                    CONV_SIDS[oc] = [x for x in CONV_SIDS.get(oc, []) if x != s]
                    if not CONV_SIDS[oc]:
                        CONV_SIDS.pop(oc, None)
                    changed = True
                else:
                    continue
            sids.add(s)
    if conv:
        old = CONV_SIDS.get(conv, [])
        merged = sorted(sids)
        if merged != old:
            if merged:
                CONV_SIDS[conv] = merged
            else:
                CONV_SIDS.pop(conv, None)
            changed = True
    if changed:
        _save_conv_sids()
    return sids


def live_info(conv="", first="", cur=""):
    global _seeded
    if not _seeded:
        seed_recent()
        _seeded = True
    t = time.time()
    target = conv_first(conv, first)
    mine = mine_sids(conv, first)
    with LIVE_LOCK:
        live = [{"tool": r["tool"], "brief": r["brief"], "desc": r["desc"], "sid": r["sid"], "at": r["t0"], "sec": int(t - r["t0"])}
                for r in LIVE.values()]
        recent = list(reversed(RECENT))
        tool_calls = sum(SID_STATS.get(s, {}).get("calls", 0) for s in mine)
        tool_tokens = int(sum(SID_STATS.get(s, {}).get("tokens", 0.0) for s in mine))
        start_tokens = int(sum(SID_STATS.get(s, {}).get("start_tokens", 0.0) for s in mine))
    try:
        req_age = int(t - os.path.getmtime(LOGS / "proxy.log"))   # proxy 收到請求、回完都會寫一行
    except OSError:
        req_age = None
    js = [dict(j.info(), sid=getattr(j, "sid", "")) for j in jobs.running_jobs()]
    other = 0
    if not conv and not target:   # 新開的空白對話：還沒有自己的工具，別把其他分頁的列出來（11-30 他看到舊的以為是這場的）
        return {"live": [], "recent": [], "turns": [], "req_age": req_age, "jobs": [], "scope": "new", "other_live": len(live),
                "ctx": {"tool_tokens": 0, "start_tokens": 0, "tool_calls": 0, "turns_tokens": 0, "turns_count": 0, "limit": 512_000},
                "connector_name": CONNECTOR_NAME}
    if mine:   # 對到這個分頁的開場：只給它自己的；對不到（還沒叫 start、或 Gemini 改寫了第一句）就全給、標 all
        other = sum(1 for r in live if r["sid"] not in mine)
        live = [r for r in live if r["sid"] in mine]
        recent = [r for r in recent if r["sid"] in mine]
        if len(recent) < tool_calls:
            hist = hist_calls_for_sids(mine, tool_calls)
            if len(hist) > len(recent):
                recent = hist
        js = [j for j in js if j["sid"] in mine]
    live = sorted(live, key=lambda r: -r["sec"])
    all_turns = conv_turns(conv)
    ctx = {
        "tool_tokens": tool_tokens,
        "start_tokens": start_tokens,
        "tool_calls": tool_calls,
        "turns_tokens": conv_turns_tokens(conv),
        "turns_count": len(all_turns),
        "limit": 512_000,
    }
    return {"live": live, "recent": recent[:RECENT_SHOW], "req_age": req_age,
            "turns": group_turns(conv, cur, [dict(r, running=True) for r in live], recent) if mine else [],
            "jobs": js, "scope": "conv" if mine else "all", "other_live": other, "ctx": ctx,
            "connector_name": CONNECTOR_NAME}


RO = ToolAnnotations(readOnlyHint=True)
RW = ToolAnnotations(readOnlyHint=False, destructiveHint=False)
RX = ToolAnnotations(readOnlyHint=False, destructiveHint=True)


# 可於 config.json 的 skip_skills 排除不適用於網頁端的 skill 目錄名
SKIP_SKILLS = set(CFG.get("skip_skills") or [])
SKILL_DESC_MAX = 120


def _resolve_opt_path(val: str) -> Path | None:
    if not val:
        return None
    p = Path(os.path.expanduser(val))
    return p if p.is_absolute() else (HERE / p)


WEB_RULES_FILE = _resolve_opt_path(CFG.get("web_rules_file") or "prompts/web_rules.example.md")
GLOBAL_RULES_FILE = _resolve_opt_path(CFG.get("global_rules_file") or "")
SKILLS_DIR = _resolve_opt_path(CFG.get("skills_dir") or "")


def claude_md_for_web() -> str:
    """[Extension Point] 讀取使用者自訂的全域規則檔（如 CLAUDE.md / AGENTS.md）；未設定時回傳空字串。"""
    if not GLOBAL_RULES_FILE or not GLOBAL_RULES_FILE.exists():
        return ""
    try:
        return GLOBAL_RULES_FILE.read_text(encoding="utf-8")
    except OSError:
        return ""


def _parse_skill_frontmatter(text: str) -> dict[str, str]:
    """解析 SKILL.md 開頭 YAML frontmatter，支援單行與 > / >- / | / |- 多行欄位。"""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    fm_lines: list[str] = []
    for line in lines[1:]:
        if line.strip() == "---":
            break
        fm_lines.append(line)
    meta: dict[str, str] = {}
    i = 0
    while i < len(fm_lines):
        m = re.match(r"^(name|description|disable-model-invocation):\s*(.*)$", fm_lines[i])
        if not m:
            i += 1
            continue
        key, val = m.group(1), m.group(2).strip()
        if val in (">", ">-", "|", "|-"):
            acc: list[str] = []
            i += 1
            while i < len(fm_lines):
                nxt = fm_lines[i]
                if not nxt.strip():
                    i += 1
                    continue
                if nxt[0] in (" ", "\t"):
                    acc.append(nxt.strip())
                    i += 1
                else:
                    break
            meta[key] = " ".join(acc)
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        meta[key] = val
        i += 1
    return meta


def skills_index() -> str:
    """[Extension Point] 掃描 skills_dir 底下的 */SKILL.md，列出給網頁端模型按需 read_file。"""
    if not SKILLS_DIR or not SKILLS_DIR.exists():
        return ""
    rows = []
    for p in sorted(SKILLS_DIR.glob("*/SKILL.md")):
        if p.parent.name.startswith(".") or p.parent.name in SKIP_SKILLS:
            continue
        meta = _parse_skill_frontmatter(p.read_text(encoding="utf-8"))
        if not meta.get("description"):
            continue
        desc = meta["description"].strip()
        desc = desc if len(desc) <= SKILL_DESC_MAX else desc[:SKILL_DESC_MAX] + "…"
        manual = "（手動呼叫 /%s 才用）" % meta.get("name", p.parent.name) if meta.get("disable-model-invocation", "").strip() == "true" else ""
        rows.append(f"- {meta.get('name', p.parent.name)}{manual}：{desc}  \n  `{p}`")
    if not rows:
        return ""
    return ("# Skill 清單（碰到符合的情境時請先 read_file 對應的 SKILL.md）\n"
            + "\n".join(rows))


# ---------- [Extension Point] 可選記憶與開場按鈕介面（未在 config.json 設定路徑時自動略過） ----------
TOPICS = _resolve_opt_path(CFG.get("topics_file") or "")
ROUTING = _resolve_opt_path(CFG.get("routing_file") or "")
PROJECTS = _resolve_opt_path(CFG.get("projects_memory_dir") or "")
INJECT_MAX = 35_000
ATTACH_MAX = 15_000
DELIVERED = {}         # sid → 這場已經給過全文的檔（normcase 路徑）
PENDING = {"tags": [], "at": 0.0}
_projmap = {"mtime": 0.0, "rows": []}


def topic_groups():
    if not TOPICS or not TOPICS.exists():
        return []
    try:
        return json.loads(TOPICS.read_text(encoding="utf-8"))["groups"]
    except Exception:
        return []


def topic_items(tags):
    groups = topic_groups()
    by = {i["tag"]: i for g in groups for i in g["items"]}
    for g in groups:
        for i in g["items"]:
            for a in i.get("aliases") or []:
                by.setdefault(a, i)
    return list({by[t]["tag"]: by[t] for t in tags if t in by}.values())


def opening_tags(first_message):
    tags = [t.strip() for t in re.findall(r"〔([^〕]{1,24})〕", (first_message or "")[:400])]
    with _lock:
        if not tags and PENDING["tags"] and time.time() - PENDING["at"] < 900:
            tags = list(PENDING["tags"])
        PENDING.update(tags=[], at=0.0)
    return tags


def deliver(s, paths, budget):
    """把檔案全文串起來給模型，這場給過的不重給；超過預算的只留一行提示自行分段讀"""
    got, parts, used = DELIVERED.setdefault(s, set()), [], 0
    for p in paths:
        k = os.path.normcase(norm(p))
        if k in got:
            continue
        try:
            t = Path(p).read_text(encoding="utf-8")
        except OSError:
            continue
        if used + len(t) > budget:
            parts.append(f"\n\n（`{p}` 超過預算未附，需要時請用 read_file 分段讀）")
            continue
        got.add(k)
        used += len(t)
        parts.append(f"\n\n## `{p}`\n{t}")
    return "".join(parts)


def opening_block(s, first_message):
    items = topic_items(opening_tags(first_message))
    if not items:
        return ""
    note = next((i for i in items if i.get("note")), None)
    if note:
        return f"\n\n# 開場：使用者按了「{note['label']}」\n{note['note']}\n"
    reads = list(dict.fromkeys(p for i in items for p in i.get("read") or []))
    areas = list(dict.fromkeys(i["area"] for i in items if i.get("area")))
    return (f"\n\n# 開場專案：{'、'.join(i['label'] for i in items)}\n"
            f"使用者已透過開場按鈕指定專案：{items[0].get('project', '')}"
            + (f"（分區：{'、'.join(areas)}）" if areas else "") + "。\n"
            "以下已附上該讀的記憶索引全文，請直接照內容進行，不需重複 read_file："
            + deliver(s, reads, INJECT_MAX))


def project_rows():
    """總表的專案列 → [(資料夾 normcase, 代號)]；總表改了才重讀"""
    if not ROUTING or not ROUTING.exists():
        return []
    try:
        m = ROUTING.stat().st_mtime
    except OSError:
        return []
    if m != _projmap["mtime"]:
        rows = re.findall(r"(?m)^\|[^|\n]+\|\s*`([A-Za-z]:\\[^`]+)`[^|\n]*\|\s*`([^`]+)`\s*\|", ROUTING.read_text(encoding="utf-8"))
        _projmap.update(mtime=m, rows=[(os.path.normcase(p.rstrip("\\")), c) for p, c in rows])
    return _projmap["rows"]


def project_code(path):
    if not PROJECTS:
        return None
    p = os.path.normcase(norm(path))
    mem = os.path.normcase(str(PROJECTS)) + os.sep
    if p.startswith(mem):   # 直接碰記憶目錄
        return p[len(mem):].split(os.sep)[0] or None
    best = None
    for root, code in project_rows():
        if (p == root or p.startswith(root + os.sep)) and (not best or len(root) > len(best[0])):
            best = (root, code)
    return best[1] if best else None


def auto_attach(s, tin):
    if not PROJECTS or not PROJECTS.exists():
        return ""
    out = []
    for key in ("file_path", "path", "cwd"):
        v = tin.get(key)
        if not v or os.path.normcase(norm(v)) == os.path.normcase(DEFAULT_CWD):
            continue
        code = project_code(v)
        if not code:
            continue
        mem = PROJECTS / code / "memory" / "MEMORY.md"
        k = os.path.normcase(str(mem))
        got = DELIVERED.setdefault(s, set())
        if os.path.normcase(norm(v)) == k:
            got.add(k)
            continue
        if k in got or not mem.exists():
            continue
        text = deliver(s, [str(mem)], ATTACH_MAX)
        if text:
            out.append(f"【自動附上：你碰到了 {code} 專案的檔，這是它的記憶索引（這場只附一次）。照它讀相關記憶檔再往下做】" + text)
    return "\n\n".join(out)


# ---------- 可選：記憶索引掃描與「改前必讀」守門（未設定 projects_memory_dir 時自動跳過） ----------
MEM_SCAN_SEC = 60
_memidx = {"at": 0.0, "files": [], "areas": []}
GATED = set()
CMD_NORM = lambda c: (c or "").replace("/", "\\").lower()


def mem_index():
    if not PROJECTS or not PROJECTS.exists():
        return {"at": time.time(), "files": [], "areas": []}
    if time.time() - _memidx["at"] < MEM_SCAN_SEC:
        return _memidx
    files, areas = [], []
    for p in PROJECTS.glob("*/memory/**/*.md"):
        try:
            t = p.read_text(encoding="utf-8")
        except OSError:
            continue
        code = p.relative_to(PROJECTS).parts[0]
        if p.name not in ("MEMORY.md", "INDEX.md"):
            files.append((code.lower(), sp, t))
            continue
        head = t.split("\n- [", 1)[0]
        must = [str(p.parent / m) for m in re.findall(r"(?m)^- \[[^\]]+\]\(([^)]+\.md)\)[^\n]*〔改前必讀〕", t)]
        vline = re.search(r"(?m)^驗證：(.*)$", t)
        verify = [CMD_NORM(v) for v in re.findall(r"`([^`]+)`", vline.group(1))] if vline else []
        if not (must or verify):
            continue
        for r in re.findall(r"`([A-Za-z]:\\[^`]+?)\\?`", head):
            if os.path.isdir(r):
                areas.append({"root": os.path.normcase(r), "name": p.parent.name, "index": sp, "must": must, "verify": verify})
    _memidx.update(at=time.time(), files=files, areas=areas)
    return _memidx


def area_of(path):
    p = os.path.normcase(norm(path))
    hit = [a for a in mem_index()["areas"] if p == a["root"] or p.startswith(a["root"] + os.sep)]
    return max(hit, key=lambda a: len(a["root"])) if hit else None


def related_mem(path):
    """同專案記憶裡提到這個檔名的記憶檔；名字太通用（超過 3 份提到）就要「資料夾\\檔名」一起出現，還是太多就不附"""
    if not PROJECTS:
        return []
    p = norm(path)
    code = project_code(p)
    b = os.path.basename(p)
    if not code or not os.path.splitext(b)[1] or os.path.normcase(p).startswith(os.path.normcase(str(PROJECTS))):
        return []
    root = next((r for r, c in project_rows() if c == code), "")
    rel = os.path.normcase(p)[len(root):].strip("\\").split("\\")[:-1] if root else []
    marks = [n for n in rel if "-" in n or "_" in n or len(n) >= 8]
    hit = [(sp, t) for c, sp, t in mem_index()["files"]
           if b in t and (c == code.lower() or any(m in t.lower() for m in marks))]
    if len(hit) > 3:
        par = os.path.basename(os.path.dirname(p))
        hit = [(sp, t) for sp, t in hit if f"{par}\\{b}" in t or f"{par}/{b}" in t]
    return [sp for sp, _ in hit] if len(hit) <= 3 else []


def must_gate(s, tool, tin):
    """這場第一次改某區、那區的〔改前必讀〕還沒給過 → 退回這次寫入，附必讀全文（每場每區只擋一次）"""
    if tool not in ("edit_file", "write_file") or not tin.get("file_path"):
        return ""
    a = area_of(tin["file_path"])
    if not a or not a["must"] or (s, a["root"]) in GATED:
        return ""
    GATED.add((s, a["root"]))
    got = DELIVERED.setdefault(s, set())
    missing = [m for m in a["must"] if os.path.normcase(m) not in got]
    if not missing:
        return ""
    return (f"⛔ 這次 {tool} 先退回（這場這區只擋這一次）：你第一次改「{a['name']}」那區的檔，那區記憶標了改前必讀，全文在下面。"
            f"讀完照它的做法，再重送同一個 {tool}。"
            + (f"\n改完要照它跑驗證（{'、'.join(a['verify'])}），跑過才算做完。" if a["verify"] else "")
            + deliver(s, missing, INJECT_MAX))


def related_attach(s, tool, tin):
    if tool not in ("read_file", "edit_file", "write_file") or not tin.get("file_path"):
        return ""
    paths = related_mem(tin["file_path"])
    text = deliver(s, paths, ATTACH_MAX) if paths else ""
    return (f"【自動附上：記憶裡提到 {os.path.basename(tin['file_path'])} 的檔（踩過的坑與做法，這場只附一次）。動手前照它】" + text) if text else ""


@mcp.tool(annotations=RO)
@threaded
def start(first_message: str = "") -> str:
    """Call this first in every new chat. Returns the session code, web tool rules, and any configured global rules,
    project routing table, or skills index (pass the user's first message verbatim)."""
    s = sid(new=True)
    START_FIRST[s] = _norm_text(first_message)
    bound_cid, _ = _resolve_active_conv(s, first_message)
    rebind_note = f"（已自動對應分頁 {bound_cid}）" if bound_cid else ""
    opening = opening_block(s, first_message)
    parts = [
        f"# 這場的代碼：{s}{rebind_note}\n之後每次叫工具都帶 session=\"{s}\"（原樣照抄），並在 description 寫一句簡短白話："
        "這步做什麼、為什麼。使用者會在畫面浮動小視窗看到這兩個欄位。（整場對話只叫一次 start；中途壓縮或重啟連接器後沿用原代碼即可。）\n\n"
    ]
    if WEB_RULES_FILE and WEB_RULES_FILE.exists():
        parts.append("# 網頁端工具規則\n" + WEB_RULES_FILE.read_text(encoding="utf-8"))
    global_rules = claude_md_for_web()
    if global_rules:
        parts.append("\n\n# 全域規則\n" + global_rules)
    if ROUTING and ROUTING.exists():
        if opening:
            parts.append(f"\n\n# 專案總表\n這場的專案已由開場按鈕指定（見最後一段）；需要其他專案時再 read_file `{ROUTING}`。\n")
        else:
            parts.append("\n\n# 專案總表\n" + ROUTING.read_text(encoding="utf-8"))
    sk = skills_index()
    if sk:
        parts.append("\n\n" + sk)
    if opening:
        parts.append(opening)
    out = "".join(parts)
    log_call({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "sid": s, "tool": "start",
              "args": {"first_message": first_message}, "out_len": len(out)})
    return out


@mcp.tool(annotations=RO)
@threaded
def read_file(file_path: str, offset: int = 0, limit: int = 0):   # 不宣告 -> str：有輸出格式時網頁 Gemini 只吃 structuredContent、圖片被丟掉（11-29 實測）
    """Read a text file with line numbers. offset = first line (1-based), limit = number of lines (default 400).
    For files over 200 lines or 20 KB, grep first and read only the needed range."""
    tin = {"file_path": file_path, "offset": offset, "limit": limit}
    if os.path.splitext(file_path)[1].lower() in IMAGE_EXT:
        return read_image(file_path, tin)

    def body():
        p = norm(file_path)
        lines = Path(p).read_text(encoding="utf-8", errors="replace").splitlines()
        a = max(offset, 1) - 1
        b = a + (limit or READ_DEFAULT)
        sel = lines[a:b]
        text = "\n".join(f"{i:6}\t{l if len(l) <= 2000 else l[:2000] + '…（這行太長，截斷）'}"
                         for i, l in enumerate(sel, start=a + 1))
        if b < len(lines):
            text += f"\n…（共 {len(lines)} 行，這次讀到第 {b} 行；要後面先 grep 找行號，再帶 offset／limit 讀那段）"
        return text or "（空檔）", []
    return call("read_file", tin, body)


# 12-05 實測：一般聊天與任務模式皆會把 MCP ImageContent 丟掉；但任務模式自帶遠端瀏覽器，可直接開啟公開圖片網址看圖。
# 因此 read_file 遇到圖片時，改將圖暫存為 32 碼一次性亂碼連結（15 分鐘／6 次即自動刪除），由 18792 獨立圖片伺服器透過 Tailscale Funnel /img 提供。
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
IMAGE_MAX = 8 * 1024 * 1024
IMAGE_SEND = False
IMAGE_TMP_URL = bool(CFG.get("enable_image_tmp_url", True))
IMAGE_PORT = int(CFG.get("image_port") or 18792)
IMAGE_TTL = int(CFG.get("image_ttl_sec") or 300)
IMAGE_MAX_HITS = int(CFG.get("image_max_hits") or 6)
_PUB_HOST = str(CFG.get("public_host") or "your-machine.tailxxxxx.ts.net")
_PUB_PORT = int(CFG.get("public_port") or 10000)
IMAGE_PUBLIC_BASE = f"https://{_PUB_HOST}:{_PUB_PORT}/img"
TMP_IMG_DIR = LOGS / "tmp_img"
_TMP_IMG_LOCK = threading.Lock()
_MIME_EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif", "image/bmp": ".bmp"}


def _cleanup_tmp_images(now_ts: float | None = None):
    now_ts = now_ts or time.time()
    if not TMP_IMG_DIR.exists():
        return
    for meta in TMP_IMG_DIR.glob("*.json"):
        try:
            d = json.loads(meta.read_text(encoding="utf-8"))
            expired = float(d.get("exp", 0)) < now_ts or int(d.get("left", 0)) <= 0
            img_p = TMP_IMG_DIR / str(d.get("file", ""))
            if expired or not img_p.exists():
                meta.unlink(missing_ok=True)
                if img_p.is_file():
                    img_p.unlink(missing_ok=True)
        except Exception:
            meta.unlink(missing_ok=True)


def _stage_tmp_image(data: bytes, mime: str) -> str:
    ext = _MIME_EXT.get(mime, ".png")
    token = secrets.token_hex(16)
    fname = f"{token}{ext}"
    with _TMP_IMG_LOCK:
        TMP_IMG_DIR.mkdir(parents=True, exist_ok=True)
        _cleanup_tmp_images()
        (TMP_IMG_DIR / fname).write_bytes(data)
        meta = {"file": fname, "mime": mime, "exp": time.time() + IMAGE_TTL, "left": IMAGE_MAX_HITS}
        (TMP_IMG_DIR / f"{token}.json").write_text(json.dumps(meta), encoding="utf-8")
    return f"{IMAGE_PUBLIC_BASE}/{fname}"


def _image_mime(head: bytes) -> str:
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:2] == b"BM":
        return "image/bmp"
    return ""


def read_image(file_path, tin):
    import base64
    from mcp.types import CallToolResult, ImageContent, TextContent
    got = {}

    def body():
        p = norm(file_path)
        data = Path(p).read_bytes()
        mime = _image_mime(data[:16])
        if not mime:
            raise ValueError("副檔名是圖片，但檔頭認不出格式")
        if len(data) > IMAGE_MAX:
            raise ValueError(f"圖片 {len(data) // 1024} KB，超過 {IMAGE_MAX // 1024 // 1024} MB 上限")
        got.update(data=data, mime=mime)
        if IMAGE_TMP_URL and not IMAGE_SEND:
            url = _stage_tmp_image(data, mime)
            return (f"圖片 {os.path.basename(p)}（{len(data) // 1024} KB）暫時連結（{IMAGE_TTL // 60} 分鐘內有效）：\n"
                    f"{url}\n"
                    f"請直接用遠端瀏覽器開啟此連結檢視圖片內容。"), []
        if not IMAGE_SEND:
            return f"圖片 {os.path.basename(p)}（{mime}，{len(data) // 1024} KB），但 config.json 已停用臨時圖片連結，無法傳送圖片內容。", []
        return f"圖片 {os.path.basename(p)}（{mime}，{len(data) // 1024} KB），內容附在這則工具回傳裡。", []
    text = call("read_file", tin, body)
    if not got or not IMAGE_SEND:
        return text
    return CallToolResult(content=[TextContent(type="text", text=text),
                                   ImageContent(type="image", data=base64.b64encode(got["data"]).decode(), mimeType=got["mime"])])


@mcp.tool(annotations=RO)
@threaded
def grep(pattern: str, path: str = DEFAULT_CWD, glob: str = "", output_mode: str = "files_with_matches",
         context: int = 0, ignore_case: bool = False, multiline: bool = False, head_limit: int = 250) -> str:
    """Search file contents with ripgrep (regex). output_mode: files_with_matches | content | count.
    Use files_with_matches/count first on big ranges, then content with head_limit."""
    tin = {"pattern": pattern, "path": path, "glob": glob, "output_mode": output_mode}

    def body():
        args = [RG, "--no-config", "--color=never", "-e", pattern]
        if output_mode == "files_with_matches":
            args.append("-l")
        elif output_mode == "count":
            args.append("-c")
        else:
            args += ["-n"] + (["-C", str(context)] if context else [])
        if ignore_case:
            args.append("-i")
        if multiline:
            args += ["-U", "--multiline-dotall"]
        if glob:
            args += ["-g", glob]
        args.append(norm(path))
        r = subprocess.run(args, capture_output=True, timeout=60, creationflags=NOWIN, stdin=subprocess.DEVNULL)
        lines = r.stdout.decode("utf-8", "replace").splitlines()
        more = len(lines) - head_limit if head_limit and len(lines) > head_limit else 0
        lines = lines[:head_limit] if head_limit else lines
        lines = [l if len(l) <= 600 else l[:600] + "…" for l in lines]
        out = "\n".join(lines) or ("沒有符合的結果" + (f"（{r.stderr.decode('utf-8','replace')[:300]}）" if r.returncode > 1 else ""))
        if more:
            out += f"\n…（還有 {more} 筆，加 head_limit 或縮小範圍）"
        return out, []
    return call("grep", tin, body)


@mcp.tool(annotations=RO)
@threaded
def glob(pattern: str, path: str = DEFAULT_CWD, head_limit: int = 200) -> str:
    """Find files by glob pattern (e.g. **/*.py) under path, newest first."""
    tin = {"pattern": pattern, "path": path}

    def body():
        r = subprocess.run([RG, "--no-config", "--files", "-g", pattern, norm(path)],
                           capture_output=True, timeout=60, creationflags=NOWIN, stdin=subprocess.DEVNULL)
        files = r.stdout.decode("utf-8", "replace").splitlines()
        files.sort(key=lambda f: os.path.getmtime(f) if os.path.exists(f) else 0, reverse=True)
        out = "\n".join(files[:head_limit]) or "沒有符合的檔案"
        if len(files) > head_limit:
            out += f"\n…（共 {len(files)} 個，只列 {head_limit} 個）"
        return out, []
    return call("glob", tin, body)


@mcp.tool(annotations=RW)
@threaded
def edit_file(file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
    """Exact string replacement in a file. old_string must match exactly (including indentation) and be unique
    unless replace_all is true. Read the file first."""
    tin = {"file_path": file_path}

    def body():
        p = norm(file_path)
        with open(p, "r", encoding="utf-8", newline="") as fh:
            text = fh.read()
        old_s, new_s = old_string, new_string
        if "\r\n" in text and "\r\n" not in old_s:
            old_s = old_s.replace("\n", "\r\n")
            if "\r\n" not in new_s:
                new_s = new_s.replace("\n", "\r\n")
        n = text.count(old_s)
        if n == 0:
            raise ValueError("找不到 old_string（要跟檔案內容一字不差，含縮排）")
        if n > 1 and not replace_all:
            raise ValueError(f"old_string 出現 {n} 次，請多帶前後文讓它唯一，或設 replace_all=true")
        updated = text.replace(old_s, new_s) if replace_all else text.replace(old_s, new_s, 1)
        with open(p, "w", encoding="utf-8", newline="") as fh:
            fh.write(updated)
        return f"已改 {p}（{n if replace_all else 1} 處）", after_write(p)
    return call("edit_file", tin, body, writes={"file_path": norm(file_path), "old_string": old_string[:200]},
                claude_tool="Edit")


@mcp.tool(annotations=RW)
@threaded
def write_file(file_path: str, content: str) -> str:
    """Create or overwrite a UTF-8 text file. Prefer edit_file for partial changes."""
    tin = {"file_path": file_path, "chars": len(content)}

    def body():
        p = norm(file_path)
        Path(p).parent.mkdir(parents=True, exist_ok=True)
        Path(p).write_text(content, encoding="utf-8", newline="")
        return f"已寫入 {p}（{len(content)} 字）", after_write(p)
    return call("write_file", tin, body, writes={"file_path": norm(file_path), "content": ""}, claude_tool="Write")


@mcp.tool(annotations=RX)
@threaded
def delete_path(path: str) -> str:
    """Delete a file or folder by sending it to the Windows Recycle Bin (recoverable). Never delete with run_command."""
    tin = {"path": path}

    def body():
        p = norm(path)
        if not os.path.exists(p):
            raise FileNotFoundError(p)
        send2trash(p)
        return f"已丟進資源回收筒：{p}", after_write(p)
    return call("delete_path", tin, body, writes={"file_path": norm(path), "content": ""}, claude_tool="Write")


@mcp.tool(annotations=RX)
@threaded
def run_command(command: str, cwd: str = DEFAULT_CWD, timeout_sec: int = 600, background: bool = False) -> str:
    """Run a PowerShell 7 command (no window) inside its own Windows Job Object. Waits up to 50 seconds: if it finishes
    you get the output and exit code; if not, it KEEPS RUNNING in the background and you get a job id — then call
    job_status(job_id, wait_sec=50) to wait for it and see the log tail, or job_kill(job_id) to stop it.
    timeout_sec = max total run time of the whole job (default 600, max 7200); when reached, every process the job
    started is killed. background=true returns right away: use it for anything that may take over a minute.
    Limits per job (configured in config.json): memory cap (GPU allocations count), below-normal CPU priority, and
    concurrent job cap. Don't use Start-Process for background work (use background=true).
    Don't delete files here (use delete_path)."""
    tin = {"command": command, "cwd": cwd, "timeout_sec": timeout_sec, "background": background}

    def body():
        c = norm(cwd)
        # 檢查與啟動共用同一把鎖，避免多個對話同時拿到最後一個名額。
        with jobs.LOCK:
            busy = jobs.running_jobs()
            if len(busy) >= jobs.MAX_RUNNING:
                return ("⛔ 已經有 %d 件工作在跑（上限 %d）：\n%s\n先用 job_status 等它們跑完，或 job_kill 關掉不要的，再開新的。"
                        % (len(busy), jobs.MAX_RUNNING, "\n".join(j.summary() for j in busy))), []
            if not os.path.isdir(c):
                raise FileNotFoundError(f"工作資料夾不存在：{c}")
            job = jobs.launch(command, c, timeout_sec, JOB_LOGS / time.strftime("%Y-%m-%d"))
        tin["job"] = job.id
        job.sid = getattr(CUR, "sid", "")
        if not job.wait(1 if background else FG_WAIT):
            tail = job.tail(15, 3000)
            return (f"還在跑，已轉到背景：工作 {job.id}（最多跑 {job.limit} 秒，到了整組關掉）。\n"
                    f"用 job_status(\"{job.id}\", wait_sec=50) 等它並看輸出尾巴；不要了就 job_kill(\"{job.id}\")。"
                    f"不要叫他幫你跑或幫你關。\n完整輸出寫在 {job.log}"
                    + (f"\n\n目前輸出最後幾行：\n{tail}" if tail else "")), after_command(command, c)
        time.sleep(0.3)   # 讓監看執行緒把「箱子空了沒」更新上來
        job.tick()
        out = job.output()
        if len(out) > RUN_MAX:
            out = (out[:6_000] + f"\n…（輸出共 {len(out)} 字，中間省略 {len(out) - 7_500} 字。輸出太長會一直吃額度："
                   "讀檔用 read_file 帶 offset／limit、搜尋用 grep、列檔用 glob，或把輸出寫進檔案再分段讀）…\n"
                   + out[-1_500:])
        out = (out or "（沒有輸出）") + f"\n[exit {job.exit_code}]"
        if job.running():
            out += (f"\n（PowerShell 結束了，但它開的程式還在背景跑，算在工作 {job.id} 裡、上限照算；"
                    f"用 job_status(\"{job.id}\") 看，不要了 job_kill）")
        elif job.note or job.hit_memory_cap():
            out += "\n" + job.summary()
        return out, after_command(command, c)
    return call("run_command", tin, body, claude_tool="PowerShell")


@mcp.tool(annotations=RO)
@threaded
def job_status(job_id: str = "", wait_sec: int = 0, tail_lines: int = 40) -> str:
    """Check background jobs started by run_command. No job_id: list recent jobs. With job_id: state, run time,
    memory, exit code and the last tail_lines lines of its output. wait_sec (max 50) waits for the job to finish
    first — use it instead of calling job_status over and over."""
    tin = {"job_id": job_id, "wait_sec": wait_sec}

    def body():
        if not job_id:
            js = sorted(jobs.JOBS.values(), key=lambda j: (not j.running(), -j.started))[:15]
            return ("\n".join(j.summary() for j in js) or "這次連接器開著以來還沒有工作（重開連接器時，之前的工作都已經被關掉）"), []
        j = jobs.JOBS.get(job_id.strip())
        if not j:
            return f"找不到工作 {job_id}。連接器重開過的話，之前的工作都已經被關掉了；不帶 job_id 可以列出現有的。", []
        end = time.time() + max(0, min(int(wait_sec or 0), FG_WAIT))
        while j.running() and time.time() < end:
            time.sleep(0.5)
        tail = j.tail(max(1, min(int(tail_lines or 40), 200)))
        return (j.summary() + f"\n完整輸出：{j.log}（可用 read_file 分段讀）"
                + (f"\n\n輸出最後幾行：\n{tail}" if tail else "\n\n（還沒有輸出）")), []
    return call("job_status", tin, body)


@mcp.tool(annotations=RW)
@threaded
def job_kill(job_id: str) -> str:
    """Stop a job started by run_command: kills every process in that job (and nothing else). job_id="all" stops all."""
    tin = {"job_id": job_id}

    def body():
        if job_id.strip().lower() == "all":
            done = jobs.kill_all(note="Gemini 用 job_kill 關掉")
            if not done:
                return "沒有在跑的工作。", []
            return "\n".join(f"工作 {jid}：關掉 {len(v)} 個程式（{', '.join(n for n, _, _ in v)}）" for jid, v in done), []
        j = jobs.JOBS.get(job_id.strip())
        if not j:
            return f"找不到工作 {job_id}；不帶 job_id 叫 job_status 可以列出現有的。", []
        if not j.running():
            return "它已經結束了：" + j.summary(), []
        v = j.kill(note="Gemini 用 job_kill 關掉")
        return f"工作 {j.id} 關掉了：{len(v)} 個程式（{', '.join(n for n, _, _ in v)}）。", []
    return call("job_kill", tin, body)


# ---------- 定時／事件喚醒排程（多對話以 conv_id＋sid 隔離） ----------
WAKE_LOCK = threading.Lock()
WAKES_FILE = LOGS / "wakes.json"
WAKES: list[dict] = []
_wakes_loaded = False


def _load_wakes():
    global _wakes_loaded
    if _wakes_loaded:
        return
    _wakes_loaded = True
    try:
        if WAKES_FILE.exists():
            d = json.loads(WAKES_FILE.read_text(encoding="utf-8", errors="replace"))
            if isinstance(d, list):
                WAKES[:] = [x for x in d if isinstance(x, dict) and x.get("id")]
    except Exception:
        pass


def _save_wakes():
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        # 只保留未結束與近 24 小時內已結束的紀錄，避免檔案無限長大
        cutoff = time.time() - 86400
        kept = [w for w in WAKES if w.get("status") in ("pending", "dispatched") or (w.get("updated_at") or w.get("created_at") or 0) >= cutoff]
        WAKES[:] = kept[-200:]
        tmp = WAKES_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(WAKES, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, WAKES_FILE)
    except Exception:
        pass


def _parse_wake_at(at_str: str) -> float:
    from datetime import datetime, timedelta
    s = (at_str or "").strip()
    if not s:
        return 0.0
    now_dt = datetime.now()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(s, fmt).timestamp()
        except ValueError:
            pass
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            t = datetime.strptime(s, fmt)
            dt = now_dt.replace(hour=t.hour, minute=t.minute, second=t.second, microsecond=0)
            if dt <= now_dt:
                dt += timedelta(days=1)
            return dt.timestamp()
        except ValueError:
            pass
    return 0.0


def _wake_view(w: dict, now_ts: float) -> dict:
    rem = max(0, int((w.get("due_at") or 0) - now_ts)) if w.get("due_at") else None
    jid = w.get("job_id") or ""
    j_running = bool(jid and (j := jobs.JOBS.get(jid)) and j.running())
    return {
        "id": w["id"],
        "sid": w.get("sid", ""),
        "conv_id": w.get("conv_id", ""),
        "prompt": w.get("prompt", ""),
        "job_id": jid,
        "job_running": j_running,
        "due_at": w.get("due_at", 0),
        "rem_sec": rem,
        "repeat_sec": w.get("repeat_sec", 0),
        "runs": w.get("runs", 0),
        "max_runs": w.get("max_runs", 1),
        "mention": bool(w.get("mention", True)),
        "status": w.get("status", "pending"),
    }


def poll_wakes(conv: str, first: str = "") -> dict:
    """前端分頁輪詢：只回傳屬於這個 conv（或其綁定 sid）的喚醒排程，多對話互不串線。"""
    if not conv:
        return {"due": [], "pending": []}
    mine = mine_sids(conv, first)
    now_ts = time.time()
    due, pending = [], []
    changed = False
    with WAKE_LOCK:
        _load_wakes()
        for w in WAKES:
            st = w.get("status")
            if st not in ("pending", "dispatched"):
                continue
            wcid = w.get("conv_id") or ""
            wsid = w.get("sid") or ""
            # 歸屬判定：已鎖 conv_id 就只認該分頁；尚未鎖定則認 sid 歸屬並立刻鎖回 conv_id
            if wcid:
                if wcid != conv:
                    continue
            else:
                if not wsid or wsid not in mine:
                    continue
                w["conv_id"] = conv
                changed = True
            # 若上次派發超過 45 秒沒收到 ack（例如分頁重載），退回 pending 重試
            if st == "dispatched" and now_ts - (w.get("dispatched_at") or 0) > 45:
                w["status"] = "pending"
                w["dispatched_at"] = 0.0
                st = "pending"
                changed = True
            jid = w.get("job_id") or ""
            due_at = float(w.get("due_at") or 0)
            is_ready = False
            if jid:
                j = jobs.JOBS.get(jid)
                if not j or not j.running():
                    is_ready = True
                elif due_at > 0 and now_ts >= due_at:
                    is_ready = True
            elif due_at > 0 and now_ts >= due_at:
                is_ready = True
            if is_ready and st == "pending" and not due:
                w["status"] = "dispatched"
                w["dispatched_at"] = now_ts
                w["updated_at"] = now_ts
                changed = True
                due.append(_wake_view(w, now_ts))
            else:
                pending.append(_wake_view(w, now_ts))
        if changed:
            _save_wakes()
    return {"due": due, "pending": pending}


def ack_wake(wid: str, ok: bool, reason: str = "") -> dict:
    now_ts = time.time()
    with WAKE_LOCK:
        _load_wakes()
        for w in WAKES:
            if w.get("id") != wid:
                continue
            if ok:
                w["runs"] = int(w.get("runs") or 0) + 1
                rep = int(w.get("repeat_sec") or 0)
                max_r = int(w.get("max_runs") or 1)
                if rep >= 30 and w["runs"] < max_r and not w.get("job_id"):
                    w["status"] = "pending"
                    w["due_at"] = now_ts + rep
                    w["dispatched_at"] = 0.0
                else:
                    w["status"] = "done"
            else:
                # 暫緩重試（輸入框有字／正在生成中／額度煞車）：稍後再試
                w["status"] = "pending"
                w["dispatched_at"] = 0.0
                w["last_defer"] = reason[:60]
                if not w.get("job_id") and (w.get("due_at") or 0) <= now_ts:
                    w["due_at"] = now_ts + 10
            w["updated_at"] = now_ts
            _save_wakes()
            return {"ok": True, "status": w["status"], "runs": w.get("runs", 0)}
    return {"ok": False, "why": "not found"}


def cancel_wake_id(wid: str, conv: str = "", s: str = "") -> int:
    now_ts = time.time()
    n = 0
    with WAKE_LOCK:
        _load_wakes()
        for w in WAKES:
            if w.get("status") not in ("pending", "dispatched"):
                continue
            if wid == "all":
                if conv and w.get("conv_id") and w.get("conv_id") != conv:
                    continue
                if not conv and s and w.get("sid") != s:
                    continue
            elif w.get("id") != wid:
                continue
            w["status"] = "cancelled"
            w["updated_at"] = now_ts
            n += 1
        if n:
            _save_wakes()
    return n


def run_now_wake_id(wid: str) -> bool:
    now_ts = time.time()
    with WAKE_LOCK:
        _load_wakes()
        for w in WAKES:
            if w.get("id") == wid and w.get("status") in ("pending", "dispatched"):
                w["status"] = "pending"
                w["job_id"] = ""
                w["due_at"] = now_ts
                w["dispatched_at"] = 0.0
                w["updated_at"] = now_ts
                _save_wakes()
                return True
    return False


@mcp.tool(annotations=RW)
@threaded
def schedule_wake(delay_sec: int = 0, at: str = "", job_id: str = "", prompt: str = "",
                  repeat_sec: int = 0, max_runs: int = 1, mention: bool = True) -> str:
    """Schedule the browser tab for this conversation to automatically wake you up with `prompt` after you finish this turn.
    Triggers on: (1) `delay_sec` seconds from now, (2) `at` local time ("HH:MM" or "YYYY-MM-DD HH:MM"),
    (3) `job_id` finishing (optionally combined with `delay_sec` as a max deadline), or (4) `repeat_sec` (>=30) for periodic checks up to `max_runs`."""
    tin = {"delay_sec": delay_sec, "at": at, "job_id": job_id, "prompt": prompt[:200],
           "repeat_sec": repeat_sec, "max_runs": max_runs, "mention": mention}

    def body():
        now_ts = time.time()
        s = sid()
        cid, active_cands = _resolve_active_conv(s, prompt)
        if not cid and active_cands:
            opts = "\n".join(
                f"  - 分頁 {c['conv_id']}（{'生成中' if c['busy'] else '開啟中'}｜{c['title']}）：原代碼 {', '.join(c['sids']) or '尚未綁定'}"
                for c in active_cands[:6]
            )
            return (f"⛔ 場次代碼 {s} 尚未對應到任何分頁，且目前有多個分頁活躍，為避免排成不會觸發的孤兒喚醒已擋下。\n"
                    f"請改帶本場原本的 session 代碼重叫 schedule_wake：\n{opts}"), []
        jid = (job_id or "").strip()
        rep = int(repeat_sec or 0)
        if rep > 0 and rep < 30:
            return "⛔ repeat_sec 最短為 30 秒，避免過於頻繁送出訊息。", []
        dsec = int(delay_sec or 0)
        due_at = 0.0
        if at:
            due_at = _parse_wake_at(at)
            if not due_at:
                return f"⛔ 無法解析時間格式「{at}」，請用 HH:MM 或 YYYY-MM-DD HH:MM。", []
        elif dsec > 0:
            due_at = now_ts + dsec
        elif rep >= 30 and not jid:
            due_at = now_ts + rep
        if not jid and due_at <= 0:
            return "⛔ 請至少提供 delay_sec、at、job_id 或 repeat_sec 其中一項。", []
        if jid and jid not in jobs.JOBS:
            return f"⛔ 找不到背景工作 {jid}（可用 job_status 查現有編號）。", []
        msg = (prompt or "").strip()
        if not msg:
            msg = f"背景工作 {jid} 已結束，請用 job_status 查看結果並繼續。" if jid else "定時喚醒時間到了，請繼續先前約定的檢查或工作。"
        mr = max(1, min(int(max_runs or (10 if rep >= 30 else 1)), 50))
        wid = f"w-{time.strftime('%H%M%S')}-{secrets.token_hex(2)}"
        rec = {
            "id": wid,
            "sid": s,
            "conv_id": cid,
            "prompt": msg[:1000],
            "job_id": jid,
            "due_at": due_at,
            "repeat_sec": rep,
            "max_runs": mr,
            "runs": 0,
            "mention": bool(mention),
            "status": "pending",
            "dispatched_at": 0.0,
            "created_at": now_ts,
            "updated_at": now_ts,
        }
        with WAKE_LOCK:
            _load_wakes()
            WAKES.append(rec)
            _save_wakes()
        conds = []
        if jid:
            conds.append(f"背景工作 {jid} 結束")
        if due_at > 0:
            conds.append(f"時間到 {time.strftime('%H:%M:%S', time.localtime(due_at))}")
        if rep >= 30:
            conds.append(f"每 {rep} 秒重複（最多 {mr} 次）")
        bind_note = f"已鎖定分頁 {cid}" if cid else f"已綁定場次 {s}（分頁下次輪詢會自動鎖定）"
        return (f"已排定喚醒 {wid}（{bind_note}）\n"
                f"觸發條件：{' 或 '.join(conds)}\n"
                f"喚醒訊息：{msg[:160]}\n"
                f"（回答完結束這輪即可，時間到由篡改猴自動送出；使用者也可在小視窗取消或立刻執行）"), []
    return call("schedule_wake", tin, body)


@mcp.tool(annotations=RW)
@threaded
def cancel_wake(wake_id: str = "") -> str:
    """List or cancel scheduled wakes for this conversation. Empty wake_id lists active wakes; wake_id="all" cancels all for this conversation."""
    tin = {"wake_id": wake_id}

    def body():
        s = sid()
        cid = sid_to_conv(s)
        wid = (wake_id or "").strip()
        if not wid:
            now_ts = time.time()
            with WAKE_LOCK:
                _load_wakes()
                mine = [w for w in WAKES if w.get("status") in ("pending", "dispatched")
                        and ((cid and w.get("conv_id") == cid) or (not cid and w.get("sid") == s))]
            if not mine:
                return "這場對話目前沒有待執行的喚醒排程。", []
            lines = []
            for w in mine:
                v = _wake_view(w, now_ts)
                t_str = f"等 {v['job_id']}" if v["job_id"] else f"剩 {v['rem_sec']} 秒"
                lines.append(f"- {v['id']}｜{t_str}｜{v['prompt'][:60]}")
            return "\n".join(lines), []
        n = cancel_wake_id(wid, conv=cid, s=s)
        if not n:
            return f"找不到可取消的喚醒排程 {wid}。", []
        return f"已取消 {n} 筆喚醒排程。", []
    return call("cancel_wake", tin, body)


# ---------- 篡改猴送來的對話 ----------
def calls_since(since: str) -> dict:
    n, last = 0, ""
    days = sorted({since[:10], time.strftime("%Y-%m-%d")}) if since else [time.strftime("%Y-%m-%d")]
    for day in days:
        f = LOGS / "calls" / f"{day}.jsonl"
        if not f.exists():
            continue
        for ln in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                r = json.loads(ln)
            except Exception:
                continue
            ts = r.get("ts", "")
            if ts > since and r.get("tool") != "start":
                n += 1
                last = max(last, ts)
    return {"calls": n, "last": last}


CJK_RE = re.compile(r"[　-鿿가-힯＀-￯]")


def est_tokens(s: str) -> float:
    """o200k 粗估：中日韓字約 0.9 token、其他約 3.6 字一個 token（擴充的計數器用同一套 tokenizer 家族）"""
    cjk = len(CJK_RE.findall(s))
    return cjk * 0.9 + (len(s) - cjk) / 3.6


def _secs(s):
    try:
        return time.mktime(time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        return None


_LEAD_STRIP_RE = re.compile(r"^(?:[\s\ufeff]*(?:你說了|You said|@?" + re.escape(CONNECTOR_NAME) + r")[:：\s]*)+", re.I)


def _norm_text(s):
    # 剝掉畫面常見前綴（你說了、@連接器名稱），只留字母數字與中日韓字
    cleaned = _LEAD_STRIP_RE.sub("", s or "")
    return re.sub(r"[\W_]+", "", re.sub(r"\\[nrt]", "", cleaned))[:200]


def conv_tools(cid: str) -> dict:
    """一場網頁對話的工具往返量（可供外部 token 計數擴充查詢）。
    Google 存的對話資料不含工具參數與回傳，因此從本機呼叫紀錄推算。"""
    global _seeded
    if not _seeded:
        seed_recent()
        _seeded = True
    _load_conv_sids()
    has_turns = (TURNS / f"{cid}.json").exists()
    if not has_turns and cid not in CONV_SIDS:
        return {"found": False}
    starts, first = [], {}   # (回合開始秒數, 對話 id)；對話 id → 候選字清單
    for f in TURNS.glob("*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        turns = d.get("turns", [])
        said = [_norm_text(t.get("user")) for t in turns if t.get("user")]
        said = [x for x in said if x]
        if said:
            first[f.stem] = said
        for t in turns:   # 空白回合也收：多半是擷取沒抓到字的真回合
            a = _secs(t.get("seen") or "")
            if a is not None:
                starts.append((a, f.stem))
    starts.sort()
    recs = []
    for p in sorted(CALLS.glob("*.jsonl"))[-7:]:
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception:
            continue
        for ln in lines:
            try:
                r = json.loads(ln)
            except Exception:
                continue
            t = _secs(r.get("ts", ""))
            if t is not None:
                recs.append((t, r))
    sid_conv = {}
    for c, sids in CONV_SIDS.items():
        for s in sids:
            sid_conv[s] = c
    started_sids = set()
    for t, r in recs:
        if r.get("tool") == "start":
            s = r.get("sid")
            if s:
                started_sids.add(s)
            if s and s not in sid_conv:
                fm = _norm_text((r.get("args") or {}).get("first_message"))
                # 包含就算：第一則前面常帶 @連接器 的字樣
                hit = [c for c, cands in first.items() if any(first_match(fm, u) for u in cands)]
                if len(hit) == 1:
                    sid_conv[s] = hit[0]

    def owner(t, r):
        s = r.get("sid")
        if s in sid_conv:
            return sid_conv[s]
        if s in started_sids:
            return None   # 明確有自己的 start 開場卻對不到這場，不應依時間誤歸給其他並行對話
        best = None
        for a, c in starts:
            if a - 3 > t:
                break
            best = (a, c)
        return best[1] if best and t - best[0] < 2 * 3600 else None

    calls, chars, tokens, start_tokens = 0, 0, 0.0, 0.0
    for t, r in recs:
        if owner(t, r) != cid:
            continue
        args = json.dumps(r.get("args") or {}, ensure_ascii=False)
        out_n = r.get("out_len") or 0
        if r.get("tool") != "start":
            out_n = min(out_n, MAX_OUT + 200)   # 回給 Gemini 的有截斷
        out_n += r.get("attached") or 0
        sample = args + (r.get("result") or r.get("denied") or "")
        ratio = est_tokens(sample) / len(sample) if len(sample) > 200 else 0.6
        n = (len(args) + out_n) * ratio
        calls += 1
        chars += len(args) + out_n
        tokens += n
        if r.get("tool") == "start":
            start_tokens += n
    return {"found": True, "calls": calls, "chars": chars, "tokens": int(tokens), "start_tokens": int(start_tokens)}


def usage_file(acct, ext="json"):
    """依帳號分開記錄額度：主帳號（或未帶帳號）寫 usage.json／.jsonl，其他帳號寫 usage_<信箱雜湊>.json／.jsonl。"""
    import hashlib
    a = str(acct or "").strip().lower()
    try:
        primary = (LOGS / "usage_primary.txt").read_text(encoding="utf-8").strip().lower()
    except OSError:
        primary = ""
    if not a or a == primary or "@" not in a:
        return LOGS / f"usage.{ext}"
    return LOGS / f"usage_{hashlib.sha1(a.encode()).hexdigest()[:10]}.{ext}"


def usage_5h(acct="") -> dict:
    """擴充送來的額度檔裡找 5 小時那格（jSf9Qc 原始格式 [剩餘, 比例, 種類=1, …]，或已拆好的欄位）。"""
    f = usage_file(acct)
    if not f.exists():
        return {"pct": None, "age_min": None}
    age = (time.time() - f.stat().st_mtime) / 60
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return {"pct": None, "age_min": round(age, 1)}
    found = []

    def walk(x):
        if isinstance(x, list):
            if len(x) >= 3 and isinstance(x[1], (int, float)) and x[2] == 1 and 0 <= x[1] <= 1.5:
                found.append(float(x[1]) * 100)
            for y in x:
                walk(y)
        elif isinstance(x, dict):
            if x.get("kind") == 1:
                for kk in ("fraction", "fractionUsed", "used"):
                    if isinstance(x.get(kk), (int, float)) and x[kk] <= 1.5:
                        found.append(float(x[kk]) * 100)
            for k, v in x.items():
                kl = str(k).lower()
                if kl in ("five_hour", "fivehour", "current", "session", "hourly") and isinstance(v, dict):
                    for kk in ("utilization", "percent", "pct", "used_pct"):
                        if isinstance(v.get(kk), (int, float)):
                            found.append(float(v[kk]))
                    for kk in ("fraction", "used", "fractionUsed"):
                        if isinstance(v.get(kk), (int, float)) and v[kk] <= 1.5:
                            found.append(float(v[kk]) * 100)
                walk(v)

    walk(d)
    return {"pct": round(found[0], 1) if found else None, "age_min": round(age, 1)}


class Capture(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):
        try:
            with open(LOGS / "capture.log", "a", encoding="utf-8") as fh:
                fh.write(time.strftime("%Y-%m-%dT%H:%M:%S ") + (fmt % a) + f" origin={self.headers.get('Origin')}\n")
        except Exception:
            pass

    def _send(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _require_hub(self) -> bool:
        if self.headers.get("X-Hub") != "1":
            self._send(403, {"ok": False, "msg": "missing X-Hub header"})
            return False
        return True

    def do_GET(self):
        if not self._require_hub():
            return
        from urllib.parse import urlparse, parse_qs
        u = urlparse(self.path)
        if u.path == "/progress":
            # 自動續跑腳本問：since 之後網頁 Gemini 叫了幾次工具（start 不算），用來抓「原地空轉」
            since = (parse_qs(u.query).get("since") or [""])[0][:19]
            return self._send(200, {"ok": True, **calls_since(since)})
        if u.path == "/usage":
            return self._send(200, {"ok": True, **usage_5h((parse_qs(u.query).get("acct") or [""])[0])})
        if u.path == "/live":
            # 篡改猴小視窗每 2 秒問：正在跑的工具、最近幾筆、上次收到請求幾秒前、在跑的背景工作
            # conv＝分頁網址裡的對話 id、first＝畫面上第一則（新對話還沒擷取檔時用），對得到開場就只回這個分頁的
            q = parse_qs(u.query)
            cid = (q.get("conv") or [""])[0][:80]
            first = (q.get("first") or [""])[0][:400]
            cur = (q.get("cur") or [""])[0][:400]
            busy = (q.get("busy") or ["0"])[0] == "1"
            title = (q.get("title") or [""])[0][:80]
            _touch_active_tab(cid, busy=busy, cur=cur, title=title)
            return self._send(200, {"ok": True, **live_info(cid, first, cur)})
        if u.path == "/topics":
            # 小視窗新對話的開場按鈕（由 config.json 的 topics_file 提供）
            return self._send(200, {"ok": True, "groups": [
                {"name": g.get("name", ""), "exclusive": bool(g.get("exclusive")),
                 "items": [{"label": i["label"], "tag": i["tag"], "project": i.get("project", ""),
                            "aliases": i.get("aliases") or [], "note": bool(i.get("note"))}
                           for i in g.get("items", []) if isinstance(i, dict) and i.get("label") and i.get("tag")]}
                for g in topic_groups() if isinstance(g, dict)]})
        if u.path == "/jobs":
            # 自動續跑腳本用：since＝這輪開始時間（本機 YYYY-MM-DDTHH:MM:SS）只列之後開的；ids＝逗號分隔，查指定幾件
            q = parse_qs(u.query)
            since = (q.get("since") or [""])[0][:19]
            ids = [x for x in (q.get("ids") or [""])[0].split(",") if x]
            js = sorted(jobs.JOBS.values(), key=lambda j: (not j.running(), -j.started))
            if ids:
                js = [j for j in js if j.id in ids]
            elif since:
                js = [j for j in js if time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(j.started)) >= since]
            return self._send(200, {"ok": True, "running": len(jobs.running_jobs()),
                                    "jobs": [j.info() for j in js[:30]]})
        if u.path == "/conv":
            # token 計數擴充問：這場對話的工具往返量
            cid = (parse_qs(u.query).get("id") or [""])[0]
            if not re.fullmatch(r"[0-9a-f]{8,40}", cid):
                return self._send(400, {"ok": False, "error": "bad id"})
            return self._send(200, {"ok": True, **conv_tools(cid)})
        if u.path == "/wake":
            # 篡改猴分頁輪詢：只回屬於這個 conv 的到期與待命喚醒，同時更新活躍分頁心跳（含背景分頁）
            q = parse_qs(u.query)
            cid = re.sub(r"[^0-9a-zA-Z_-]", "", (q.get("conv") or [""])[0][:80])
            first = (q.get("first") or [""])[0][:400]
            busy = (q.get("busy") or ["0"])[0] == "1"
            title = (q.get("title") or [""])[0][:80]
            _touch_active_tab(cid, busy=busy, title=title)
            return self._send(200, {"ok": True, **poll_wakes(cid, first)})
        self._send(200, {"ok": True, "service": "web-gemini-capture"})

    def do_POST(self):
        if not self._require_hub():
            return
        if self.path == "/wake/ack":
            try:
                d = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8") or "{}")
            except Exception:
                return self._send(400, {"ok": False})
            return self._send(200, ack_wake(str(d.get("id") or ""), bool(d.get("ok")), str(d.get("reason") or "")))
        if self.path == "/wake/cancel":
            if self.headers.get("X-Hub") != "1":
                return self._send(403, {"ok": False, "msg": "缺 X-Hub 標頭"})
            try:
                d = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8") or "{}")
            except Exception:
                return self._send(400, {"ok": False})
            n = cancel_wake_id(str(d.get("id") or ""), conv=str(d.get("conv") or ""))
            return self._send(200, {"ok": True, "cancelled": n})
        if self.path == "/wake/run_now":
            if self.headers.get("X-Hub") != "1":
                return self._send(403, {"ok": False, "msg": "缺 X-Hub 標頭"})
            try:
                d = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8") or "{}")
            except Exception:
                return self._send(400, {"ok": False})
            ok = run_now_wake_id(str(d.get("id") or ""))
            return self._send(200, {"ok": ok})
        if self.path == "/jobs/kill_all":
            # 手動停掉全部執行中的工作箱。需帶 X-Hub 標頭避免一般網頁誤觸
            if self.headers.get("X-Hub") != "1":
                return self._send(403, {"ok": False, "msg": "缺 X-Hub 標頭"})
            done = jobs.kill_all(note="手動觸發全部終止")
            n = sum(len(v) for _, v in done)
            msg = f"關掉 {len(done)} 件 Gemini 開的工作（{n} 個程式）" if done else "沒有 Gemini 開的工作在跑"
            try:
                JOB_LOGS.mkdir(parents=True, exist_ok=True)
                with (JOB_LOGS / "hub_kill.log").open("a", encoding="utf-8") as fh:
                    fh.write(time.strftime("%Y-%m-%dT%H:%M:%S ") + msg + "\n")
            except OSError:
                pass
            return self._send(200, {"ok": True, "msg": msg})
        if self.path.startswith("/jobs/kill?"):
            # 小視窗的「停掉」：關一件。同樣要 X-Hub（篡改猴的 GM_xmlhttpRequest 帶得了，一般網頁帶不了）
            from urllib.parse import urlparse, parse_qs
            if self.headers.get("X-Hub") != "1":
                return self._send(403, {"ok": False, "msg": "缺 X-Hub 標頭"})
            jid = (parse_qs(urlparse(self.path).query).get("id") or [""])[0]
            j = jobs.JOBS.get(jid)
            if not j or not j.running():
                return self._send(200, {"ok": True, "msg": f"{jid} 沒在跑"})
            v = j.kill(note="他在網頁小視窗按「停掉」")
            return self._send(200, {"ok": True, "msg": f"關掉 {jid}（{len(v)} 個程式）"})
        if self.path == "/notify":
            try:
                d = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8") or "{}")
            except Exception:
                d = {}
            res = notify_user(
                title=str(d.get("title") or "")[:120],
                tab_hidden=bool(d.get("tab_hidden")),
                reason=str(d.get("reason") or "stop")[:40],
                force=bool(d.get("force")),
            )
            return self._send(200, {"ok": True, **res})
        if self.path == "/opening":
            # 小視窗按了開場按鈕：標籤先寄放，Gemini 的 first_message 沒照抄〔標籤〕時 start 一樣領得到（15 分鐘內）
            try:
                d = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8"))
                tags = [str(t)[:24] for t in (d.get("tags") or [])][:6]
            except Exception:
                return self._send(400, {"ok": False})
            with _lock:
                PENDING.update(tags=tags, at=time.time())
            return self._send(200, {"ok": True, "tags": tags})
        if self.path == "/usage" or self.path.startswith("/usage?"):
            try:
                from urllib.parse import urlparse, parse_qs
                d = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8"))
                if not isinstance(d, dict):   # 舊版擴充送 jSf9Qc 原始陣列
                    d = {"raw": d}
                d["_ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                acct = str(d.get("acct") or (parse_qs(urlparse(self.path).query).get("acct") or [""])[0])
                with open(usage_file(acct), "w", encoding="utf-8") as f:
                    json.dump(d, f, ensure_ascii=False)
                with open(usage_file(acct, "jsonl"), "a", encoding="utf-8") as f:
                    f.write(json.dumps(d, ensure_ascii=False) + "\n")
                return self._send(200, {"ok": True})
            except Exception as e:
                return self._send(500, {"ok": False, "why": repr(e)})
        if self.path != "/turns":
            return self._send(404, {"ok": False})
        try:
            d = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8"))
            cid = re.sub(r"[^0-9a-zA-Z_-]", "", d.get("conv_id") or "")
            if not cid:
                return self._send(400, {"ok": False, "why": "no conv_id"})
            TURNS.mkdir(parents=True, exist_ok=True)
            f = TURNS / f"{cid}.json"
            old = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {"conv_id": cid, "turns": []}
            prev = old.get("turns") or []
            turns = d.get("turns") or []
            now = time.strftime("%Y-%m-%dT%H:%M:%S")

            def _mk_turn(t, o):
                same = bool(o) and _norm_text(o.get("user")) == _norm_text(t.get("user"))
                return {
                    "user": t.get("user", ""),
                    "model": t.get("model", "") or (o.get("model", "") if same else ""),
                    "raw": t.get("raw", "") or (o.get("raw", "") if same else ""),
                    "seen": (o.get("seen") if same else None) or t.get("seen") or now,
                    "done": t.get("done") or (o.get("done") if same else None) or now,
                }

            if not prev:
                merged = [_mk_turn(t, {}) for t in turns]
            elif not turns:
                merged = prev
            elif _norm_text(prev[0].get("user")) == _norm_text(turns[0].get("user")):
                # 畫面從第一則完整載入：逐項合併，若尾部暫缺保留 prev 既有尾部
                merged = [_mk_turn(t, prev[i] if i < len(prev) else {}) for i, t in enumerate(turns)]
                if len(prev) > len(turns):
                    merged.extend(prev[len(turns):])
            else:
                # 長對話虛擬捲動只載入後半段：往回找 turns[0] 在 prev 的銜接點，保留前半段並更新／追加後半段
                t0 = _norm_text(turns[0].get("user"))
                anchor = -1
                if t0:
                    for k in range(len(prev) - 1, -1, -1):
                        if _norm_text(prev[k].get("user")) == t0:
                            anchor = k
                            break
                if anchor >= 0:
                    head = list(prev[:anchor])
                    tail_prev = prev[anchor:]
                    tail_merged = [_mk_turn(t, tail_prev[i] if i < len(tail_prev) else {}) for i, t in enumerate(turns)]
                    merged = head + tail_merged
                else:
                    # 找不到重疊點（跳段載入）：保留既有前段，只把還沒存過的新回合追加到尾端
                    seen_u = {_norm_text(p.get("user")) for p in prev[-max(len(turns) + 5, 10):] if _norm_text(p.get("user"))}
                    merged = list(prev)
                    for t in turns:
                        nu = _norm_text(t.get("user"))
                        if nu and nu in seen_u:
                            continue
                        merged.append(_mk_turn(t, {}))
                        if nu:
                            seen_u.add(nu)
            old.update(title=d.get("title") or old.get("title", ""), url=d.get("url", ""), model=d.get("model", ""),
                       updated=now, turns=merged)
            old.setdefault("created", now)
            tmp = f.with_suffix(".tmp")
            tmp.write_text(json.dumps(old, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, f)
            self._send(200, {"ok": True, "n": len(merged)})
        except Exception as e:
            self._send(500, {"ok": False, "why": repr(e)})


_NOTIFY_LOCK = threading.Lock()
_LAST_NOTIFY_AT = 0.0
NOTIFY_WAV = _resolve_opt_path(CFG.get("notify_wav") or "")


class _FLASHWINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("hwnd", ctypes.c_void_p),
        ("dwFlags", ctypes.c_uint),
        ("uCount", ctypes.c_uint),
        ("dwTimeout", ctypes.c_uint),
    ]


def _win_text(user32, hwnd) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def _win_class(user32, hwnd) -> str:
    buf = ctypes.create_unicode_buffer(128)
    user32.GetClassNameW(hwnd, buf, 128)
    return buf.value


def _find_chrome_windows(user32):
    wins = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def cb(hwnd, _):
        if user32.IsWindowVisible(hwnd) and _win_class(user32, hwnd) == "Chrome_WidgetWin_1":
            t = _win_text(user32, hwnd)
            if t:
                wins.append((hwnd, t))
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return wins


def notify_user(title: str = "", tab_hidden: bool = False, reason: str = "stop", force: bool = False) -> dict:
    """網頁 Gemini 停止輸出時：只在 Chrome 沒在前景或切到別的分頁時播提示音＋閃工作列。"""
    global _LAST_NOTIFY_AT
    now_ts = time.time()
    with _NOTIFY_LOCK:
        if not force and now_ts - _LAST_NOTIFY_AT < 3.0:
            return {"notified": False, "why": "cooldown"}

    user32 = ctypes.windll.user32
    fg = user32.GetForegroundWindow()
    fg_cls = _win_class(user32, fg) if fg else ""
    fg_title = _win_text(user32, fg) if fg else ""
    chrome_fg = fg_cls == "Chrome_WidgetWin_1" and ("Chrome" in fg_title or "Gemini" in fg_title)

    # 人正聚焦在這個 Gemini 分頁時不打擾
    if not force and not tab_hidden and chrome_fg:
        return {"notified": False, "why": "focused"}

    with _NOTIFY_LOCK:
        _LAST_NOTIFY_AT = now_ts

    # 1. 本機非同步提示音（不開黑視窗、不被瀏覽器靜音策略擋）
    sound_ok = False
    try:
        if NOTIFY_WAV and NOTIFY_WAV.exists():
            winsound.PlaySound(str(NOTIFY_WAV), winsound.SND_FILENAME | winsound.SND_ASYNC)
        else:
            winsound.PlaySound("SystemNotification", winsound.SND_ALIAS | winsound.SND_ASYNC)
        sound_ok = True
    except Exception:
        sound_ok = False

    # 2. Chrome 工作列圖示橘黃色閃爍
    flashed = []
    try:
        wins = _find_chrome_windows(user32)
        targets = [w for w in wins if "gemini" in w[1].lower()]
        if not targets:
            targets = [w for w in wins if "chrome" in w[1].lower()]
        FLASHW_TRAY = 0x00000002
        FLASHW_TIMERNOFG = 0x0000000C
        for hwnd, wt in targets[:3]:
            in_fg = bool(fg and hwnd == fg)
            # 不在前景：持續亮橘黃色直到點回 Chrome；在前景（人正看別的分頁）：閃 5 下提醒
            flags = FLASHW_TRAY if in_fg else (FLASHW_TRAY | FLASHW_TIMERNOFG)
            count = 5 if in_fg else 0
            info = _FLASHWINFO(ctypes.sizeof(_FLASHWINFO), hwnd, flags, count, 0)
            user32.FlashWindowEx(ctypes.byref(info))
            flashed.append(wt[:50])
    except Exception:
        pass

    return {"notified": True, "sound": sound_ok, "flashed": flashed, "reason": reason, "title": title}


class TmpImageHandler(BaseHTTPRequestHandler):
    """只提供一次性亂碼暫時圖片，與 18791 管理介面完全隔離，供 Tailscale Funnel /img 轉發。"""

    def log_message(self, fmt, *a):
        try:
            with open(LOGS / "tmp_img.log", "a", encoding="utf-8") as fh:
                fh.write(time.strftime("%Y-%m-%dT%H:%M:%S ") + (fmt % a) + "\n")
        except Exception:
            pass

    def _serve(self, head_only: bool = False):
        from urllib.parse import urlparse
        p = urlparse(self.path).path
        m = re.fullmatch(r"/(?:img/)?([0-9a-f]{32})\.(png|jpg|jpeg|webp|gif|bmp)", p)
        if not m:
            self.send_response(404)
            self.end_headers()
            return
        token, ext = m.group(1), m.group(2)
        with _TMP_IMG_LOCK:
            _cleanup_tmp_images()
            meta_p = TMP_IMG_DIR / f"{token}.json"
            img_p = TMP_IMG_DIR / f"{token}.{ext}"
            if not meta_p.exists() or not img_p.exists():
                self.send_response(404)
                self.end_headers()
                return
            try:
                meta = json.loads(meta_p.read_text(encoding="utf-8"))
                left = int(meta.get("left", 0))
                if float(meta.get("exp", 0)) < time.time() or left <= 0:
                    meta_p.unlink(missing_ok=True)
                    img_p.unlink(missing_ok=True)
                    self.send_response(404)
                    self.end_headers()
                    return
                data = img_p.read_bytes()
                mime = str(meta.get("mime") or "image/png")
                if not head_only:
                    left -= 1
                    if left <= 0:
                        meta_p.unlink(missing_ok=True)
                        img_p.unlink(missing_ok=True)
                    else:
                        meta["left"] = left
                        meta_p.write_text(json.dumps(meta), encoding="utf-8")
            except Exception:
                self.send_response(500)
                self.end_headers()
                return
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.end_headers()
        if not head_only:
            self.wfile.write(data)

    def do_GET(self):
        self._serve(head_only=False)

    def do_HEAD(self):
        self._serve(head_only=True)


def serve_tmp_images():
    try:
        ThreadingHTTPServer(("127.0.0.1", IMAGE_PORT), TmpImageHandler).serve_forever()
    except OSError:
        pass


def serve_capture():
    try:
        ThreadingHTTPServer(("127.0.0.1", CAPTURE_PORT), Capture).serve_forever()
    except OSError:
        pass   # 已經有別的實例在收


if __name__ == "__main__":
    threading.Thread(target=serve_capture, daemon=True).start()
    threading.Thread(target=serve_tmp_images, daemon=True).start()
    mcp.run()
