"""#526 (measurement T-1581): the image probe of the container backend must not open a visible console window.

ContainerBackend._image_present probes the pinned image with ``subprocess.run([path, "image", "inspect", image],
capture_output=True, timeout=_PROBE_TIMEOUT)`` -- part of check_available(), i.e. before sandboxed work. docker/podman are console
programs: from a parent without a console -- a GUI host (pythonw) or a console program without a console (a service,
a piped MCP server) -- Windows gives the probe a NEW console, on Windows 11 a visible Windows Terminal window (T-1581:
P1 and P2 without the flag a window, with CREATE_NO_WINDOW none, same result). The probe only reads the return code.

W1 the image probe passes CREATE_NO_WINDOW (subprocess.run stand-in).
W2 for real: a console program without a console runs the probe (the runtime replaced by a console stand-in -- no
   container runtime on the test machine); while it runs no new visible console/terminal window appears, and the
   probe still answers True.
W3 the probe's meaning is unchanged: return code 0 -> True, non-zero -> False, a start failure -> False.
W4 where the platform has no CREATE_NO_WINDOW (POSIX), the probe passes creationflags 0.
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
    return CB.ContainerBackend(runtime="docker")._image_present("docker")


def _fake_run(monkeypatch, returncode=0, exc=None):
    seen = []

    def run(args, **kw):
        seen.append((list(args), kw))
        if exc:
            raise exc
        return SimpleNamespace(returncode=returncode, stdout=b"", stderr=b"")

    monkeypatch.setattr(CB.subprocess, "run", run)
    return seen


def _image_calls(seen):
    return [kw for args, kw in seen if args[1:3] == ["image", "inspect"]]


@WIN
def test_w1_the_image_probe_asks_for_no_window(monkeypatch):
    seen = _fake_run(monkeypatch)
    assert _probe() is True
    calls = _image_calls(seen)
    assert len(calls) == 1, seen
    flags = calls[0].get("creationflags", 0)
    assert flags & NO_WINDOW, "#526: the image probe passes creationflags %#x -- without CREATE_NO_WINDOW a parent " \
        "without a console opens a visible console window per availability check" % flags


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
            box["r"] = CB.ContainerBackend(runtime="docker")._image_present("docker")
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
    assert got["starts"] == [["docker", "image", "inspect"]], got
    assert got["result"] is True, got
    assert got["new"] == [], "#526: the image probe from a console program without a console opened visible " \
        "console/terminal windows: %s" % got["new"]


@pytest.mark.parametrize("rc, exc, expected", [
    (0, None, True),
    (1, None, False),
    (0, FileNotFoundError("no docker"), False),
])
def test_w3_the_probe_keeps_its_meaning(monkeypatch, rc, exc, expected):
    _fake_run(monkeypatch, returncode=rc, exc=exc)
    assert _probe() is expected


def test_w4_without_the_constant_the_probe_passes_no_flags(monkeypatch):
    monkeypatch.delattr(subprocess, "CREATE_NO_WINDOW", raising=False)
    seen = _fake_run(monkeypatch)
    _probe()
    calls = _image_calls(seen)
    assert len(calls) == 1 and calls[0].get("creationflags", 0) == 0, "#526: creationflags %#x on a platform " \
        "without CREATE_NO_WINDOW -- Popen refuses creationflags there" % calls[0].get("creationflags", 0)
