"""Web Gemini MCP Harness 啟動器。

用法：
  uv run launcher.py run     啟動 mcp-auth-proxy（本機認證代理）＋ harness.py，並開啟 Tailscale Funnel；
                             結束時自動關閉 Funnel。
  uv run launcher.py pw      將連接器登入密碼複製到剪貼簿（首次於 Gemini 網頁端連結時貼上）。
  uv run launcher.py newpw   重設一組新的隨機 40 碼登入密碼（存於 Windows 認證管理員，不落地）。

前置需求：
  1. 執行 uv sync 建立本機虛擬環境。
  2. 複製 config.example.json 為 config.json，填入你的 Tailscale Funnel 網域與設定。
  3. 下載 sigbit/mcp-auth-proxy 執行檔放至 bin/mcp-auth-proxy.exe。
  4. 已安裝並登入 Tailscale，且於後台啟用 Funnel（僅支援 443 / 8443 / 10000 埠）。
"""
import atexit
import json
import secrets
import signal
import string
import subprocess
import sys
import time
from pathlib import Path

import bcrypt
import keyring

HERE = Path(__file__).resolve().parent
CFG_PATH = HERE / "config.json"


def load_config() -> dict:
    p = CFG_PATH if CFG_PATH.exists() else HERE / "config.example.json"
    return json.loads(p.read_text(encoding="utf-8"))


CFG = load_config()
SERVICE, USER = "web-gemini-harness", "proxy"
HOST = CFG.get("public_host", "")
PORT_PUBLIC = int(CFG.get("public_port", 10000))
PORT_LOCAL = int(CFG.get("local_proxy_port", 18790))
PORT_IMG = int(CFG.get("image_port", 18792))
CONSENT_TITLE = CFG.get("consent_title", "Local Harness (Web Gemini MCP)")
NOWIN = 0x08000000
LOG = HERE / "logs" / "proxy.log"


def password(create: bool = True) -> str | None:
    pw = keyring.get_password(SERVICE, USER)
    if not pw and create:
        pw = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(40))
        keyring.set_password(SERVICE, USER, pw)
    return pw


def funnel(on: bool) -> tuple[int, str]:
    cmds = (
        [
            ["tailscale", "funnel", "--bg", f"--https={PORT_PUBLIC}", f"http://127.0.0.1:{PORT_LOCAL}"],
            ["tailscale", "funnel", "--bg", f"--https={PORT_PUBLIC}", "--set-path=/img", f"http://127.0.0.1:{PORT_IMG}"],
        ]
        if on
        else [
            ["tailscale", "funnel", f"--https={PORT_PUBLIC}", "--set-path=/img", "off"],
            ["tailscale", "funnel", f"--https={PORT_PUBLIC}", "off"],
        ]
    )
    msgs = []
    rc_last = 0
    for args in cmds:
        try:
            r = subprocess.run(args, capture_output=True, timeout=30, creationflags=NOWIN)
            rc_last = r.returncode
            out = (r.stdout + r.stderr).decode("utf-8", "replace").strip()
            if out:
                msgs.append(out)
        except subprocess.TimeoutExpired:
            return -1, "tailscale funnel 逾時（請確認已在 Tailscale 後台啟用 Funnel）"
    return rc_last, " | ".join(msgs)


def run():
    if not HOST or "tailxxxxx" in HOST:
        print("請先建立 config.json 並將 public_host 設為你的 Tailscale 網域（例如 xxx.tail12345.ts.net）。", file=sys.stderr)
        sys.exit(1)
    proxy_exe = HERE / "bin" / "mcp-auth-proxy.exe"
    if not proxy_exe.exists():
        print(f"找不到 {proxy_exe}，請從 https://github.com/sigbit/mcp-auth-proxy/releases 下載放置。", file=sys.stderr)
        sys.exit(1)

    LOG.parent.mkdir(parents=True, exist_ok=True)
    h = bcrypt.hashpw(password().encode(), bcrypt.gensalt()).decode()
    cmd = [
        str(proxy_exe),
        "--listen", f"127.0.0.1:{PORT_LOCAL}",
        "--external-url", f"https://{HOST}:{PORT_PUBLIC}",
        "--no-auto-tls",
        "--data-path", str(HERE / "data"),
        "--password-hash", h,
        "--consent-title", CONSENT_TITLE,
        "--", sys.executable, str(HERE / "harness.py"),
    ]
    logf = LOG.open("a", encoding="utf-8")
    logf.write(time.strftime("\n=== %Y-%m-%d %H:%M:%S 啟動\n"))
    logf.flush()
    proc = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT, creationflags=NOWIN, cwd=str(HERE))
    rc, msg = funnel(True)
    logf.write(f"funnel on rc={rc} {msg}\n")
    logf.flush()
    if rc != 0:
        print(f"⚠️ Tailscale Funnel 啟動失敗（rc={rc}）：{msg}\n   請確認已登入 Tailscale、於後台啟用 Funnel，且 public_port 為 443 / 8443 / 10000。", file=sys.stderr)
    else:
        print(f"已啟動 MCP Harness：https://{HOST}:{PORT_PUBLIC}/mcp")

    def stop(*_):
        rc2, msg2 = funnel(False)
        logf.write(f"funnel off rc={rc2} {msg2}\n")
        logf.flush()
        if proc.poll() is None:
            proc.terminate()

    atexit.register(stop)
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    signal.signal(signal.SIGINT, lambda *a: sys.exit(0))
    sys.exit(proc.wait())


def to_clipboard(text: str):
    cmd = "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; Set-Clipboard -Value ([Console]::In.ReadToEnd())"
    subprocess.run(["pwsh", "-NoProfile", "-Command", cmd], input=text.encode("utf-8"),
                   creationflags=NOWIN, timeout=20)


if __name__ == "__main__":
    what = sys.argv[1] if len(sys.argv) > 1 else "run"
    if what == "run":
        run()
    elif what == "pw":
        to_clipboard(password())
        print("密碼已複製到剪貼簿")
    elif what == "newpw":
        if password(create=False):
            keyring.delete_password(SERVICE, USER)
        password()
        print("已重設登入密碼（下次於 Gemini 重新登入連接器時生效）")
