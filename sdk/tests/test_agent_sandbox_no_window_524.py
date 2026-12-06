"""#524 (measurement T-1565): the sandbox volume check before a sandboxed agent run must not open a visible console
window.

agent_sandbox.run_agent_sandboxed checks the agent volume with ``subprocess.run([runtime, "volume", "inspect", vol],
capture_output=True, timeout=10)`` before every sandboxed agent run. docker/podman are console programs: from a
parent without a console -- a GUI host (pythonw) or a console program without a console (a service, a piped MCP
server) -- Windows gives the check a NEW console, on Windows 11 a visible Windows Terminal window (T-1565: P1 and P2
without the flag a window, with CREATE_NO_WINDOW none, same course). The check only reads the return code.

W1 the volume check passes CREATE_NO_WINDOW (subprocess.run stand-in).
W2 for real: a console program without a console runs run_agent_sandboxed (stub backend, audit/config isolated, the
   runtime replaced by a console stand-in -- no container runtime on the test machine); while the check runs no new
   visible console/terminal window appears, and the run goes on to the session start as before.
W3 the check's meaning is unchanged (fail-closed, audited): return code 0 goes on to the session start, non-zero
   refuses with reason "volume_missing", a start failure refuses with "volume_inspect_failed".
W4 where the platform has no CREATE_NO_WINDOW (POSIX), the check passes creationflags 0.
W1/W2 are Windows-only and SKIPPED by name elsewhere. Synthetic entries only; nothing touches the real ~/.agentnode.
"""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import pytest

import agentnode_sdk.config as CFG
from agentnode_sdk.runtimes import agent_sandbox as AS
from agentnode_sdk.sandbox import policy as sandbox_policy
from agentnode_sdk.sandbox import sandbox_volume_name

WIN = pytest.mark.skipif(sys.platform != "win32", reason="console windows and CREATE_NO_WINDOW are Windows-only")
NO_WINDOW = 0x08000000
SDK = pathlib.Path(AS.__file__).resolve().parents[2]
HASH = "sha256:" + "ab" * 32
MARK = "past the volume check"


class _Backend:
    def check_available(self):
        return SimpleNamespace(available=True, backend="docker", reason=None)

    def open_agent_session(self, spec):
        raise RuntimeError(MARK)


@pytest.fixture()
def isolated(monkeypatch):
    audits = []
    monkeypatch.setattr(AS, "_audit_sandbox_run", lambda slug, **kw: audits.append(kw.get("reason")))
    monkeypatch.setattr(CFG, "load_config", lambda *a, **k: {})
    sandbox_policy.set_default_backend(_Backend())
    yield audits
    sandbox_policy.set_default_backend(None)


def _run():
    entry = {"sandboxed": True, "version": "1.0.0", "artifact_hash": HASH, "trust_level": "community",
             "sandbox_volume": sandbox_volume_name("nw-524", "1.0.0", HASH)}
    return AS.run_agent_sandboxed("nw-524", entry, {"entrypoint": "nw_agent_524:run"}, goal="x")


def _fake_run(monkeypatch, returncode=0, exc=None):
    seen = []

    def run(args, **kw):
        seen.append((list(args), kw))
        if exc:
            raise exc
        return SimpleNamespace(returncode=returncode, stdout=b"", stderr=b"")

    monkeypatch.setattr(AS.subprocess, "run", run)
    return seen


def _inspect_calls(seen):
    return [kw for args, kw in seen if args[1:3] == ["volume", "inspect"]]


@WIN
def test_w1_the_volume_check_asks_for_no_window(monkeypatch, isolated):
    seen = _fake_run(monkeypatch)
    r = _run()
    assert MARK in (r.error or ""), r
    calls = _inspect_calls(seen)
    assert len(calls) == 1, seen
    flags = calls[0].get("creationflags", 0)
    assert flags & NO_WINDOW, "#524: the agent volume check passes creationflags %#x -- without CREATE_NO_WINDOW a " \
        "parent without a console opens a visible console window per sandboxed agent run" % flags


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
        import agentnode_sdk.config as CFG
        from agentnode_sdk.runtimes import agent_sandbox as AS
        from agentnode_sdk.sandbox import policy, sandbox_volume_name
        res["runner"] = AS.__file__
        class Backend:
            def check_available(self):
                return SimpleNamespace(available=True, backend="docker", reason=None)
            def open_agent_session(self, spec):
                raise RuntimeError("past the volume check")
        audits = []
        AS._audit_sandbox_run = lambda slug, **kw: audits.append(kw.get("reason"))
        CFG.load_config = lambda *a, **kw: {}
        policy.set_default_backend(Backend())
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
        hsh = "sha256:" + "ab" * 32
        entry = {"sandboxed": True, "version": "1.0.0", "artifact_hash": hsh, "trust_level": "community",
                 "sandbox_volume": sandbox_volume_name("nw-524", "1.0.0", hsh)}
        box = {}
        def go():
            r = AS.run_agent_sandboxed("nw-524", entry, {"entrypoint": "nw_agent_524:run"}, goal="x")
            box["r"] = r.error
        before = visible()
        t = threading.Thread(target=go)
        t.start()
        new = set()
        while t.is_alive():
            time.sleep(0.1)
            new |= {c for hw, c in visible().items() if hw not in before and c in CLASSES}
        t.join()
        res.update(new=sorted(new), result=box.get("r"), starts=starts, audits=audits)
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
    assert MARK in (got["result"] or "") and got["audits"] == ["session_start_failed"], got
    assert got["new"] == [], "#524: the agent volume check from a console program without a console opened " \
        "visible console/terminal windows: %s" % got["new"]


@pytest.mark.parametrize("rc, exc, error, reason", [
    (0, None, MARK, "session_start_failed"),
    (1, None, "volume missing", "volume_missing"),
    (0, FileNotFoundError("no docker"), "Could not verify sandbox volume", "volume_inspect_failed"),
])
def test_w3_the_check_keeps_its_meaning(monkeypatch, isolated, rc, exc, error, reason):
    _fake_run(monkeypatch, returncode=rc, exc=exc)
    r = _run()
    assert r.success is False and error in (r.error or ""), r
    assert isolated == [reason], isolated


def test_w4_without_the_constant_the_check_passes_no_flags(monkeypatch, isolated):
    monkeypatch.delattr(subprocess, "CREATE_NO_WINDOW", raising=False)
    seen = _fake_run(monkeypatch)
    _run()
    calls = _inspect_calls(seen)
    assert len(calls) == 1 and calls[0].get("creationflags", 0) == 0, "#524: creationflags %#x on a platform " \
        "without CREATE_NO_WINDOW -- Popen refuses creationflags there" % calls[0].get("creationflags", 0)
