"""#520 (measurement T-1532): a tool the SDK runs in a child process must not open a visible console window.

python_runner._run_subprocess starts ``[sys.executable, "-c", wrapper]`` with three pipes and no creationflags. From
a parent that is a console program WITHOUT a console (a service, an MCP server a desktop client starts with pipes)
Windows gives the console child a NEW console -- on Windows 11 a visible Windows Terminal window for every tool call
(T-1532 P2: CASCADIA_HOSTING_WINDOW_CLASS + PseudoConsoleWindow; none with CREATE_NO_WINDOW; same result). The tool
talks through pipes only and a timeout ends it with kill() (TerminateProcess) -- no console is needed.

W1 the child start passes CREATE_NO_WINDOW (Popen stand-in).
W2 for real: a console program without a console (base interpreter, DETACHED_PROCESS) runs a tool through
   _run_subprocess; the tool child gets NO console window of its own (checked inside the child: GetConsoleWindow --
   the red control that fails without the fix independent of window timing, #551 t2: T-1688/T-1689 5/5 each), no new
   visible console/terminal window appears while it runs, and the result arrives.
W3 the pipes still carry everything: a real tool's result and its print() output handling are unchanged, and a tool
   that outlives its timeout is still ended (timed_out, the child is gone).
W4 where the platform has no CREATE_NO_WINDOW (POSIX), the start passes creationflags 0 -- Popen would refuse any
   other value there.
W1/W2 are Windows-only and SKIPPED by name elsewhere. Synthetic tools only.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import textwrap

import pytest

from agentnode_sdk.runtimes import python_runner as PR

WIN = pytest.mark.skipif(sys.platform != "win32", reason="console windows and CREATE_NO_WINDOW are Windows-only")
NO_WINDOW = 0x08000000
SDK = pathlib.Path(PR.__file__).resolve().parents[2]
TOOL = textwrap.dedent("""
    import time


    def run(marker, wait=0.0):
        print("noise on stdout")
        time.sleep(wait)
        return {"marker": marker}
""")


def _tool(tmp_path, monkeypatch):
    d = tmp_path / "tooldir"
    d.mkdir()
    (d / "nw_tool_520.py").write_text(TOOL, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(d))       # allowlisted by _filtered_env -> the child imports the tool
    return d


def _call(kwargs, timeout=60.0):
    return PR._run_subprocess({"entrypoint": "nw_tool_520:run"}, "nw-520", "run", kwargs, timeout)


def _fake_popen(monkeypatch):
    seen = {}

    class Fake:
        returncode = 0

        def __init__(self, args, **kw):
            seen.update(kw)

        def communicate(self, input=None, timeout=None):
            return json.dumps({"ok": True, "result": 1}), ""

    monkeypatch.setattr(PR.subprocess, "Popen", Fake)
    return seen


@WIN
def test_w1_the_tool_start_asks_for_no_window(monkeypatch):
    seen = _fake_popen(monkeypatch)
    assert _call({}) == (1, None, False)
    flags = seen.get("creationflags", 0)
    assert flags & NO_WINDOW, "#520: the tool child start passes creationflags %#x -- without CREATE_NO_WINDOW a " \
        "console program without a console opens a visible console window per tool call" % flags


@WIN
def test_w2_a_console_program_without_a_console_opens_no_window(tmp_path, monkeypatch):
    tooldir = _tool(tmp_path, monkeypatch)
    rec = tmp_path / "kind.json"
    # the tool itself records whether Windows gave it a console window (same module name, so the start is unchanged)
    (tooldir / "nw_tool_520.py").write_text(TOOL + textwrap.dedent("""

        def run_rec(marker, wait=0.0, rec=None):
            import ctypes, json, os
            from ctypes import wintypes as w
            k, u = ctypes.WinDLL("kernel32"), ctypes.WinDLL("user32")
            k.GetConsoleWindow.restype = w.HWND
            h = k.GetConsoleWindow()
            info = {"pid": os.getpid(), "console_hwnd": bool(h), "console_visible": bool(h and u.IsWindowVisible(h))}
            json.dump(info, open(rec, "w"))
            return run(marker, wait)
    """), encoding="utf-8")
    import _winapi
    # the REAL running interpreter program (not the venv launcher, not the store alias): only a direct start of
    # it with DETACHED_PROCESS gives a process without a console (T-1534: sys._base_executable is the venv
    # launcher inside pytest, and the launcher's interpreter gets a console of its own)
    base = pathlib.Path(_winapi.GetModuleFileName(0))
    assert base.is_file(), base
    sitepk = [p for p in sys.path if p.rstrip("\\/").lower().endswith("site-packages")]
    out = tmp_path / "w2.json"
    helper = tmp_path / "helper.py"
    helper.write_text(textwrap.dedent("""
        import ctypes, json, os, site, sys, threading, time
        from ctypes import wintypes as w
        sdk, tooldir, out, sitepk, rec = sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4]), sys.argv[5]
        k = ctypes.WinDLL("kernel32")
        k.GetConsoleWindow.restype = w.HWND
        res = {"console": bool(k.GetConsoleWindow())}
        for p in sitepk:
            site.addsitedir(p)
        sys.path.insert(0, sdk)
        os.environ["PYTHONPATH"] = tooldir
        from agentnode_sdk.runtimes import python_runner as PR
        res["runner"] = PR.__file__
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
        before = visible()
        res["wt_before"] = sum(1 for c in before.values() if c == "CASCADIA_HOSTING_WINDOW_CLASS")
        t = threading.Thread(target=lambda: box.setdefault("r", PR._run_subprocess(
            {"entrypoint": "nw_tool_520:run_rec"}, "nw-520", "run_rec", {"marker": "x520", "wait": 2.5, "rec": rec},
            60.0)))
        t.start()
        new, every = set(), set()
        while t.is_alive():
            time.sleep(0.1)
            now = {c for h, c in visible().items() if h not in before}
            every |= now
            new |= now & CLASSES
        t.join()
        res["new"], res["every_new"], res["result"] = sorted(new), sorted(every), list(box.get("r", ()))
        json.dump(res, open(out, "w"))
    """), encoding="utf-8")
    r = subprocess.run([str(base), "-I", str(helper), str(SDK), str(tooldir), str(out), json.dumps(sitepk),
                        str(rec)],
                       creationflags=subprocess.DETACHED_PROCESS, stdin=subprocess.DEVNULL, capture_output=True,
                       timeout=120)
    assert r.returncode == 0 and out.is_file(), (r.returncode, r.stderr[-2000:])
    got = json.loads(out.read_text())
    assert got["console"] is False, "the helper parent must have no console: %s" % got
    assert pathlib.Path(got["runner"]).resolve().parents[2] == SDK, got["runner"]
    assert got["result"] == [{"marker": "x520"}, None, False], got
    kind = json.loads(rec.read_text())
    assert kind["console_hwnd"] is False, "#520: the tool child got a console window of its own (visible=%s) -- " \
        "without CREATE_NO_WINDOW a console program without a console gives every tool call a console; " \
        "windows seen: %s" % (kind["console_visible"], got)
    assert got["new"] == [], "#520: a tool run from a console program without a console opened visible console/" \
        "terminal windows: %s (child %s)" % (got, kind)


def test_w3_the_pipes_carry_the_result_and_a_timeout_still_ends_the_tool(tmp_path, monkeypatch):
    _tool(tmp_path, monkeypatch)
    assert _call({"marker": "x520"}) == ({"marker": "x520"}, None, False)
    started = []
    real = subprocess.Popen

    def recording(*a, **kw):
        p = real(*a, **kw)
        started.append(p)
        return p
    monkeypatch.setattr(PR.subprocess, "Popen", recording)
    result, error, timed_out = _call({"marker": "x520", "wait": 60}, timeout=2.0)
    assert (result, timed_out) == (None, True) and "timed out" in error, (result, error, timed_out)
    assert len(started) == 1 and started[0].poll() is not None, "#520: the timed-out tool child is still running"


def test_w4_without_the_constant_the_start_passes_no_flags(monkeypatch):
    monkeypatch.delattr(subprocess, "CREATE_NO_WINDOW", raising=False)
    seen = _fake_popen(monkeypatch)
    assert _call({}) == (1, None, False)
    assert seen.get("creationflags", 0) == 0, "#520: creationflags %#x on a platform without CREATE_NO_WINDOW -- " \
        "Popen refuses creationflags there" % seen["creationflags"]
