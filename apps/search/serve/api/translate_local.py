"""The translation server of a home install: llama.cpp's server, started by the engine itself when a search asks to
translate, and stopped again when no one has asked for a while. Public runs the same server as a service of its own
(SEARCH_TRANSLATE_URL); a home computer has no such service, so the engine starts one on demand from two files:

    SEARCH_TRANSLATE_BIN    llama-server(.exe), shipped in the program download (bundle/build.py)
    SEARCH_TRANSLATE_MODEL  Hy-MT2-1.8B-Q4_K_M.gguf, the `translate` add-on (install.ADDONS)

Either missing: translation is off, quietly. The server listens on 127.0.0.1 on a free port, with an API key made for each
start, so no web page and nothing on the LAN can use it. It never outlives the engine: on Windows it is put in a job object
that closes with the engine (the updater stops the engine by name: a server left running would hold the program's files);
elsewhere a pid file lets the next engine stop one that a crash left behind. It writes no log: a phrase to translate is a
search.

Starting takes seconds (the model is 1.1 GB): `warm()` begins it while the visitor is still typing a translation, so the
submitted search usually finds it ready. Standard library only.
"""
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.request

IDLE_S = float(os.environ.get("SEARCH_TRANSLATE_IDLE_S", "900"))        # stopped after 15 minutes with no translation
START_S = float(os.environ.get("SEARCH_TRANSLATE_START_S", "45"))       # a start that is not answering by then is given up
CREATE_NO_WINDOW = 0x08000000


def _threads() -> int:
    """Half the cores, 1 to 4: a translation is a few words, and the engine and the rest of the computer keep the other half."""
    return max(1, min(4, (os.cpu_count() or 2) // 2))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _kill_on_close_job(proc) -> object | None:
    """Windows: a job object that ends proc when the engine ends, however it ends (taskkill /F included). -> the handle, kept
    open for the engine's lifetime, or None when it cannot be made (then only stop() and the pid file end the server)."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE

        class IO(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in ("r", "w", "o", "rb", "wb", "ob")]

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

        class EXT(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        job = k32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = EXT()
        info.BasicLimitInformation.LimitFlags = 0x2000                     # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):   # JobObjectExtendedLimitInformation
            k32.CloseHandle(job)
            return None
        if not k32.AssignProcessToJobObject(job, wintypes.HANDLE(int(proc._handle))):
            k32.CloseHandle(job)
            return None
        return job
    except Exception:  # noqa: BLE001
        return None


class Server:
    """One llama.cpp server, started on demand. ask() is what search_api calls; it never raises for a server that is starting."""

    def __init__(self, binary: str, model: str, state_dir: str | None = None, popen=subprocess.Popen, clock=time.monotonic):
        self.binary, self.model = binary, model
        self.pidfile = os.path.join(state_dir, "translate-server.pid") if state_dir else None
        self._popen, self._clock = popen, clock
        self._lock = threading.Lock()
        self.proc = self._job = None
        self.url = self.key = ""
        self.started_at = self.last_used = 0.0
        self.ready = False
        self._reaper = None
        self._stop_left_behind()

    # ---------------------------------------------------------------------------------------------------- the process
    def _stop_left_behind(self) -> None:
        """A server a crashed engine left running (its pid file): stopped, if that pid is still our program."""
        if not self.pidfile:
            return
        try:
            with open(self.pidfile, encoding="utf-8") as f:
                rec = json.load(f)
            pid = int(rec["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            return
        try:
            if os.name == "nt":
                out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                                     timeout=20, creationflags=CREATE_NO_WINDOW).stdout
                if os.path.basename(self.binary).lower() in out.lower():
                    subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, timeout=20, creationflags=CREATE_NO_WINDOW)
            else:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    argv = [a.decode("utf-8", "replace") for a in f.read().split(b"\0")[:2]]
                if os.path.basename(self.binary) in {os.path.basename(a) for a in argv} and "--api-key" in open(f"/proc/{pid}/cmdline", "rb").read().decode("utf-8", "replace"):
                    os.kill(pid, 15)                   # its own program (argv[1] when run through an interpreter), started with a key: ours
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
        try:
            os.remove(self.pidfile)
        except OSError:
            pass

    def _start(self) -> None:
        """Called with the lock held, when no server runs."""
        port, key = _free_port(), secrets.token_urlsafe(24)
        argv = [self.binary, "-m", self.model, "--host", "127.0.0.1", "--port", str(port), "--api-key", key,
                "-t", str(_threads()), "--parallel", "1", "-c", "1024", "--jinja", "--no-webui", "--log-disable"]
        kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        if os.name == "nt":
            kw["creationflags"] = CREATE_NO_WINDOW
        self.proc = self._popen(argv, **kw)
        self._job = _kill_on_close_job(self.proc)
        self.url, self.key, self.ready = f"http://127.0.0.1:{port}", key, False
        self.started_at = self.last_used = self._clock()
        if self.pidfile:
            try:
                with open(self.pidfile, "w", encoding="utf-8", newline="\n") as f:
                    json.dump({"pid": self.proc.pid}, f)
            except OSError:
                pass
        if self._reaper is None:
            self._reaper = threading.Thread(target=self._idle_loop, name="translate-idle", daemon=True)
            self._reaper.start()

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()

    def _stop_locked(self) -> None:
        p, self.proc, self.ready = self.proc, None, False
        if p is not None:
            try:
                p.terminate()
                p.wait(timeout=10)
            except Exception:  # noqa: BLE001
                try:
                    p.kill()
                except Exception:  # noqa: BLE001
                    pass
        if self._job is not None:
            try:
                import ctypes
                ctypes.WinDLL("kernel32").CloseHandle(self._job)
            except Exception:  # noqa: BLE001
                pass
            self._job = None
        if self.pidfile:
            try:
                os.remove(self.pidfile)
            except OSError:
                pass

    def _idle_loop(self) -> None:
        while True:
            time.sleep(max(0.2, min(30.0, IDLE_S / 4)))
            with self._lock:
                if self.proc is not None and self._clock() - self.last_used > IDLE_S:
                    self._stop_locked()

    # ---------------------------------------------------------------------------------------------------- asking
    def _running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def warm(self) -> None:
        """Begin a start (typing a translation): returns at once."""
        with self._lock:
            self.last_used = self._clock()
            if not self._running():
                self._stop_locked()
                self._start()

    def _healthy(self) -> bool:
        try:
            with urllib.request.urlopen(f"{self.url}/health", timeout=2) as r:
                return r.status == 200
        except Exception:  # noqa: BLE001
            return False

    def wait_ready(self, budget_s: float) -> bool:
        """Up to budget_s for the server (started now if it is not running) to answer. A start that has been answering is not
        checked again; one past START_S without answering is stopped, and the next ask starts afresh."""
        self.warm()
        end = self._clock() + budget_s
        while True:
            with self._lock:
                if not self._running():
                    return False
                self.last_used = self._clock()          # a search waiting on it is using it: never stopped as idle meanwhile
                if self.ready:
                    return True
                if self._clock() - self.started_at > START_S:
                    self._stop_locked()
                    return False
            if self._healthy():
                with self._lock:
                    self.ready = self._running()
                    return self.ready
            if self._clock() >= end:
                return False
            time.sleep(0.25)

    def ask(self, text: str, target: str, timeout_s: float, start_budget_s: float) -> str:
        """The translation, or "" while the server is still starting (nothing to rest: it is not a failure)."""
        if not self.wait_ready(start_budget_s):
            return ""
        prompt = (f"Translate the following text into {target}. Note that you should only output the translated result "
                  f"without any additional explanation:\n\n{text}")
        body = json.dumps({"messages": [{"role": "user", "content": prompt}], "temperature": 0, "max_tokens": 256}).encode()
        req = urllib.request.Request(f"{self.url}/v1/chat/completions", body,
                                     {"Content-Type": "application/json", "Authorization": f"Bearer {self.key}"})
        with urllib.request.urlopen(req, timeout=timeout_s) as r:
            out = ((json.load(r).get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        with self._lock:
            self.last_used = self._clock()
        return out


def _stop_with_engine(server: "Server") -> None:
    """Linux/macOS: the launcher stops the engine with SIGTERM, which ends Python without atexit: stop the server first, then end
    as SIGTERM would have. Installed only when nothing else handles SIGTERM, and only from the main thread (signal's rule)."""
    import atexit
    import signal
    atexit.register(server.stop)
    if os.name == "nt" or threading.current_thread() is not threading.main_thread():
        return
    try:
        if signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL:
            return

        def on_term(signum, frame):  # noqa: ARG001
            server.stop()
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            os.kill(os.getpid(), signal.SIGTERM)
        signal.signal(signal.SIGTERM, on_term)
    except (ValueError, OSError):
        pass


def from_env(env=os.environ) -> Server | None:
    """The home server when both files are there, else None (translation off)."""
    binary, model = (env.get("SEARCH_TRANSLATE_BIN") or "").strip(), (env.get("SEARCH_TRANSLATE_MODEL") or "").strip()
    if not (binary and model and os.path.isfile(binary) and os.path.isfile(model)):
        return None
    state = (env.get("LOGOUT_TV_OVERLAY_DIR") or "").strip()            # BASE/state/tv-overlay: the install's state folder
    state = os.path.dirname(state) if state else None
    if state and not os.path.isdir(state):
        state = None
    server = Server(binary, model, state)
    _stop_with_engine(server)
    return server


if __name__ == "__main__":                       # a hand check: python translate_local.py "good night" Spanish
    s = from_env()
    if s is None:
        sys.exit("set SEARCH_TRANSLATE_BIN and SEARCH_TRANSLATE_MODEL")
    t0 = time.monotonic()
    print(s.ask(sys.argv[1], sys.argv[2], 30, 60), f"({time.monotonic() - t0:.1f} s)")
    s.stop()
