"""#525 on main (measurement T-1655): the runtime helper of the container backend must not open a visible console window.

On main every runtime question of ContainerBackend goes through ONE helper, ``_run_runtime(argv)`` =
``subprocess.run(argv, capture_output=True, text=True, timeout=...)``: the daemon probe (``info``, the old #525 site),
the engine facts (``info --format``), and after EVERY container run the identity/state questions (``inspect``) and the
removal (``rm -f``). docker/podman are console programs: from a parent without a console -- a GUI host (pythonw) or a
console program without a console (a service, a piped MCP server) -- Windows gives each of them a NEW console, on
Windows 11 a visible Windows Terminal window (T-1655: P1 and P2 without the flag a window, with CREATE_NO_WINDOW none,
same answer). All output is captured, so the flag changes no visible output.

W1 the helper passes CREATE_NO_WINDOW, for the daemon probe and for any other runtime question (subprocess.run stand-in).
W2 for real: a console program without a console runs the daemon probe (the runtime replaced by a console stand-in --
   no container runtime on the test machine); while it runs no new visible console/terminal window appears, and the
   probe still answers (True, "").
W3 the helper's meaning is unchanged: capture_output/text/timeout are passed as before, a start failure returns None;
   the probe still reads rc 0 as usable, non-zero as unusable with what the runtime said, None as no answer.
W4 where the platform has no CREATE_NO_WINDOW (POSIX), the helper passes creationflags 0.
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

WIN = pytest.mark.skipif(sys.platform != "win32", reason="console windows and CREATE_NO_WINDOW are Windows-only")
NO_WINDOW = 0x08000000
SDK = pathlib.Path(CB.__file__).resolve().parents[2]


def _probe():
    return CB.ContainerBackend(runtime="docker")._runtime_ok("docker")


def _fake_run(monkeypatch, returncode=0, out="", err="", exc=None):
    seen = []

    def run(args, **kw):
        seen.append((list(args), kw))
        if exc:
            raise exc
        return SimpleNamespace(returncode=returncode, stdout=out, stderr=err)

    monkeypatch.setattr(CB.subprocess, "run", run)
    return seen


@WIN
def test_w1_the_runtime_helper_asks_for_no_window(monkeypatch):
    for argv in (["docker", "info"], ["docker", "inspect", "--format", "{{.Id}}", "x"]):
        seen = _fake_run(monkeypatch)
        assert CB._run_runtime(argv) is not None
        assert len(seen) == 1 and seen[0][0] == argv, seen
        flags = seen[0][1].get("creationflags", 0)
        assert flags & NO_WINDOW, "#525: the runtime helper passes creationflags %#x for %s -- without " \
            "CREATE_NO_WINDOW a parent without a console opens a visible console window per runtime question" % (
                flags, argv[1])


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
        res["runner"] = CB.__file__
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
            box["r"] = list(CB.ContainerBackend(runtime="docker")._runtime_ok("docker"))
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
    assert got["starts"] == [["docker", "info"]], got
    assert got["result"] == [True, ""], got
    assert got["new"] == [], "#525: the runtime helper from a console program without a console opened visible " \
        "console/terminal windows: %s" % got["new"]


def test_w3_the_helper_passes_capture_text_and_timeout(monkeypatch):
    seen = _fake_run(monkeypatch)
    CB._run_runtime(["docker", "rm", "-f", "x"], timeout=7)
    kw = seen[0][1]
    assert (kw.get("capture_output"), kw.get("text"), kw.get("timeout")) == (True, True, 7), kw
    seen2 = _fake_run(monkeypatch)
    CB._run_runtime(["docker", "info"])
    assert seen2[0][1].get("timeout") == CB._PROBE_TIMEOUT


def test_w3_a_start_failure_is_no_answer(monkeypatch):
    _fake_run(monkeypatch, exc=FileNotFoundError("no docker"))
    assert CB._run_runtime(["docker", "info"]) is None


@pytest.mark.parametrize("rc, out, err, exc, expected", [
    (0, "", "", None, (True, "")),
    (1, "", "permission denied", None, (False, "permission denied")),
    (0, "", "", FileNotFoundError("no docker"), (False, "the runtime did not answer within the probe timeout")),
])
def test_w3_the_probe_keeps_its_meaning(monkeypatch, rc, out, err, exc, expected):
    _fake_run(monkeypatch, returncode=rc, out=out, err=err, exc=exc)
    assert _probe() == expected


def test_w4_without_the_constant_the_helper_passes_no_flags(monkeypatch):
    monkeypatch.delattr(subprocess, "CREATE_NO_WINDOW", raising=False)
    seen = _fake_run(monkeypatch)
    CB._run_runtime(["docker", "info"])
    assert len(seen) == 1 and seen[0][1].get("creationflags", 0) == 0, "#525: creationflags %#x on a platform " \
        "without CREATE_NO_WINDOW -- Popen refuses creationflags there" % seen[0][1].get("creationflags", 0)
