"""#530 (measurement T-1606): the runtime calls of the egress lifecycle must not open visible console windows.

egress._run is the one helper behind every runtime call of the egress proxy lifecycle -- network create, proxy start,
network connect, inspect (health wait), logs, rm -f, network rm: ``subprocess.run(argv, capture_output=True,
text=True, timeout=timeout, check=True)``. docker/podman are console programs: from a parent without a console -- a
GUI host (pythonw) or a console program without a console (a service, a piped MCP server) -- Windows gives each call
a NEW console, on Windows 11 a visible Windows Terminal window (T-1606: P1 and P2 without the flag a window, with
CREATE_NO_WINDOW none, result unchanged). stdout/stderr are captured, so the flag changes no visible output.

W1 _run passes CREATE_NO_WINDOW (subprocess.run stand-in).
W2 for real: a console program without a console calls _run (the runtime replaced by a console stand-in -- no
   container runtime on the test machine); no new visible console/terminal window appears and stdout comes back.
W3 _run's meaning is unchanged: capture_output/text/check and the default timeout 30 are passed; a given timeout is
   passed through; a failing call still raises (check=True), which the lifecycle relies on.
W4 where the platform has no CREATE_NO_WINDOW (POSIX), _run passes creationflags 0.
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

from agentnode_sdk.sandbox import egress as EG

WIN = pytest.mark.skipif(sys.platform != "win32", reason="console windows and CREATE_NO_WINDOW are Windows-only")
NO_WINDOW = 0x08000000
SDK = pathlib.Path(EG.__file__).resolve().parents[2]
ARGV = ["docker", "inspect", "-f", "{{.State.Running}}", "agentnode-egress-nw-530"]


def _fake_run(monkeypatch, exc=None):
    seen = []

    def run(args, **kw):
        seen.append((list(args), kw))
        if exc:
            raise exc
        return SimpleNamespace(returncode=0, stdout="true\n", stderr="")

    monkeypatch.setattr(EG.subprocess, "run", run)
    return seen


@WIN
def test_w1_the_egress_runtime_call_asks_for_no_window(monkeypatch):
    seen = _fake_run(monkeypatch)
    assert EG._run(ARGV).stdout == "true\n"
    assert len(seen) == 1 and seen[0][0] == ARGV, seen
    flags = seen[0][1].get("creationflags", 0)
    assert flags & NO_WINDOW, "#530: egress._run passes creationflags %#x -- without CREATE_NO_WINDOW a parent " \
        "without a console opens a visible console window per egress runtime call" % flags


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
        from agentnode_sdk.sandbox import egress as EG
        res["runner"] = EG.__file__
        real_popen, starts = subprocess.Popen, []
        STANDIN = "import sys,time; time.sleep(2.5); sys.stdout.write('true')"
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
            box["r"] = EG._run(["docker", "inspect", "-f", "{{.State.Running}}", "agentnode-egress-nw-530"]).stdout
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
    assert got["starts"] == [["docker", "inspect"]], got
    assert got["result"] == "true", got
    assert got["new"] == [], "#530: egress._run from a console program without a console opened visible " \
        "console/terminal windows: %s" % got["new"]


def test_w3_the_call_keeps_capture_text_check_and_default_timeout(monkeypatch):
    seen = _fake_run(monkeypatch)
    EG._run(ARGV)
    kw = seen[0][1]
    assert (kw.get("capture_output"), kw.get("text"), kw.get("check"), kw.get("timeout")) == (True, True, True, 30.0)


def test_w3_a_given_timeout_is_passed_through(monkeypatch):
    seen = _fake_run(monkeypatch)
    EG._run(ARGV, timeout=7)
    assert seen[0][1].get("timeout") == 7


def test_w3_a_failing_call_still_raises(monkeypatch):
    _fake_run(monkeypatch, exc=subprocess.CalledProcessError(1, ARGV))
    with pytest.raises(subprocess.CalledProcessError):
        EG._run(ARGV)


def test_w4_without_the_constant_the_call_passes_no_flags(monkeypatch):
    monkeypatch.delattr(subprocess, "CREATE_NO_WINDOW", raising=False)
    seen = _fake_run(monkeypatch)
    EG._run(ARGV)
    assert len(seen) == 1 and seen[0][1].get("creationflags", 0) == 0, "#530: creationflags %#x on a platform " \
        "without CREATE_NO_WINDOW -- Popen refuses creationflags there" % seen[0][1].get("creationflags", 0)
