"""#521 (measurement T-1549): the sandbox volume check of a container tool run must not open a visible console window.

python_runner._run_container checks the pack volume with ``subprocess.run([runtime, "volume", "inspect", vol],
capture_output=True, timeout=10)`` before every container tool run. docker/podman are console programs: from a parent
without a console -- a GUI host (pythonw) or a console program without a console (a service, a piped MCP server) --
Windows gives the check a NEW console, on Windows 11 a visible Windows Terminal window (T-1549: P1 and P2 without the
flag a window, with CREATE_NO_WINDOW none, same course). The check only reads the return code through pipes.

W1 the volume check passes CREATE_NO_WINDOW (subprocess.run stand-in).
W2 for real: a console program without a console runs _run_container (stub backend, the runtime replaced by a console
   stand-in -- there is no container runtime on the test machine); while the check runs no new visible console/
   terminal window appears, and the run goes on past the check as before.
W3 the check's meaning is unchanged: return code 0 goes on, non-zero asks for a reinstall, a start failure reports
   "Could not verify sandbox volume" -- never a host fallback.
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

from agentnode_sdk.runtimes import python_runner as PR
from agentnode_sdk.sandbox import policy as sandbox_policy
from agentnode_sdk.sandbox import sandbox_volume_name

WIN = pytest.mark.skipif(sys.platform != "win32", reason="console windows and CREATE_NO_WINDOW are Windows-only")
NO_WINDOW = 0x08000000
SDK = pathlib.Path(PR.__file__).resolve().parents[2]
HASH = "sha256:" + "ab" * 32


class _Stop(Exception):
    pass


class _Backend:
    def check_available(self):
        return SimpleNamespace(available=True, backend="docker", reason=None)

    def build_process_spec(self, *a, **kw):
        raise _Stop("past the volume check")


def _entry():
    return {"sandboxed": True, "sandbox_volume": sandbox_volume_name("nw-521", "1.0.0", HASH), "version": "1.0.0",
            "artifact_hash": HASH, "entrypoint": "nw_tool_521:run"}


@pytest.fixture()
def stub_backend():
    sandbox_policy.set_default_backend(_Backend())
    yield
    sandbox_policy.set_default_backend(None)


def _fake_run(monkeypatch, returncode=0, exc=None):
    seen = []

    def run(args, **kw):
        seen.append((list(args), kw))
        if exc:
            raise exc
        return SimpleNamespace(returncode=returncode, stdout=b"", stderr=b"")

    monkeypatch.setattr(PR.subprocess, "run", run)
    return seen


def _inspect_calls(seen):
    return [kw for args, kw in seen if args[1:3] == ["volume", "inspect"]]


@WIN
def test_w1_the_volume_check_asks_for_no_window(monkeypatch, stub_backend):
    seen = _fake_run(monkeypatch)
    with pytest.raises(_Stop):
        PR._run_container("nw-521", "run", {}, 30.0, _entry())
    calls = _inspect_calls(seen)
    assert len(calls) == 1, seen
    flags = calls[0].get("creationflags", 0)
    assert flags & NO_WINDOW, "#521: the volume check passes creationflags %#x -- without CREATE_NO_WINDOW a parent " \
        "without a console opens a visible console window per container tool run" % flags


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
        from agentnode_sdk.runtimes import python_runner as PR
        from agentnode_sdk.sandbox import policy, sandbox_volume_name
        res["runner"] = PR.__file__
        class Stop(Exception):
            pass
        class Backend:
            def check_available(self):
                return SimpleNamespace(available=True, backend="docker", reason=None)
            def build_process_spec(self, *a, **kw):
                raise Stop("past the volume check")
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
        h = "sha256:" + "ab" * 32
        entry = {"sandboxed": True, "sandbox_volume": sandbox_volume_name("nw-521", "1.0.0", h), "version": "1.0.0",
                 "artifact_hash": h, "entrypoint": "nw_tool_521:run"}
        box = {}
        def go():
            try:
                box["r"] = repr(PR._run_container("nw-521", "run", {}, 30.0, entry))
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
    assert got["result"] == "STOP past the volume check", got
    assert got["new"] == [], "#521: the volume check from a console program without a console opened visible " \
        "console/terminal windows: %s" % got["new"]


@pytest.mark.parametrize("rc, exc, expect", [
    (0, None, "stop"),
    (1, None, "Reinstall this toolpack"),
    (0, FileNotFoundError("no docker"), "Could not verify sandbox volume"),
])
def test_w3_the_check_keeps_its_meaning(monkeypatch, stub_backend, rc, exc, expect):
    _fake_run(monkeypatch, returncode=rc, exc=exc)
    if expect == "stop":
        with pytest.raises(_Stop):
            PR._run_container("nw-521", "run", {}, 30.0, _entry())
        return
    result, error, timed_out = PR._run_container("nw-521", "run", {}, 30.0, _entry())
    assert result is None and timed_out is False and expect in error, (result, error, timed_out)


def test_w4_without_the_constant_the_check_passes_no_flags(monkeypatch, stub_backend):
    monkeypatch.delattr(subprocess, "CREATE_NO_WINDOW", raising=False)
    seen = _fake_run(monkeypatch)
    with pytest.raises(_Stop):
        PR._run_container("nw-521", "run", {}, 30.0, _entry())
    calls = _inspect_calls(seen)
    assert len(calls) == 1 and calls[0].get("creationflags", 0) == 0, "#521: creationflags %#x on a platform " \
        "without CREATE_NO_WINDOW -- Popen refuses creationflags there" % calls[0].get("creationflags", 0)
