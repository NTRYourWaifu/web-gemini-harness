"""網頁 Gemini 叫的指令一律放進「工作箱」（Windows Job Object）跑。

11-28 踩過：run_command 用 subprocess.run(timeout) 跑 pwsh，逾時只殺 pwsh，它底下的 python 照跑、還握著輸出管道，
包殼卡到 python 自己結束（標 120 秒的那次卡 30 分）；包殼又是同步工具，一卡整個連接器全卡。
若在工作管理員結束子進程，不會連帶把啟動器或其他服務一起關掉。

這裡的做法：
  - 每件工作一個工作箱：記憶體上限（整箱合計）、優先權調低、包殼結束時整箱一起關（KILL_ON_JOB_CLOSE）。
    逾時或 job_kill 用 TerminateJobObject，只關箱子裡它開的那幾支，不會誤殺別的。
  - pwsh 用 PROC_THREAD_ATTRIBUTE_PARENT_PROCESS 掛到 explorer 底下：工作管理員裡是獨立一列，結束它不會連帶關掉啟動器。
  - 輸出寫檔（runner.ps1 逐行寫 log），不走管道，所以不會再有「管道沒關、等不完」。
"""
import ctypes
import json
import os
import threading
import time
from ctypes import wintypes as wt
from pathlib import Path

import psutil

HERE = Path(__file__).resolve().parent
RUNNER = HERE / "runner.ps1"


def _load_job_cfg() -> dict:
    p = HERE / "config.json"
    if not p.exists():
        p = HERE / "config.example.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


_JCFG = _load_job_cfg()
# 每件工作（整箱合計）最多認可多少記憶體（GPU 配置也會計入）；另有整機可用實體記憶體下限 LOW_RAM_MB 防 OOM。
MEM_CAP_GB = int(_JCFG.get("job_mem_cap_gb") or 12)
LOW_RAM_MB = int(_JCFG.get("job_low_ram_mb") or 2048)    # 整台電腦可用實體記憶體連 3 秒低於此值，關掉吃最多的那件
MAX_RUNNING = int(_JCFG.get("job_max_running") or 6)     # 同時最多幾件工作在跑
LIMIT_MAX = 7200                                         # 單件最長逾時秒數

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
u32 = ctypes.WinDLL("user32", use_last_error=True)

ULONG_PTR = ctypes.c_size_t
SIZE_T = ctypes.c_size_t


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in ("Read", "Write", "Other", "ReadB", "WriteB", "OtherB")]


class BASIC_LIMIT(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", SIZE_T), ("MaximumWorkingSetSize", SIZE_T),
                ("ActiveProcessLimit", wt.DWORD), ("Affinity", ULONG_PTR), ("PriorityClass", wt.DWORD),
                ("SchedulingClass", wt.DWORD)]


class EXT_LIMIT(ctypes.Structure):
    _fields_ = [("Basic", BASIC_LIMIT), ("Io", IO_COUNTERS), ("ProcessMemoryLimit", SIZE_T),
                ("JobMemoryLimit", SIZE_T), ("PeakProcessMemoryUsed", SIZE_T), ("PeakJobMemoryUsed", SIZE_T)]


class BASIC_ACCOUNTING(ctypes.Structure):
    _fields_ = [("TotalUserTime", ctypes.c_longlong), ("TotalKernelTime", ctypes.c_longlong),
                ("ThisPeriodTotalUserTime", ctypes.c_longlong), ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
                ("TotalPageFaultCount", wt.DWORD), ("TotalProcesses", wt.DWORD), ("ActiveProcesses", wt.DWORD),
                ("TotalTerminatedProcesses", wt.DWORD)]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR), ("lpTitle", wt.LPWSTR),
                ("dwX", wt.DWORD), ("dwY", wt.DWORD), ("dwXSize", wt.DWORD), ("dwYSize", wt.DWORD),
                ("dwXCountChars", wt.DWORD), ("dwYCountChars", wt.DWORD), ("dwFillAttribute", wt.DWORD),
                ("dwFlags", wt.DWORD), ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD),
                ("lpReserved2", ctypes.c_void_p), ("hStdInput", wt.HANDLE), ("hStdOutput", wt.HANDLE),
                ("hStdError", wt.HANDLE)]


class STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [("StartupInfo", STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wt.HANDLE), ("hThread", wt.HANDLE), ("dwProcessId", wt.DWORD), ("dwThreadId", wt.DWORD)]


k32.CreateJobObjectW.restype = wt.HANDLE
k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
k32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
k32.QueryInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p]
k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
k32.TerminateJobObject.argtypes = [wt.HANDLE, wt.UINT]
k32.OpenProcess.restype = wt.HANDLE
k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
k32.CloseHandle.argtypes = [wt.HANDLE]
k32.ResumeThread.argtypes = [wt.HANDLE]
k32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
k32.WaitForSingleObject.restype = wt.DWORD
k32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
k32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
k32.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.POINTER(SIZE_T)]
k32.UpdateProcThreadAttribute.argtypes = [ctypes.c_void_p, wt.DWORD, ULONG_PTR, ctypes.c_void_p, SIZE_T,
                                          ctypes.c_void_p, ctypes.c_void_p]
k32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
k32.CreateProcessW.argtypes = [wt.LPCWSTR, wt.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wt.BOOL, wt.DWORD,
                               ctypes.c_void_p, wt.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(PROCESS_INFORMATION)]
u32.GetShellWindow.restype = wt.HWND
u32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]

JobObjectBasicAccountingInformation = 1
JobObjectBasicProcessIdList = 3
JobObjectExtendedLimitInformation = 9
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x200
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
CREATE_SUSPENDED = 0x4
CREATE_UNICODE_ENVIRONMENT = 0x400
BELOW_NORMAL_PRIORITY_CLASS = 0x4000
EXTENDED_STARTUPINFO_PRESENT = 0x80000
CREATE_NO_WINDOW = 0x08000000
PROC_THREAD_ATTRIBUTE_PARENT_PROCESS = 0x00020000
PROCESS_CREATE_PROCESS = 0x0080
STARTF_USESHOWWINDOW = 0x1
STILL_ACTIVE = 259
WAIT_OBJECT_0 = 0

PWSH = r"C:\Program Files\PowerShell\7\pwsh.exe"
if not os.path.exists(PWSH):
    import shutil
    PWSH = shutil.which("pwsh") or "pwsh"


def _check(ok, what):
    if not ok:
        raise OSError(ctypes.get_last_error(), f"{what} 失敗（Windows 錯誤碼 {ctypes.get_last_error()}）")
    return ok


def _new_job():
    h = _check(k32.CreateJobObjectW(None, None), "CreateJobObject")
    info = EXT_LIMIT()
    info.Basic.LimitFlags = JOB_OBJECT_LIMIT_JOB_MEMORY | JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    info.JobMemoryLimit = MEM_CAP_GB * 1024 ** 3
    _check(k32.SetInformationJobObject(h, JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)),
           "SetInformationJobObject")
    return h


def _shell_pid():
    pid = wt.DWORD(0)
    hwnd = u32.GetShellWindow()
    if hwnd:
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _env_block():
    env = dict(os.environ)
    env.update(PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8", GIT_TERMINAL_PROMPT="0")
    s = "".join(f"{k}={v}\0" for k, v in sorted(env.items(), key=lambda kv: kv[0].upper())) + "\0"
    return ctypes.create_unicode_buffer(s, len(s))


def _create(cmdline, cwd, reparent=True):
    """回 PROCESS_INFORMATION（暫停中）、是不是掛到 explorer 底下"""
    si = STARTUPINFOEXW()
    si.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
    si.StartupInfo.dwFlags = STARTF_USESHOWWINDOW
    si.StartupInfo.wShowWindow = 0
    flags = CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT | BELOW_NORMAL_PRIORITY_CLASS | CREATE_NO_WINDOW
    parent = None
    attr = None
    hparent = wt.HANDLE(0)
    try:
        if reparent:
            ppid = _shell_pid()
            hp = k32.OpenProcess(PROCESS_CREATE_PROCESS, False, ppid) if ppid else None
            if hp:
                hparent = wt.HANDLE(hp)
                size = SIZE_T(0)
                k32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
                attr = ctypes.create_string_buffer(size.value)
                _check(k32.InitializeProcThreadAttributeList(attr, 1, 0, ctypes.byref(size)), "InitializeProcThreadAttributeList")
                _check(k32.UpdateProcThreadAttribute(attr, 0, PROC_THREAD_ATTRIBUTE_PARENT_PROCESS, ctypes.byref(hparent),
                                                     ctypes.sizeof(hparent), None, None), "UpdateProcThreadAttribute")
                si.lpAttributeList = ctypes.cast(attr, ctypes.c_void_p)
                flags |= EXTENDED_STARTUPINFO_PRESENT
                parent = ppid
        pi = PROCESS_INFORMATION()
        buf = ctypes.create_unicode_buffer(cmdline)
        _check(k32.CreateProcessW(None, buf, None, None, False, flags, _env_block(), cwd, ctypes.byref(si),
                                  ctypes.byref(pi)), "CreateProcess")
        return pi, parent
    finally:
        if attr is not None:
            k32.DeleteProcThreadAttributeList(attr)
        if hparent.value:
            k32.CloseHandle(hparent)


class Job:
    def __init__(self, jid, command, cwd, limit, log, script):
        self.id, self.command, self.cwd, self.limit, self.log, self.script = jid, command, cwd, limit, log, script
        self.started = time.time()
        self.ended = None
        self.state = "running"        # running｜done｜timeout｜killed｜memory
        self.exit_code = None
        self.shell_done = False       # pwsh 本身結束了（它用 Start-Process 開的東西可能還在箱子裡）
        self.reparented = None
        self.hjob = None
        self.hproc = None
        self.pid = None
        self.note = ""

    # ---- 箱子裡的狀況 ----
    def pids(self):
        if not self.hjob:
            return []

        class LIST(ctypes.Structure):
            _fields_ = [("Assigned", wt.DWORD), ("InList", wt.DWORD), ("Ids", ULONG_PTR * 512)]
        lst = LIST()
        if not k32.QueryInformationJobObject(self.hjob, JobObjectBasicProcessIdList, ctypes.byref(lst),
                                             ctypes.sizeof(lst), None):
            return []
        return [int(lst.Ids[i]) for i in range(lst.InList)]

    def active(self):
        if not self.hjob:
            return 0
        acc = BASIC_ACCOUNTING()
        if not k32.QueryInformationJobObject(self.hjob, JobObjectBasicAccountingInformation, ctypes.byref(acc),
                                             ctypes.sizeof(acc), None):
            return 0
        return acc.ActiveProcesses

    def peak_mb(self):
        if not self.hjob:
            return getattr(self, "_peak", 0)
        info = EXT_LIMIT()
        if k32.QueryInformationJobObject(self.hjob, JobObjectExtendedLimitInformation, ctypes.byref(info),
                                         ctypes.sizeof(info), None):
            self._peak = int(info.PeakJobMemoryUsed / 1024 ** 2)
        return getattr(self, "_peak", 0)

    def procs(self):
        """[(名稱, PID, 記憶體 MB)]"""
        out = []
        for pid in self.pids():
            try:
                p = psutil.Process(pid)
                out.append((p.name(), pid, int(p.memory_info().private / 1024 ** 2)))
            except psutil.Error:
                pass
        return out

    def elapsed(self):
        return int((self.ended or time.time()) - self.started)

    def running(self):
        return self.state == "running"

    # ---- 收尾 ----
    def _poll_shell(self):
        if self.shell_done or not self.hproc:
            return
        if k32.WaitForSingleObject(self.hproc, 0) == WAIT_OBJECT_0:
            code = wt.DWORD(0)
            k32.GetExitCodeProcess(self.hproc, ctypes.byref(code))
            self.exit_code = int(code.value)
            self.shell_done = True

    def _finish(self, state, note=""):
        if not self.running():
            return
        self.state, self.ended = state, time.time()
        if note:
            self.note = note
        self.peak_mb()
        if self.hjob:
            k32.CloseHandle(self.hjob)
            self.hjob = None
        if self.hproc:
            k32.CloseHandle(self.hproc)
            self.hproc = None

    def kill(self, state="killed", note=""):
        """整箱關掉；回關掉的程式清單"""
        with LOCK:
            if not self.running():
                return []
            victims = self.procs()
            k32.TerminateJobObject(self.hjob, 1)
            for _ in range(50):   # 等箱子空
                if self.active() == 0:
                    break
                time.sleep(0.05)
            self._poll_shell()
            self._finish(state, note)
            return victims

    def tick(self):
        """監看執行緒每秒叫一次"""
        if not self.running():
            return
        self._poll_shell()
        if self.shell_done and self.active() == 0:
            with LOCK:
                self._finish("done")
            return
        if self.elapsed() > self.limit:
            n = len(self.procs())
            self.kill("timeout", f"跑超過 {self.limit} 秒，整箱關掉（{n} 個程式）")

    def wait(self, sec):
        """等 pwsh 結束或到時間；回 pwsh 結束了沒"""
        end = time.time() + sec
        while time.time() < end:
            self._poll_shell()
            if self.shell_done or not self.running():
                return True
            time.sleep(0.1)
        self._poll_shell()
        return self.shell_done or not self.running()

    def hit_memory_cap(self):
        return self.peak_mb() >= MEM_CAP_GB * 1024 * 0.97

    def tail(self, n=40, max_chars=6000):
        try:
            text = Path(self.log).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        lines = [l if len(l) <= 500 else l[:500] + "…" for l in text.splitlines()[-n:]]
        s = "\n".join(lines)
        return s[-max_chars:]

    def quiet_sec(self):
        """離最後一次有新輸出幾秒（log 檔修改時間；還沒輸出過就從開工算）"""
        try:
            last = max(os.path.getmtime(self.log), self.started)
        except OSError:
            last = self.started
        return int((self.ended or time.time()) - last)

    def info(self):
        procs = self.procs() if self.running() else []
        return {"id": self.id, "state": self.state, "running": self.running(),
                "started": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(self.started)),
                "elapsed": self.elapsed(), "limit": self.limit, "quiet_sec": self.quiet_sec(),
                "mem_mb": sum(m for _, _, m in procs), "exit_code": self.exit_code, "note": self.note,
                "summary": self.summary(), "tail": self.tail(8, 1200), "command": self.command[:300]}

    def output(self):
        try:
            return Path(self.log).read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return ""

    def summary(self):
        st = {"running": "跑著", "done": "跑完", "timeout": "逾時被關", "killed": "被關掉", "memory": "撞記憶體上限"}[self.state]
        if self.state == "running" and self.shell_done:
            st = "PowerShell 已結束、它開的程式還在跑"
        procs = self.procs() if self.running() else []
        mem = sum(m for _, _, m in procs)
        parts = [f"工作 {self.id}：{st}，跑了 {self.elapsed()} 秒（上限 {self.limit} 秒）"]
        if self.running():
            parts.append(f"箱子裡 {len(procs)} 個程式、目前吃 {mem} MB（上限 {MEM_CAP_GB * 1024} MB）")
        parts.append(f"記憶體高峰 {self.peak_mb()} MB")
        if self.exit_code is not None:
            parts.append(f"exit {self.exit_code}")
        if self.hit_memory_cap():
            parts.append(f"⚠ 曾撞到 {MEM_CAP_GB} GB 上限（多要的記憶體會配置失敗，程式多半報 MemoryError）")
        if self.note:
            parts.append(self.note)
        return "；".join(parts)


JOBS: dict[str, Job] = {}
LOCK = threading.RLock()
_monitor = None


def _low_ram_guard(state):
    """整台電腦快沒實體記憶體時，關掉 Gemini 開的工作裡吃最多的那件（分頁檔很大，不擋會一路換頁到整台卡死）"""
    run = running_jobs()
    if not run:
        state["low"] = 0
        return
    avail = psutil.virtual_memory().available // 1024 ** 2
    state["low"] = state["low"] + 1 if avail < LOW_RAM_MB else 0
    if state["low"] < 3:
        return
    sizes = [(sum(m for _, _, m in j.procs()), j) for j in run]
    mem, fat = max(sizes, key=lambda x: x[0])
    if mem > 512:
        fat.kill("killed", f"整台電腦可用記憶體剩 {avail} MB（低於 {LOW_RAM_MB}），這件吃 {mem} MB 最多，被關掉保住電腦")
    state["low"] = 0


def _watch():
    state = {"low": 0}
    while True:
        for j in list(JOBS.values()):
            try:
                j.tick()
            except Exception:
                pass
        try:
            _low_ram_guard(state)
        except Exception:
            pass
        time.sleep(1)


def _ensure_monitor():
    global _monitor
    if _monitor is None or not _monitor.is_alive():
        _monitor = threading.Thread(target=_watch, daemon=True)
        _monitor.start()


def running_jobs():
    return [j for j in JOBS.values() if j.running()]


def new_id():
    base = "j" + time.strftime("%H%M%S")
    jid, n = base, 1
    while jid in JOBS:
        n += 1
        jid = f"{base}-{n}"
    return jid


def launch(command: str, cwd: str, limit: int, log_dir: Path) -> Job:
    _ensure_monitor()
    limit = max(5, min(int(limit or 600), LIMIT_MAX))
    log_dir.mkdir(parents=True, exist_ok=True)
    with LOCK:
        jid = new_id()
        log = log_dir / f"{jid}.log"
        script = log_dir / f"{jid}.ps1"
        script.write_text(command, encoding="utf-8-sig")
        log.write_text("", encoding="utf-8")
        job = Job(jid, command, cwd, limit, str(log), str(script))
        JOBS[jid] = job
    cmdline = (f'"{PWSH}" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{RUNNER}" '
               f'-Script "{script}" -Log "{log}"')
    hjob = _new_job()
    try:
        try:
            pi, parent = _create(cmdline, cwd, reparent=True)
        except OSError:
            pi, parent = _create(cmdline, cwd, reparent=False)
        if not k32.AssignProcessToJobObject(hjob, pi.hProcess):
            err = ctypes.get_last_error()
            k32.TerminateProcess(pi.hProcess, 1)
            k32.CloseHandle(pi.hThread)
            k32.CloseHandle(pi.hProcess)
            raise OSError(err, f"放進工作箱失敗（Windows 錯誤碼 {err}）")
        k32.ResumeThread(pi.hThread)
        k32.CloseHandle(pi.hThread)
    except Exception:
        k32.CloseHandle(hjob)
        with LOCK:
            JOBS.pop(jid, None)
        raise
    job.hjob, job.hproc, job.pid, job.reparented = hjob, pi.hProcess, pi.dwProcessId, parent
    return job


def kill_all(state="killed", note=""):
    out = []
    for j in running_jobs():
        out.append((j.id, j.kill(state, note)))
    return out
