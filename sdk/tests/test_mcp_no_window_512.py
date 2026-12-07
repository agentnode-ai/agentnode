"""#512 (measurement T-1466): an MCP server the SDK starts on the host must not open a visible console window.

mcp_runner started the host MCP process with CREATE_NEW_PROCESS_GROUP only. From a parent without a console (a GUI
host, pythonw) Windows then gives the console child a NEW console -- on Windows 11 a visible Windows Terminal window
(T-1466 m2: CASCADIA_HOSTING_WINDOW_CLASS while the child ran; none with CREATE_NO_WINDOW). The runner talks to the
server through pipes and stops it by closing stdin, then kill() (TerminateProcess) -- no console signal -- so the
window is not needed for anything.

W1 the host start passes CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW (Popen stand-in, the routing tests' way).
W2 for real: a parent WITHOUT a console starts a real stdio MCP server through MCPServerProcess; while it runs no new
   visible console/terminal window appears. (main version, #550: the parent is the REAL interpreter program started
   with DETACHED_PROCESS -- the start proven to give a parent without a console (T-1534); the T-1466 draft used the
   venv pythonw launcher, whose window behaviour was not reproducible in #521, T-1546/T-1547.)
W3 the stop path does not depend on a console: a real server started this way ends on stop() -- by closing stdin
   (it exits on EOF), and by kill() when it ignores EOF.
Windows only (the flag and the window are Windows things): SKIPPED by name elsewhere. Synthetic servers only.
"""
from __future__ import annotations

import io
import json
import pathlib
import subprocess
import sys
import textwrap

import pytest

from agentnode_sdk.runtimes import mcp_runner
from agentnode_sdk.runtimes.mcp_runner import MCPServerProcess
from tests.hostpolicy import decision, plan

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="console windows and CREATE_NO_WINDOW are Windows-only")

NO_WINDOW = 0x08000000
NEW_GROUP = 0x00000200
SDK = pathlib.Path(mcp_runner.__file__).resolve().parents[2]
SERVER = textwrap.dedent("""
    import json, sys, time
    req = json.loads(sys.stdin.readline())
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"capabilities": {}}}) + "\\n")
    sys.stdout.flush()
    if sys.argv[1] == "eof":
        for _ in sys.stdin:
            pass
    else:
        time.sleep(120)
""")


def _start(cmd):
    d = decision("trusted", "default")
    p = MCPServerProcess("m", cmd, trust_level="trusted")
    p.start(_host_policy_decision=d, launch_plan=plan("m", d, {"mcp_command": list(cmd)}))
    return p


def test_w1_the_host_start_asks_for_no_window(monkeypatch):
    seen = {}

    class Fake:
        def __init__(self, args, **kw):
            seen.update(kw)
            self.stdin, self.stderr = io.StringIO(), io.StringIO()
            self.stdout = io.StringIO(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}) + "\n")

        def poll(self):
            return 0

    monkeypatch.setattr(mcp_runner.subprocess, "Popen", Fake)
    _start(["npx", "-y", "@scope/some-mcp@1.2.3"])
    flags = seen.get("creationflags", 0)
    assert flags & NO_WINDOW and flags & NEW_GROUP, "#512: the host MCP start passes creationflags %#x -- without " \
        "CREATE_NO_WINDOW a parent without a console opens a visible console window" % flags


def _server(tmp_path):
    s = tmp_path / "server.py"
    s.write_text(SERVER, encoding="utf-8")
    return s


def test_w2_a_parent_without_a_console_opens_no_window(tmp_path):
    import _winapi
    base = pathlib.Path(_winapi.GetModuleFileName(0))
    assert base.is_file(), base
    sitepk = [p for p in sys.path if p.rstrip("\\/").lower().endswith("site-packages")]
    out = tmp_path / "w2.json"
    helper = tmp_path / "helper.py"
    helper.write_text(textwrap.dedent("""
        import ctypes, json, os, site, sys, time
        from ctypes import wintypes as w
        sdk, paths = sys.argv[4], json.loads(sys.argv[5])
        for p in paths:
            site.addsitedir(p)
        sys.path.insert(0, sdk)
        os.chdir(sdk)
        from tests.test_mcp_no_window_512 import _start
        from agentnode_sdk.runtimes import mcp_runner as R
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
        before = visible()
        p = _start([sys.argv[1], sys.argv[2], "hold"])
        new = set()
        for _ in range(20):
            time.sleep(0.1)
            new |= {c for h, c in visible().items() if h not in before and c in CLASSES}
        p.stop(timeout=1)
        json.dump({"console": bool(ctypes.WinDLL("kernel32").GetConsoleWindow()), "new": sorted(new),
                   "runner": R.__file__}, open(sys.argv[3], "w"))
    """), encoding="utf-8")
    r = subprocess.run([str(base), "-I", str(helper), sys.executable, str(_server(tmp_path)), str(out), str(SDK),
                        json.dumps(sitepk)], cwd=str(SDK), creationflags=subprocess.DETACHED_PROCESS,
                       stdin=subprocess.DEVNULL, timeout=120, capture_output=True)
    assert r.returncode == 0 and out.is_file(), (r.returncode, r.stderr[-2000:])
    got = json.loads(out.read_text())
    assert got["console"] is False, "the helper parent must have no console: %s" % got
    assert pathlib.Path(got["runner"]).resolve().parents[2] == SDK, got["runner"]
    assert got["new"] == [], "#512: an MCP server started from a parent without a console opened visible console/" \
        "terminal windows: %s" % got["new"]


@pytest.mark.parametrize("mode", ["eof", "hold"])
def test_w3_stop_ends_the_server_without_a_console(tmp_path, mode):
    p = _start([sys.executable, str(_server(tmp_path)), mode])
    proc = p._process
    assert proc.poll() is None
    p.stop(timeout=1)
    assert proc.poll() is not None, "#512: stop() left the MCP server running (%s)" % mode
