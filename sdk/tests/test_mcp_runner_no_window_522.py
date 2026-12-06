"""#522 (measurement T-1557): the sandbox volume check before a preinstalled MCP starts must not open a visible
console window.

MCPServerProcess._verify_preinstall checks the sealed volume with ``_sp.run([runtime, "volume", "inspect", vol],
capture_output=True, timeout=10)`` (gate d) before every preinstalled MCP launch. docker/podman are console programs:
from a parent without a console -- a GUI host (pythonw) or a console program without a console (a service, a piped
MCP server) -- Windows gives the check a NEW console, on Windows 11 a visible Windows Terminal window (T-1557: P1 and
P2 without the flag a window, with CREATE_NO_WINDOW none, same course). The check only reads the return code.

W1 the volume check passes CREATE_NO_WINDOW (subprocess.run stand-in).
W2 for real: a console program without a console runs _verify_preinstall (gates a-c and e stubbed, a stub backend,
   the runtime replaced by a console stand-in -- no container runtime on the test machine); while the check runs no
   new visible console/terminal window appears, and the run goes on to gate e as before.
W3 the check's meaning is unchanged (fail-closed): return code 0 goes on to gate e, non-zero raises "missing --
   reinstall required", a start failure raises "could not verify sandbox volume".
W4 where the platform has no CREATE_NO_WINDOW (POSIX), the check passes creationflags 0.
W1/W2 are Windows-only and SKIPPED by name elsewhere. Synthetic entries only.
"""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import pytest

import agentnode_sdk.lock_integrity as LI
import agentnode_sdk.sandbox.mcp_preinstall as MP
from agentnode_sdk.runtimes import mcp_runner
from agentnode_sdk.runtimes.mcp_runner import MCPServerProcess

WIN = pytest.mark.skipif(sys.platform != "win32", reason="console windows and CREATE_NO_WINDOW are Windows-only")
NO_WINDOW = 0x08000000
SDK = pathlib.Path(mcp_runner.__file__).resolve().parents[2]
VOL = "agentnode-mcp-nw-522-1.0.0-000000000000"


class _Stop(Exception):
    pass


class _Backend:
    def check_available(self):
        return SimpleNamespace(available=True, backend="docker", reason=None)


@pytest.fixture()
def gates(monkeypatch):
    """Gates a-c pass synthetically; gate e stops with a marker (it would start a verifier container)."""
    monkeypatch.setattr(LI, "verify_entry", lambda slug, entry: SimpleNamespace(status="verified"))
    monkeypatch.setattr(MP, "validate_preinstall_fields", lambda slug, ver, entry: SimpleNamespace(
        volume=VOL, artifact_hash="sha256:" + "ab" * 32, manager="npm"))

    def stop(backend, volume, expected_hash):
        raise _Stop("gate e reached")
    monkeypatch.setattr(MP, "verify_volume_content", stop)


def _verify():
    me = SimpleNamespace(entry={"version": "1.0.0"}, slug="nw-522")
    return MCPServerProcess._verify_preinstall(me, _Backend())


def _fake_run(monkeypatch, returncode=0, exc=None):
    seen = []

    def run(args, **kw):
        seen.append((list(args), kw))
        if exc:
            raise exc
        return SimpleNamespace(returncode=returncode, stdout=b"", stderr=b"")

    monkeypatch.setattr(mcp_runner.subprocess, "run", run)
    return seen


def _inspect_calls(seen):
    return [kw for args, kw in seen if args[1:3] == ["volume", "inspect"]]


@WIN
def test_w1_the_volume_check_asks_for_no_window(monkeypatch, gates):
    seen = _fake_run(monkeypatch)
    with pytest.raises(_Stop):
        _verify()
    calls = _inspect_calls(seen)
    assert len(calls) == 1, seen
    flags = calls[0].get("creationflags", 0)
    assert flags & NO_WINDOW, "#522: the preinstall volume check passes creationflags %#x -- without " \
        "CREATE_NO_WINDOW a parent without a console opens a visible console window per MCP launch" % flags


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
        from types import SimpleNamespace
        sdk, out, sitepk = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
        k = ctypes.WinDLL("kernel32")
        k.GetConsoleWindow.restype = w.HWND
        res = {"console": bool(k.GetConsoleWindow())}
        for p in sitepk:
            site.addsitedir(p)
        sys.path.insert(0, sdk)
        import agentnode_sdk.lock_integrity as LI
        import agentnode_sdk.sandbox.mcp_preinstall as MP
        from agentnode_sdk.runtimes import mcp_runner
        res["runner"] = mcp_runner.__file__
        class Stop(Exception):
            pass
        class Backend:
            def check_available(self):
                return SimpleNamespace(available=True, backend="docker", reason=None)
        LI.verify_entry = lambda slug, entry: SimpleNamespace(status="verified")
        MP.validate_preinstall_fields = lambda slug, ver, entry: SimpleNamespace(
            volume="agentnode-mcp-nw-522-1.0.0-000000000000", artifact_hash="sha256:" + "ab" * 32, manager="npm")
        def stop(backend, volume, expected_hash):
            raise Stop("gate e reached")
        MP.verify_volume_content = stop
        real_popen, starts = subprocess.Popen, []
        def standin(args, *a, **kw):            # no container runtime here: same start, console stand-in program
            starts.append([str(x) for x in args][:3])
            return real_popen([sys.executable, "-c", "import time; time.sleep(2.5)"], *a, **kw)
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
            try:
                me = SimpleNamespace(entry={"version": "1.0.0"}, slug="nw-522")
                box["r"] = repr(mcp_runner.MCPServerProcess._verify_preinstall(me, Backend()))
            except Stop as exc:
                box["r"] = "STOP " + str(exc)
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
    assert got["starts"] == [["docker", "volume", "inspect"]], got
    assert got["result"] == "STOP gate e reached", got
    assert got["new"] == [], "#522: the preinstall volume check from a console program without a console opened " \
        "visible console/terminal windows: %s" % got["new"]


@pytest.mark.parametrize("rc, exc, expect", [
    (0, None, "gate e reached"),
    (1, None, "missing"),
    (0, FileNotFoundError("no docker"), "could not verify sandbox volume"),
])
def test_w3_the_check_keeps_its_meaning(monkeypatch, gates, rc, exc, expect):
    _fake_run(monkeypatch, returncode=rc, exc=exc)
    if expect == "gate e reached":
        with pytest.raises(_Stop, match=expect):
            _verify()
        return
    with pytest.raises(MP.PreinstallError, match=expect):
        _verify()


def test_w4_without_the_constant_the_check_passes_no_flags(monkeypatch, gates):
    monkeypatch.delattr(subprocess, "CREATE_NO_WINDOW", raising=False)
    seen = _fake_run(monkeypatch)
    with pytest.raises(_Stop):
        _verify()
    calls = _inspect_calls(seen)
    assert len(calls) == 1 and calls[0].get("creationflags", 0) == 0, "#522: creationflags %#x on a platform " \
        "without CREATE_NO_WINDOW -- Popen refuses creationflags there" % calls[0].get("creationflags", 0)
