"""#528 (measurement T-1598): the sandboxed agent session must not open a visible console window.

ContainerBackend.open_agent_session starts the long-lived agent container with ``subprocess.Popen(argv, stdin=PIPE,
stdout=PIPE, stderr=PIPE, text=True)`` -- once per sandboxed agent run, open for the whole run. docker/podman are
console programs: from a parent without a console -- a GUI host (pythonw) or a console program without a console (a
service, a piped MCP server) -- Windows gives the session a NEW console, on Windows 11 a visible Windows Terminal
window that stays open while the agent runs (T-1598: P1 and P2 without the flag a window, with CREATE_NO_WINDOW none,
protocol over the pipes unchanged). All three streams are pipes, so the flag changes no visible output.

W1 the session start passes CREATE_NO_WINDOW (Popen stand-in).
W2 for real: a console program without a console opens a session (the runtime replaced by a console stand-in that
   echoes one protocol line -- no container runtime on the test machine); no new visible console/terminal window
   appears, and send/recv still work over the pipes.
W3 the session's meaning is unchanged: no runtime -> SandboxRequiredError and nothing started; send/recv carry
   line-framed JSON over stdin/stdout; close() kills a still-running process.
W4 where the platform has no CREATE_NO_WINDOW (POSIX), the session start passes creationflags 0.
W1/W2 are Windows-only and SKIPPED by name elsewhere. The spec carries no name, so close() starts no `rm -f`.
"""
from __future__ import annotations

import io
import json
import pathlib
import subprocess
import sys
import textwrap

import pytest

from agentnode_sdk.sandbox import container_backend as CB
from agentnode_sdk.sandbox.types import ProcessSpec, SandboxAvailability, SandboxRequiredError

WIN = pytest.mark.skipif(sys.platform != "win32", reason="console windows and CREATE_NO_WINDOW are Windows-only")
NO_WINDOW = 0x08000000
SDK = pathlib.Path(CB.__file__).resolve().parents[2]


def _backend(available=True):
    be = CB.ContainerBackend(runtime="docker")
    be._cached = SandboxAvailability(available=available, backend="docker" if available else "none",
                                     reason="" if available else "no runtime")
    return be


def _spec():
    return ProcessSpec(command=["python", "-c", "pass"], interactive=True)


class _Proc:
    def __init__(self, reply):
        self.stdin, self.stdout, self.stderr = io.StringIO(), io.StringIO(reply), io.StringIO()
        self.killed = False

    def poll(self):
        return 0 if self.killed else None

    def kill(self):
        self.killed = True


def _fake_popen(monkeypatch, reply='{"type": "result"}\n'):
    seen = []

    def popen(args, **kw):
        p = _Proc(reply)
        seen.append((list(args), kw, p))
        return p

    monkeypatch.setattr(CB.subprocess, "Popen", popen)
    return seen


def _run_calls(seen):
    return [(kw, p) for args, kw, p in seen if args[:2] == ["docker", "run"]]


@WIN
def test_w1_the_agent_session_asks_for_no_window(monkeypatch):
    seen = _fake_popen(monkeypatch)
    _backend().open_agent_session(_spec())
    calls = _run_calls(seen)
    assert len(calls) == 1, seen
    flags = calls[0][0].get("creationflags", 0)
    assert flags & NO_WINDOW, "#528: the agent session passes creationflags %#x -- without CREATE_NO_WINDOW a parent " \
        "without a console opens a visible console window for the whole agent run" % flags


@WIN
def test_w2_a_console_program_without_a_console_opens_no_window(tmp_path):
    import _winapi
    # the REAL running interpreter program with DETACHED_PROCESS -- the only start that gives a parent without a
    # console (T-1534; sys._base_executable is the venv launcher inside pytest)
    base = pathlib.Path(_winapi.GetModuleFileName(0))
    assert base.is_file(), base
    sitepk = [p for p in sys.path if p.rstrip("\\/").lower().endswith("site-packages")]
    out = tmp_path / "w2.json"
    helper = tmp_path / "helper.py"
    helper.write_text(textwrap.dedent("""
        import ctypes, json, site, subprocess, sys, threading, time
        from ctypes import wintypes as w
        sdk, out, sitepk = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
        k = ctypes.WinDLL("kernel32")
        k.GetConsoleWindow.restype = w.HWND
        res = {"console": bool(k.GetConsoleWindow())}
        for p in sitepk:
            site.addsitedir(p)
        sys.path.insert(0, sdk)
        from agentnode_sdk.sandbox import container_backend as CB
        from agentnode_sdk.sandbox.types import ProcessSpec, SandboxAvailability
        res["runner"] = CB.__file__
        real_popen, starts = subprocess.Popen, []
        STANDIN = ("import json,sys,time; m=json.loads(sys.stdin.readline()); time.sleep(2.5); "
                   "sys.stdout.write(json.dumps({'echo': m})+chr(10)); sys.stdout.flush()")
        def standin(args, *a, **kw):            # no container runtime here: same start, console stand-in program
            starts.append([str(x) for x in args][:2])
            return real_popen([sys.executable, "-c", STANDIN], *a, **kw)
        subprocess.Popen = standin
        u = ctypes.WinDLL("user32")
        PROC = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
        CLASSES = {"CASCADIA_HOSTING_WINDOW_CLASS", "ConsoleWindowClass", "PseudoConsoleWindow"}
        def visible():
            seen = {}
            def cb(h, _l):
                if u.IsWindowVisible(h):
                    b = ctypes.create_unicode_buffer(128)
                    u.GetClassNameW(h, b, 128)
                    seen[h] = b.value
                return True
            u.EnumWindows(PROC(cb), 0)
            return seen
        box = {}
        def go():
            be = CB.ContainerBackend(runtime="docker")
            be._cached = SandboxAvailability(available=True, backend="docker", reason="")
            s = be.open_agent_session(ProcessSpec(command=["python", "-c", "pass"], interactive=True))
            try:
                s.send({"type": "init"})
                box["r"] = s.recv(timeout=30)
            finally:
                s.close()
        before = visible()
        t = threading.Thread(target=go)
        t.start()
        new = set()
        while t.is_alive():
            time.sleep(0.1)
            new |= {c for hw, c in visible().items() if hw not in before and c in CLASSES}
        t.join()
        res.update(new=sorted(new), result=box.get("r"), starts=starts)
        json.dump(res, open(out, "w"))
    """), encoding="utf-8")
    r = subprocess.run([str(base), "-I", str(helper), str(SDK), str(out), json.dumps(sitepk)],
                       creationflags=subprocess.DETACHED_PROCESS, stdin=subprocess.DEVNULL, capture_output=True,
                       timeout=120)
    assert r.returncode == 0 and out.is_file(), (r.returncode, r.stderr[-2000:])
    got = json.loads(out.read_text())
    assert got["console"] is False, "the helper parent must have no console: %s" % got
    assert pathlib.Path(got["runner"]).resolve().parents[2] == SDK, got["runner"]
    assert got["starts"] == [["docker", "run"]], got
    assert got["result"] == {"echo": {"type": "init"}}, got
    assert got["new"] == [], "#528: the agent session from a console program without a console opened visible " \
        "console/terminal windows: %s" % got["new"]


def test_w3_no_runtime_refuses_and_starts_nothing(monkeypatch):
    seen = _fake_popen(monkeypatch)
    with pytest.raises(SandboxRequiredError):
        _backend(available=False).open_agent_session(_spec())
    assert seen == []


def test_w3_send_and_recv_carry_json_lines(monkeypatch):
    seen = _fake_popen(monkeypatch, reply='{"type": "result", "ok": true}\n')
    s = _backend().open_agent_session(_spec())
    kw, p = _run_calls(seen)[0]
    assert (kw.get("stdin"), kw.get("stdout"), kw.get("stderr"), kw.get("text")) == (
        subprocess.PIPE, subprocess.PIPE, subprocess.PIPE, True)
    s.send({"type": "init"})
    assert json.loads(p.stdin.getvalue()) == {"type": "init"} and p.stdin.getvalue().endswith("\n")
    assert s.recv(timeout=5) == {"type": "result", "ok": True}


def test_w3_close_kills_a_running_session(monkeypatch):
    seen = _fake_popen(monkeypatch)
    s = _backend().open_agent_session(_spec())
    s.close()
    assert _run_calls(seen)[0][1].killed is True


def test_w4_without_the_constant_the_session_passes_no_flags(monkeypatch):
    monkeypatch.delattr(subprocess, "CREATE_NO_WINDOW", raising=False)
    seen = _fake_popen(monkeypatch)
    _backend().open_agent_session(_spec())
    calls = _run_calls(seen)
    assert len(calls) == 1 and calls[0][0].get("creationflags", 0) == 0, "#528: creationflags %#x on a platform " \
        "without CREATE_NO_WINDOW -- Popen refuses creationflags there" % calls[0][0].get("creationflags", 0)
