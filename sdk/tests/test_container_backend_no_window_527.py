"""#527 on main (measurement T-1657): the one-shot container run must not open a visible console window.

ContainerBackend.run_process starts the hardened container (with --cidfile, without --rm) with
``subprocess.Popen(argv, stdin=PIPE, stdout=PIPE, stderr=PIPE, text=True)`` -- for the toolpack build and for EVERY
sandboxed tool call. docker/podman are console programs: from a parent without a console -- a GUI host (pythonw) or a
console program without a console (a service, a piped MCP server) -- Windows gives the run a NEW console, on Windows 11
a visible Windows Terminal window (T-1657: P1 and P2 without the flag a window, with CREATE_NO_WINDOW none, output over
the pipes unchanged). All three streams are pipes, so the flag changes no visible output. The questions the run asks
the runtime afterwards (inspect, rm -f) go through the helper _run_runtime -- that is #525 and has its own guard; here
the helper is replaced so that only this start is looked at.

W1 the run passes CREATE_NO_WINDOW (Popen stand-in).
W2 for real: a console program without a console calls run_process (the runtime replaced by a console stand-in -- no
   container runtime on the test machine; the helper answers nothing); while it runs no new visible console/terminal
   window appears, and the output still comes back over the pipes.
W3 the run's meaning is unchanged: the input reaches stdin, stdout/stderr come back as they are, pipes and text mode
   are as before; an exit the runtime confirms returns the exit code; a non-zero code is passed through.
W4 where the platform has no CREATE_NO_WINDOW (POSIX), the run passes creationflags 0.
W1/W2 are Windows-only and SKIPPED by name elsewhere.
"""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import pytest

from agentnode_sdk.sandbox import container_backend as CB
from agentnode_sdk.sandbox.types import ProcessSpec

WIN = pytest.mark.skipif(sys.platform != "win32", reason="console windows and CREATE_NO_WINDOW are Windows-only")
NO_WINDOW = 0x08000000
SDK = pathlib.Path(CB.__file__).resolve().parents[2]


def _run(timeout=10):
    return CB.ContainerBackend(runtime="docker").run_process(
        ProcessSpec(command=["python", "-c", "pass"]), input_text="{\"a\": 1}", timeout=timeout)


class _Proc:
    def __init__(self, returncode, out, err):
        self.returncode, self._out, self._err = returncode, out, err
        self.inputs = []

    def communicate(self, input=None, timeout=None):
        self.inputs.append(input)
        return self._out, self._err


def _fake(monkeypatch, returncode=0, out="OUT", err="ERR"):
    """Popen stand-in for the run, and a runtime helper that confirms an ordinary exit with `returncode`."""
    seen, asked = [], []

    def popen(args, **kw):
        p = _Proc(returncode, out, err)
        seen.append((list(args), kw, p))
        return p

    def runtime(argv, timeout=None):
        asked.append(list(argv))
        if argv[1] == "inspect" and "{{.Id}}" in argv:
            return SimpleNamespace(returncode=0, stdout="c0ffee" * 10, stderr="")
        if argv[1] == "inspect":
            return SimpleNamespace(returncode=0, stdout="false|%d|" % returncode, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")      # rm -f

    monkeypatch.setattr(CB.subprocess, "Popen", popen)
    monkeypatch.setattr(CB, "_run_runtime", runtime)
    return seen, asked


def _run_calls(seen):
    return [(kw, p) for args, kw, p in seen if args[:2] == ["docker", "run"]]


@WIN
def test_w1_the_container_run_asks_for_no_window(monkeypatch):
    seen, _ = _fake(monkeypatch)
    assert tuple(_run()) == (0, "OUT", "ERR")
    calls = _run_calls(seen)
    assert len(calls) == 1, seen
    flags = calls[0][0].get("creationflags", 0)
    assert flags & NO_WINDOW, "#527: the container run passes creationflags %#x -- without CREATE_NO_WINDOW a parent " \
        "without a console opens a visible console window per sandboxed tool call" % flags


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
        from agentnode_sdk.sandbox.types import ProcessSpec
        res["runner"] = CB.__file__
        CB._run_runtime = lambda argv, timeout=None: None    # #525's start, looked at by its own guard
        real_popen, starts = subprocess.Popen, []
        STANDIN = "import sys,time; d=sys.stdin.read(); time.sleep(2.5); sys.stdout.write('got:'+d)"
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
            box["r"] = list(CB.ContainerBackend(runtime="docker").run_process(
                ProcessSpec(command=["python", "-c", "pass"]), input_text="ping", timeout=30))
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
    assert got["result"][1:] == ["got:ping", ""], got
    assert got["new"] == [], "#527: the container run from a console program without a console opened visible " \
        "console/terminal windows: %s" % got["new"]


def test_w3_input_and_output_pass_unchanged(monkeypatch):
    seen, asked = _fake(monkeypatch, returncode=0, out="OUT", err="ERR")
    assert tuple(_run()) == (0, "OUT", "ERR")
    kw, p = _run_calls(seen)[0]
    assert p.inputs == ["{\"a\": 1}"]
    assert (kw.get("stdin"), kw.get("stdout"), kw.get("stderr"), kw.get("text")) == (
        subprocess.PIPE, subprocess.PIPE, subprocess.PIPE, True)
    assert [a[1] for a in asked] == ["inspect", "inspect", "rm"], asked


def test_w3_a_failing_run_passes_its_code_through(monkeypatch):
    _fake(monkeypatch, returncode=3, out="", err="boom")
    assert tuple(_run()) == (3, "", "boom")


def test_w4_without_the_constant_the_run_passes_no_flags(monkeypatch):
    monkeypatch.delattr(subprocess, "CREATE_NO_WINDOW", raising=False)
    seen, _ = _fake(monkeypatch)
    _run()
    calls = _run_calls(seen)
    assert len(calls) == 1 and calls[0][0].get("creationflags", 0) == 0, "#527: creationflags %#x on a platform " \
        "without CREATE_NO_WINDOW -- Popen refuses creationflags there" % calls[0][0].get("creationflags", 0)
