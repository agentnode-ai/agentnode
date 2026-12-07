"""ContainerBackend: docker/podman detection + hardened command wrapping.

P0.1 implements detection (`check_available`, cached, no image pull) and the pure
`wrap_command` (argv construction). It does NOT execute anything —
`run_process`/`run_mcp_process` are P0.3/P0.2.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid

from dataclasses import replace

from agentnode_sdk.sandbox.agent_session import AgentSandboxSession
from agentnode_sdk.sandbox.backend import SandboxBackend
from agentnode_sdk.sandbox.types import (
    ProcessSpec,
    SandboxAvailability,
    SandboxContainmentError,
    SandboxRequiredError,
)

# Stage 3B-2a: a valid env-var NAME for name-only secret pass-through (`--env NAME`).
_ENV_PASSTHROUGH_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _is_placeholder(image: str) -> bool:
    """A digest of all zeroes is the marker for a build with no activated image."""
    tail = (image or "").rsplit(":", 1)[-1]
    return bool(tail) and set(tail) == {"0"}


def sandbox_volume_name(slug: str, version: str | None, artifact_hash: str | None) -> str:
    """Deterministic per-pack-version sandbox volume name.

    ``agentnode-pack-<slug>-<version>-<artifact_hash_short>`` — sanitized to the
    docker/podman volume-name charset. The hash short ties the cache to the EXACT
    verified artifact, so a different artifact (even same slug+version) yields a
    different volume and can never silently reuse a stale build. The run path
    recomputes this name from the lockfile fields and compares before trusting a
    volume (see ``python_runner._run_container``).
    """
    short = (artifact_hash or "").split(":")[-1][:8] or "nohash"
    base = re.sub(r"[^a-zA-Z0-9_.-]", "-", f"{slug}-{version or '0'}").strip("-._") or "pack"
    return f"agentnode-pack-{base}-{short}"


def mcp_sandbox_volume_name(
    slug: str, version: str | None, manager: str, package: str, pkg_version: str
) -> str:
    """Deterministic per-MCP-preinstall sandbox volume name (Stage 4A).

    ``agentnode-mcp-<slug>-<version>-<ident12>`` where ``ident12`` is a sha256 over
    slug+version+manager+package+pkg_version. The name is **descriptor-bound** (those
    inputs) — a different descriptor never reuses another's volume. The built-tree
    CONTENT is bound separately via the sealed ``mcp_preinstall.artifact_hash``; the
    run-time content↔hash verification is Stage 4B. Mirrors ``sandbox_volume_name``.
    """
    ident = f"{slug}|{version or '0'}|{manager}|{package}|{pkg_version}"
    short = hashlib.sha256(ident.encode("utf-8")).hexdigest()[:12]
    base = re.sub(r"[^a-zA-Z0-9_.-]", "-", f"{slug}-{version or '0'}").strip("-._")[:40] or "mcp"
    return f"agentnode-mcp-{base}-{short}"

# Pinned base image, by DIGEST (never a tag, never :latest, never auto-pull).
# ACTIVATED 2026-06-03: built on the Hetzner host, pushed to GHCR, and pinned here
# in the SAME state where routing is already active (P0.2/P0.3) — the guardrail.
# The image is acquired only by an explicit `agentnode sandbox pull` (no auto-pull);
# if it is absent/unpullable on a host, `_image_present()` -> `check_available()`
# stays False and community execution remains fail-closed (never a host fallback).
# Build/push/pin procedure + reproducible-build note: sdk/sandbox-image/README.md.
_BASE_IMAGE = (
    "ghcr.io/agentnode-ai/sandbox@sha256:"
    "6c77561965dc9e98ed9cd0437c4de9aa9171cd3753ae9f11672450ce3125c80f"
)

def ask_the_runtime_for_no_kernel_tunables(home: str = "") -> str:
    """Make sure this account's podman asks for no sysctl. Returns the path written, or "".

    WHY THIS IS IN THE CODE AND NOT ONLY IN THE INSTALLER. Podman sets
    `net.ipv4.ping_group_range` on every rootless container by default, and crun writes it
    inside the container's network namespace. The worker unit runs with
    `ProtectKernelTunables=yes`, which mounts /proc/sys read-only for the service and for
    everything it spawns, so that write fails with EROFS and NO container starts -- including
    the one that proves the memory ceiling binds. The worker then refuses, correctly, and a
    rebooted host never comes back.

    The installer writes this file too. That is not enough, and the pair proved it: a host
    that is UPGRADED rather than installed never receives it, and upgrading is how an
    existing deployment gets a fix. A fix that only reaches new installations is not
    delivered. So the property travels with the code, which is what an upgrade does carry.

    Written only when absent. An operator who has their own containers.conf keeps it; if
    theirs leaves the sysctl in place the ceiling proof fails and names it, which is the
    fail-closed end of this rather than a surprise edit to somebody else's file.
    """
    import os

    where = os.path.join(home or os.path.expanduser("~"), ".config", "containers")
    path = os.path.join(where, "containers.conf")
    try:
        if os.path.exists(path):
            return ""
        os.makedirs(where, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(
                "# Written by the worker itself, because an upgrade carries code and not\n"
                "# installer steps. Podman sets net.ipv4.ping_group_range on every rootless\n"
                "# container; crun writes it inside the container's network namespace; and\n"
                "# this service runs with ProtectKernelTunables=yes, which makes /proc/sys\n"
                "# read-only for it and everything it spawns. Emptying the list removes the\n"
                "# write. What it costs is unprivileged ping inside a sandbox that has no\n"
                "# network at all; what it keeps is the unit's hardening.\n"
                "[containers]\n"
                "default_sysctls = []\n")
        os.chmod(path, 0o600)
        return path
    except OSError:
        # Deliberately not fatal here. If it could not be written, the ceiling proof a few
        # lines later fails and names the reason, which is a better place to refuse from
        # than this one -- and refusing here would stop a worker whose operator had made
        # their own arrangements that work.
        return ""


def recover_a_runtime_that_lost_its_namespace(runtime: str = "podman", home: str = "") -> bool:
    """Ask a rootless runtime to rebuild the user namespace its stored state refers to.

    WHAT THIS IS FOR, and it is narrow. Rootless podman keeps state that refers to the user
    namespace and runtime directory of the boot it was created in. After a reboot that state
    is stale, and the FIRST attempt to create a container fails:

        crun: mount `proc` to `proc`: Operation not permitted: OCI permission denied

    Measured on the pair, and measured carefully: it is not the unit's hardening. Every one
    of `ProtectProc`, `ProtectKernelTunables`, `ProtectSystem` and `PrivateTmp` was relaxed
    on the real unit, one at a time, and it failed identically with each. `podman system
    migrate` fixed it, and the worker came up and its ceiling bound.

    `podman system migrate` is the documented remedy and it is idempotent. It is run only
    when a container could not be STARTED AT ALL -- never when one started and the ceiling
    failed to bind, because that is a different fault and recovering from it would be
    papering over exactly what the proof exists to catch.
    """
    import os
    import subprocess

    if os.path.basename(str(runtime or "")) != "podman":
        return False
    environment = dict(os.environ)
    if home:
        environment["HOME"] = home
    try:
        done = subprocess.run([runtime, "system", "migrate"], capture_output=True,
                              text=True, timeout=120, env=environment, cwd="/")
        return done.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


# Hardened flags, mirrored from backend/app/verification/sandbox.py (proven recipe).
# Never --privileged; never mount the docker socket.
_HARDENED_FLAGS = [
    "--rm",
    "--read-only",
    "--cap-drop=ALL",
    "--security-opt=no-new-privileges",
    "--user", "1000:1000",
    "--pids-limit", "256",
    "--memory", "512m",
    # EM-3B-R1/R2. `--memory` alone is not a ceiling: with no `--memory-swap`, the runtime grants
    # a swap allowance of twice the memory limit, and the conformance suite watched a 768 MiB
    # allocation finish with exit code 0 under a 512 MiB "limit". Equal values mean the total of
    # memory AND swap is the limit, which is the only form of it a payload cannot walk around.
    "--memory-swap", "512m",
    "--cpus", "1",
]

def _with_job_ceilings(flags: list, limits: dict) -> list:
    """The hardened flags with a job's OWN memory (memory and memory-swap equal) and CPU ceilings, when the spec
    names them (`memory_mb`, `cpus`; local-worker DECISION-0002 -- only a dial-back worker sets them). Absent keys:
    the flags exactly as they are. A value that is not a positive number is refused, never passed on."""
    out = list(flags)
    if "memory_mb" in limits:
        mb = int(limits["memory_mb"])
        if mb <= 0:
            raise SandboxRequiredError("a memory ceiling is a positive number of MiB")
        for flag in ("--memory", "--memory-swap"):
            out[out.index(flag) + 1] = "%dm" % mb
    if "cpus" in limits:
        cpus = float(limits["cpus"])
        if not cpus > 0:
            raise SandboxRequiredError("a CPU ceiling is a positive number of cores")
        out[out.index("--cpus") + 1] = "%g" % cpus
    return out


_PROBE_TIMEOUT = 5  # seconds; check_available must stay fast (no long ops, no pull)

# EM3B-R1-REVIEW-0003 / F1. "The container is gone" and "I could not find out" are different
# answers, and a boolean cannot hold both. A runtime says a container is absent in one specific
# way; anything else -- no answer, an empty answer, an error that is not that one -- is unknown,
# and unknown must never be read as absent.
PRESENT, ABSENT, UNKNOWN = "present", "absent", "unknown"
_NO_SUCH = re.compile(r"no such (object|container|image)|error: no such", re.I)
_CLIENT_REAP_TIMEOUT = 10   # how long the runtime client gets to die after being killed
_KILL_TIMEOUT = 30          # how long the runtime gets to remove the container
_REAP_TIMEOUT = 30          # how long the container gets to disappear afterwards


def _run_runtime(argv: list, timeout: float = _PROBE_TIMEOUT):
    """Run a runtime command, or return None if it could not be run at all."""
    try:
        # #525: every runtime question (info, inspect, rm -f) goes through here; from a parent without a
        # console (GUI host, service, piped MCP server) a console program would get a visible console
        # window per call (T-1655). All output is captured. 0 on POSIX.
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:                                              # noqa: BLE001 - deliberate
        return None


def _remove_quietly(path: str, directory: str) -> None:
    for target, remover in ((path, os.unlink), (directory, os.rmdir)):
        try:
            remover(target)
        except OSError:
            pass


#: Whose a status number is, when this backend keeps one beside a reason. Named once, here,
#: rather than spelled at each place that writes it. `EM3C-E8-RECORD-0001`.
CONTAINER_PLATFORM = "linux-container"


class ContainerBackend(SandboxBackend):
    #: What this backend's numbers belong to, for a record that keeps one.
    native_platform = CONTAINER_PLATFORM

    def __init__(self, runtime: str | None = None, image: str = _BASE_IMAGE) -> None:
        self._runtime = runtime          # force a runtime (tests); else auto-detect
        self._image = image
        self._cached: SandboxAvailability | None = None

    # -- detection -----------------------------------------------------------

    def check_available(self, force: bool = False) -> SandboxAvailability:
        """Cached probe. ``force`` re-asks, which is what a re-check after a fix needs."""
        if self._cached is None or force:
            self._cached = self._probe()
        return self._cached

    def _probe(self) -> SandboxAvailability:
        candidates = [self._runtime] if self._runtime else ["docker", "podman"]
        # The first runtime that is INSTALLED is not the first runtime that WORKS. On a host with
        # both, an account that deliberately has no access to docker -- which is what a worker
        # account should look like, since the docker group is root-equivalent -- would have
        # docker found, its daemon unreachable, and podman never tried. What was installed first
        # is not a reason to stop looking.
        #
        # The first failure is what gets reported if nothing works, because "docker's daemon is
        # not reachable" is more use to an operator than "no runtime", and none of this makes
        # anything available that was not: if every candidate fails, this still refuses.
        first_failure = None
        for rt in candidates:
            path = shutil.which(rt)
            if not path:
                continue
            ok, probe_error = self._runtime_ok(path)
            if not ok:
                if first_failure is None:
                    first_failure = SandboxAvailability(
                        available=False, backend=rt,
                        reason=f"{rt} found but its daemon is not reachable",
                        executable_path=path, daemon_ok=False, probe_error=probe_error,
                    )
                continue
            engine_os, mem_ok = self._engine_facts(path)
            if mem_ok is not True:
                # EM3B-R1-REVIEW-0001 / F2. An engine that cannot account for swap does not hold
                # the declared memory ceiling, whatever the flags say. Running community code
                # under a ceiling that may not bind is running it under no ceiling, so this is
                # fail-closed rather than a note in a report.
                return SandboxAvailability(
                    available=False, backend=rt,
                    reason=(f"{rt} cannot enforce the declared memory ceiling "
                            f"(memory_limit_enforceable={mem_ok!r})"),
                    executable_path=path, daemon_ok=True, engine_os=engine_os,
                    memory_limit_enforceable=mem_ok,
                )
            if engine_os not in ("", "linux"):
                return SandboxAvailability(
                    available=False, backend=rt,
                    reason=f"{rt} is running {engine_os} containers; the pinned image needs linux",
                    executable_path=path, daemon_ok=True, engine_os=engine_os,
                    memory_limit_enforceable=mem_ok,
                )
            image_ok = self._image_present(path)
            return SandboxAvailability(
                available=image_ok, backend=rt,
                reason="" if image_ok else "sandbox image not present (pull required)",
                executable_path=path, daemon_ok=True,
                image_available=image_ok, image_digest=self._image,
                engine_os=engine_os, memory_limit_enforceable=mem_ok,
            )
        if first_failure is not None:
            return first_failure
        return SandboxAvailability(
            available=False, backend="none",
            reason="no container runtime (docker or podman) found on PATH",
        )

    def _runtime_ok(self, path: str) -> tuple[bool, str]:
        """(usable, what it said). EM-3B-R1/R3: the message is what tells a permission problem
        apart from a stopped daemon, and the old boolean threw it away."""
        r = _run_runtime([path, "info"])
        if r is None:
            return False, "the runtime did not answer within the probe timeout"
        if r.returncode == 0:
            return True, ""
        return False, ((r.stderr or "") + (r.stdout or "")).strip()[:400]

    def _engine_facts(self, path: str) -> tuple[str, bool | None]:
        """(container OS, whether this engine reports it can hold a memory AND swap ceiling).

        EM-3B-R1/R2: an engine that cannot account for swap cannot enforce the ceiling this
        backend asks for. That is recorded rather than assumed, so a conformance report can say
        so instead of resting on the flag having been passed.
        """
        r = _run_runtime([path, "info", "--format", "{{.OSType}}|{{.MemoryLimit}}|{{.SwapLimit}}"])
        engine_os = ""
        if r is not None and r.returncode == 0:
            parts = (r.stdout or "").strip().split("|")
            engine_os = parts[0].strip().lower() if parts else ""
            if len(parts) >= 3:
                mem, swap = parts[1].strip().lower(), parts[2].strip().lower()
                if mem in ("true", "false") and swap in ("true", "false"):
                    return engine_os, (mem == "true" and swap == "true")
        # A question asked in the wrong words coming back as an ERROR is not an answer about the
        # ceiling -- and this used to be read as one. Podman has no .MemoryLimit or .SwapLimit:
        # those are Docker's fields, and podman does not merely leave them empty, it exits
        # non-zero. Returning here meant every podman host reported "cannot enforce", which on a
        # worker that refuses to serve without an enforceable ceiling means it never serves at
        # all. The fallback below was already written for exactly this case; it was just never
        # reached.
        # Podman has no .MemoryLimit/.SwapLimit: those are Docker's fields. Asking it in Docker's
        # words and calling the empty answer "cannot enforce" would refuse every Podman host.
        # Under cgroup v2 the memory-and-swap ceiling is accounted for by default, and that is a
        # question Podman does answer.
        v = _run_runtime([path, "info", "--format", "{{.Host.CgroupsVersion}}"])
        if v is not None and v.returncode == 0:
            version = (v.stdout or "").strip().lower()
            if version:
                return engine_os or "linux", version in ("v2", "2")
        return engine_os, None

    def _image_present(self, path: str) -> bool:
        try:
            r = subprocess.run(
                [path, "image", "inspect", self._image],
                capture_output=True, timeout=_PROBE_TIMEOUT,
                # #526: no console window for the image probe. docker/podman are console programs; from a
                # parent without a console each probe would open a visible one. Only the return code is read.
                # 0 where the constant does not exist (POSIX).
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return r.returncode == 0
        except Exception:
            return False

    # -- pure argv construction (no execution) -------------------------------

    def refusal(self):
        """The structured refusal for the current state, or None when the sandbox is usable.

        EM-3B-R1/R3. One classifier, so what the SDK says and what the doctor prints cannot drift.
        """
        from agentnode_sdk.sandbox.refusal import classify

        return classify(self.check_available(), placeholder=_is_placeholder(self._image),
                        probe_error=self.check_available().probe_error)

    def explain_unavailable(self) -> str:
        refusal = self.refusal()
        return "" if refusal is None else refusal.render()

    def wrap_command(self, spec: ProcessSpec) -> list[str]:
        rt = self._runtime
        if not rt and self._cached and self._cached.backend != "none":
            rt = self._cached.backend
        rt = rt or "docker"

        argv = [rt, "run"]
        if spec.interactive:
            argv.append("-i")
        argv += _with_job_ceilings(list(_HARDENED_FLAGS), spec.limits or {})

        # Writable /tmp under the read-only rootfs; size overridable via
        # spec.limits["tmp_size"] (the toolpack BUILD bumps this for large PEP-517
        # builds; MCP/toolpack runs keep the 64m default).
        tmp_size = (spec.limits or {}).get("tmp_size", "64m")
        argv += ["--tmpfs", f"/tmp:rw,noexec,nosuid,size={tmp_size}"]

        if spec.name:
            argv += ["--name", spec.name, "--label", "agentnode-sandbox"]

        # Network modes are EXPLICIT and fail-closed: an unknown value must never
        # silently fall through to open networking.
        if spec.network == "none":
            argv += ["--network", "none"]
        elif spec.network == "restricted":
            argv += ["--network", "bridge"]  # P0.2 refines to a real egress policy
        elif spec.network == "egress":
            # Design A (proven in Stage 0A): join a pre-created --internal network
            # (no host/internet route); the only egress is a dual-homed CONNECT proxy.
            # Stage 1 is INERT — it only builds argv; the network + proxy are created
            # by Stage 2. Fail-closed: no handle -> raise, never an open-network argv.
            eg = spec.egress
            if eg is None or not eg.network_name or not eg.proxy_url:
                raise SandboxRequiredError(
                    "network='egress' needs an EgressSpec with network_name + proxy_url "
                    "(a pre-created internal network + dual-homed proxy) — refusing to "
                    "emit an open-network argv for egress-restricted code."
                )
            argv += ["--network", eg.network_name]
        elif spec.network == "default":
            pass  # explicit: open network (no --network flag)
        else:
            raise SandboxRequiredError(
                f"unknown sandbox network mode {spec.network!r} — refusing "
                "(fail-closed; never default to open networking)."
            )

        # Clean HOME — the host home (~/.agentnode, .ssh, browser, APPDATA) is
        # NEVER mounted. A fresh ephemeral home is provided instead.
        if spec.clean_home:
            home_size = (spec.limits or {}).get("home_size", "16m")
            argv += ["-e", "HOME=/sandbox-home",
                     "--tmpfs", f"/sandbox-home:rw,size={home_size}"]

        for m in spec.mounts:  # explicit mounts only
            argv += ["-v", f"{m.src}:{m.dst}:{'ro' if m.read_only else 'rw'}"]
        # In egress mode the proxy env is CONTROLLED below — never let a
        # caller-supplied proxy var override the egress routing (not the security
        # boundary, but prevents wrong routing).
        _proxy_keys = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
                       "http_proxy", "https_proxy", "no_proxy")
        for k, v in spec.env.items():
            if spec.network == "egress" and k in _proxy_keys:
                continue
            argv += ["-e", f"{k}={v}"]
        if spec.network == "egress" and spec.egress is not None:
            purl = spec.egress.proxy_url
            for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                argv += ["-e", f"{var}={purl}"]
            argv += ["-e", "NO_PROXY=", "-e", "no_proxy="]

        # Stage 3B-2a: name-only secret pass-through. Emit `--env NAME` (NO value) — docker reads
        # the value from the controlled docker-client env at run time; the VALUE never lands on
        # argv. Fail-closed: ONLY with network=="egress"; each name must be a valid env-var name
        # and DISJOINT from the literal `env` (a secret name must never be emitted as KEY=value).
        if spec.env_passthrough:
            if spec.network != "egress":
                raise SandboxRequiredError(
                    "env_passthrough requires network='egress' — refusing to pass secrets by "
                    "name on an open/none/restricted network."
                )
            _seen: set[str] = set()
            for name in spec.env_passthrough:
                if not isinstance(name, str) or not _ENV_PASSTHROUGH_NAME.match(name):
                    # VALUE-FREE: never echo the offending entry (no {name!r}, no length, no
                    # prefix). A caller may have mistakenly passed a secret VALUE instead of an
                    # env-var NAME; it must never reach the error message / logs.
                    raise SandboxRequiredError(
                        "invalid env_passthrough name — refusing name-only pass-through "
                        "(offending entry not echoed)."
                    )
                if name in spec.env:
                    raise SandboxRequiredError(
                        "an env_passthrough name is also a literal env key — refusing "
                        "(a secret name must never be emitted as KEY=value)."
                    )
                if name in _seen:
                    continue
                _seen.add(name)
                argv += ["--env", name]

        argv.append(self._image)
        argv += list(spec.command)
        return argv

    # -- one-shot execution (P0.3) -------------------------------------------

    def run_process(
        self,
        spec: ProcessSpec,
        input_text: str | None = None,
        timeout: float = 120.0,
    ) -> tuple[int, str, str]:
        """Build the hardened argv and run it once, capturing stdout/stderr.

        Returns ``(returncode, stdout, stderr)``. A timeout returns an
        :class:`~agentnode_sdk.sandbox.backend.Outcome` whose exit code is None and whose reason
        says so -- it used to return -1, which a Windows client read as 4294967295 and could not
        tell from an ordinary failure (`EM3C-E4-CLASSIFY-0001`). Used for BOTH the
        toolpack build (pip install into the volume) and the per-call run.

        **EM-3B-R1.** Killing the ``docker run`` client does not stop the container -- the client
        is a pipe to a daemon that owns the process, and ``--rm`` only removes a container that
        exits. The conformance suite caught the consequence: the SDK reported a timeout while the
        payload kept running. Every run now carries an exact identity (a unique name AND a cidfile)
        and a timeout ends that exact container, waits for the removal, and verifies that neither
        the id nor the name remains. If any of that cannot be shown,
        :class:`SandboxContainmentError` is raised rather than the ordinary timeout being returned:
        a stop nobody could verify is not a stop.
        """
        spec, name, cidfile, tmpdir = self._with_identity(spec)
        argv = self._argv_with_cidfile(spec, cidfile)
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            # #527: from a parent without a console (GUI host, service, piped MCP server) the container
            # run would get a visible console window per sandboxed tool call (T-1657). All three streams
            # are pipes. 0 on POSIX.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            try:
                out, err = proc.communicate(input=input_text, timeout=timeout)
            except subprocess.TimeoutExpired:
                return self._end_timed_out_run(proc, argv[0], name, cidfile, timeout)
            return self._end_an_ordinary_run(proc, argv[0], name, cidfile,
                                             out or "", err or "")
        finally:
            _remove_quietly(cidfile, tmpdir)

    def _end_an_ordinary_run(self, proc, runtime: str, name: str, cidfile: str,
                             out: str, err: str):
        """Ask the runtime how this container ended, then remove it and prove it is gone.

        This used to be `return proc.returncode, out, err` -- three values and no reason, which
        `why_it_stopped` reads as an ordinary exit. Every ending that was not an exit therefore
        arrived at the meter wearing the same clothes as one that was.
        """
        from agentnode_sdk.gateway.protocol import EXITED, OUT_OF_MEMORY, RUNTIME_LOST
        from agentnode_sdk.sandbox.backend import Outcome

        ident, _how = self._resolve_identity(runtime, name, cidfile)
        said = self._what_the_runtime_says(runtime, ident) if ident else None

        if said is None:
            # NOBODY ESTABLISHED WHAT HAPPENED. The container is not there to ask, or the
            # runtime would not answer. The client's own status is kept beside the reason --
            # it is a real number and may be useful -- but it is not offered as the ending.
            reason, oom_status = RUNTIME_LOST, None
        else:
            oom, oom_status, _error = said
            reason = OUT_OF_MEMORY if oom else EXITED

        if ident:
            # REMOVED HERE, because `--rm` is gone. Same rule as the timeout path: a container
            # that cannot be shown to be gone is a containment failure, not a tidy-up that did
            # not quite work. Left to itself it would hold its memory and its pid slots, and the
            # next run would be measured against a machine that is quietly smaller.
            removed = _run_runtime([runtime, "rm", "-f", ident], timeout=_KILL_TIMEOUT)
            if (removed is None or removed.returncode != 0) and \
                    self._presence(runtime, ident) is not ABSENT:
                raise SandboxContainmentError(
                    f"container {ident[:12]} finished but could not be shown to be gone, so "
                    "what it was holding cannot be accounted for")

        if reason == OUT_OF_MEMORY:
            # No exit code: it did not choose a status, it was killed. The runtime's own number
            # is kept beside the reason and says whose it is -- the same rule the timeout path
            # already follows.
            return Outcome(None, out, err + "\n[the sandbox ran out of memory]",
                           reason=reason, native_status=oom_status,
                           platform=CONTAINER_PLATFORM)
        if reason == RUNTIME_LOST:
            # NO EXIT CODE, for the reason the timeout path already gives: a run whose container
            # went away did not choose a status. The client's 137 is what `podman run` returns
            # when the thing it was attached to is destroyed -- a fact about the client, not a
            # decision by the payload.
            #
            # Exercised on the closed alpha before this line existed: the container was removed
            # mid-run, the record correctly said `unverified / runtime_lost`, and the customer
            # saw NOTHING -- the CLI returned 137 silently, because a status that is present is
            # a status it hands back. Keeping it here as `native_status` and leaving the exit
            # code empty is what lets the client say "nobody could establish how this ended".
            return Outcome(None, out, err,
                           reason=reason, native_status=proc.returncode,
                           platform=CONTAINER_PLATFORM)
        return Outcome(proc.returncode, out, err, reason=EXITED)

    # -- EM-3B-R1: identity, and ending a run that ignored its deadline -------

    def _with_identity(self, spec: ProcessSpec):
        """Give every run an exact identity. Nothing here can target another container.

        A name alone is targetable from the moment the command is built; a cidfile alone is the
        container itself but does not exist until the runtime creates it. Carrying both means the
        timeout path always has something exact to act on, and a disagreement between them is
        itself a containment failure rather than a coin toss.
        """
        # EM3B-R1-REVIEW-0001 / F3. A supplied name must never BE the target: if a container of
        # that name already exists -- a leftover, or another process's -- a timeout firing before
        # the cidfile is written would resolve that container and remove it. Every run gets a
        # fresh suffix, so the name this run targets cannot be anyone else's. Callers that filter
        # by their own prefix still match.
        suffix = uuid.uuid4().hex
        name = f"{spec.name}-{suffix[:12]}" if spec.name else f"agentnode-run-{suffix}"
        tmpdir = tempfile.mkdtemp(prefix="agentnode-cid-")
        cidfile = os.path.join(tmpdir, "cid")      # must NOT exist: the runtime creates it
        if spec.name != name:
            spec = replace(spec, name=name)
        return spec, name, cidfile, tmpdir

    def _argv_with_cidfile(self, spec: ProcessSpec, cidfile: str) -> list[str]:
        """The hardened argv, plus an exact identity, MINUS `--rm`.

        `--rm` removes the container the moment it exits, which means the only entity that knows
        why it stopped has destroyed the record before anybody can ask. That is how a container
        the kernel killed for running out of memory was written into the signed usage log as a
        success: the client saw status 137, nothing said what 137 meant, and a backend that says
        nothing is read as an ordinary exit.

        So this path takes the removal on itself, the way the timeout path already does: ask the
        runtime what happened, then remove, then prove it is gone. The flag is stripped HERE and
        not in `_HARDENED_FLAGS`, because every other caller of `wrap_command` -- the MCP path,
        the agent session -- has no such code and would leak containers without it.
        """
        argv = [x for x in self.wrap_command(spec) if x != "--rm"]
        return argv[:2] + ["--cidfile", cidfile] + argv[2:]

    def _what_the_runtime_says(self, runtime: str, ident: str):
        """(out of memory?, the runtime's exit status, its error text) -- or None if it will not say.

        Asked of the runtime, not deduced. `OOMKilled` is a separate boolean precisely because an
        exit status cannot carry it: 137 is 128+9 for a container the kernel killed for memory
        and for a program that chose to exit 137, and no amount of reading the number apart tells
        them from each other.

        None means the runtime could not be asked, or answered nothing usable. That is not
        "it exited normally" -- it is that nobody established what happened, and the caller says
        so rather than filling in the cheerful answer.
        """
        r = _run_runtime([runtime, "inspect", "--format",
                          "{{.State.OOMKilled}}|{{.State.ExitCode}}|{{.State.Error}}", ident])
        if r is None or r.returncode != 0:
            return None
        said = (r.stdout or "").strip()
        if not said:
            return None
        parts = said.split("|", 2)
        if len(parts) < 2:
            return None
        oom = parts[0].strip().lower() == "true"
        try:
            status = int(parts[1].strip())
        except ValueError:
            return None
        return oom, status, (parts[2].strip() if len(parts) > 2 else "")

    def _resolve_identity(self, runtime: str, name: str, cidfile: str):
        """(container id, how it was resolved). Exact lookups only -- never a pattern or a prefix."""
        from_file = ""
        try:
            with open(cidfile, encoding="utf-8") as fh:
                from_file = fh.read().strip()
        except OSError:
            pass
        from_name = ""
        r = _run_runtime([runtime, "inspect", "--format", "{{.Id}}", name])
        if r is not None and r.returncode == 0:
            from_name = r.stdout.strip()
        if from_file and from_name and not (from_file.startswith(from_name)
                                            or from_name.startswith(from_file)):
            raise SandboxContainmentError(
                "the run's cidfile and its name resolve to different containers "
                f"({from_file[:12]} vs {from_name[:12]}) -- refusing to stop either, because "
                "stopping the wrong container is worse than reporting this")
        return (from_file or from_name), ("cidfile" if from_file else
                                          ("name" if from_name else "none"))

    def _presence(self, runtime: str, ident: str) -> str:
        """PRESENT, ABSENT or UNKNOWN. Absence has to be stated by the runtime, never inferred.

        EM3B-R1-REVIEW-0003 / F1: the previous version returned False when the container was gone
        AND when the inspect failed, so a runtime that could not answer looked like a verified
        removal and the run returned an ordinary timeout.
        """
        r = _run_runtime([runtime, "inspect", "--format", "{{.Id}}", ident])
        if r is None:
            return UNKNOWN
        if r.returncode == 0:
            return PRESENT if r.stdout.strip() else UNKNOWN
        if _NO_SUCH.search((r.stderr or "") + (r.stdout or "")):
            return ABSENT
        return UNKNOWN

    def _exists(self, runtime: str, ident: str) -> bool:
        """Kept for callers that only ask whether something is there. UNKNOWN is not absence."""
        return self._presence(runtime, ident) == PRESENT

    def _end_timed_out_run(self, proc, runtime: str, name: str, cidfile: str, timeout: float):
        """Stop the client, then the container, then prove the container is gone."""
        try:
            proc.kill()
        except Exception:                                          # noqa: BLE001
            pass
        try:
            out, err = proc.communicate(timeout=_CLIENT_REAP_TIMEOUT)
        except Exception:                                          # noqa: BLE001
            out, err = "", ""
        if proc.poll() is None:
            raise SandboxContainmentError(
                "the runtime client would not terminate after the sandbox timed out, so the "
                "payload cannot be shown to have stopped")

        ident, how = self._resolve_identity(runtime, name, cidfile)
        if not ident:
            # The timeout may have fired before the runtime created anything. That is only
            # acceptable when the runtime SAYS nothing by this exact name exists -- not when it
            # merely failed to tell us.
            state = self._presence(runtime, name)
            if state is not ABSENT:
                raise SandboxContainmentError(
                    f"no identity could be resolved for this run and the runtime reports "
                    f"{name} as {state}, so it cannot be shown to have stopped")
            # No exit code: this container was killed, it did not exit. The runtime's own
            # number is kept beside the reason and said whose it is, because a number that
            # does not say that is a number a reader will guess about.
            from agentnode_sdk.gateway.protocol import TIMED_OUT
            from agentnode_sdk.sandbox.backend import Outcome

            return Outcome(None, out or "",
                           (err or "") + "\n[sandbox timed out after " + str(timeout) + "s]",
                           reason=TIMED_OUT, native_status=proc.returncode,
                           platform=CONTAINER_PLATFORM)

        removed = _run_runtime([runtime, "rm", "-f", ident], timeout=_KILL_TIMEOUT)
        if removed is None:
            raise SandboxContainmentError(
                f"the runtime did not answer the request to stop container {ident[:12]} after the "
                "sandbox timed out")
        if removed.returncode != 0 and self._presence(runtime, ident) is not ABSENT:
            raise SandboxContainmentError(
                f"stopping container {ident[:12]} failed ({removed.stderr.strip()[:160]}) and it "
                "cannot be shown to be gone")

        # Both identities must be reported ABSENT by the runtime. A state it will not tell us is
        # not a state we may accept: this loop keeps asking, and running out of patience with an
        # unanswered question is a containment failure, not a timeout.
        deadline = time.monotonic() + _REAP_TIMEOUT
        states = (UNKNOWN, UNKNOWN)
        while time.monotonic() < deadline:
            states = (self._presence(runtime, ident), self._presence(runtime, name))
            if states == (ABSENT, ABSENT):
                # No exit code: this container was killed, it did not exit. The runtime's own
                # number is kept beside the reason and said whose it is, because a number that
                # does not say that is a number a reader will guess about.
                from agentnode_sdk.gateway.protocol import TIMED_OUT
                from agentnode_sdk.sandbox.backend import Outcome

                return Outcome(None, out or "",
                               (err or "") + "\n[sandbox timed out after " + str(timeout) + "s]",
                               reason=TIMED_OUT, native_status=proc.returncode,
                               platform=CONTAINER_PLATFORM)
            time.sleep(0.1)
        raise SandboxContainmentError(
            f"container {ident[:12]} (resolved by {how}) could not be shown to be gone after being "
            f"stopped: the runtime reports it as {states[0]} by id and {states[1]} by name, so the "
            "payload may still be running"
        )

    # -- long-lived agent session (B1) ---------------------------------------

    def open_agent_session(self, spec: ProcessSpec) -> AgentSandboxSession:
        """Start the container from ``spec`` and return a bidirectional session.

        Fail-closed: if no runtime/image is available, raise — never run agent
        code on the host. The caller supplies the hardened spec (network=none,
        env={}, the agent volume RO at /pack, clean_home, interactive) and the
        ``python -c <wrapper>`` command.
        """
        avail = self.check_available()
        if not avail.available:
            raise SandboxRequiredError(
                "Agent sandbox requires a container runtime + the pinned image. "
                f"{avail.reason or 'none available'} — refusing to run agent code "
                "on the host."
            )
        argv = self.wrap_command(spec)
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            # #528: no console window for the agent session. docker/podman are console programs; from a
            # parent without a console the session would keep a visible one open for the whole run. All
            # three streams are pipes, so no visible output changes. 0 where the constant does not exist.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return _ContainerAgentSession(proc, runtime=avail.backend, name=spec.name)


class _ContainerAgentSession(AgentSandboxSession):
    """A long-lived bidirectional session over a container's stdio (line-framed
    JSON). The agent's own stdout/stderr are redirected inside the wrapper, so the
    container's real stdout carries only protocol lines."""

    def __init__(self, proc: "subprocess.Popen", *, runtime: str | None = None,
                 name: str | None = None):
        self._proc = proc
        self._runtime = runtime
        self._name = name

    def send(self, message: dict) -> None:
        if not self._proc.stdin:
            raise RuntimeError("agent session is not writable")
        self._proc.stdin.write(json.dumps(message) + "\n")
        self._proc.stdin.flush()

    def recv(self, timeout: float) -> dict | None:
        out = self._proc.stdout
        if not out:
            return None
        box: list = [None]
        t = threading.Thread(target=lambda: box.__setitem__(0, out.readline()), daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            raise TimeoutError(f"no agent message within {timeout}s")
        line = box[0]
        if not line:
            return None
        return json.loads(line)

    def close(self) -> None:
        try:
            if self._proc.poll() is None:
                self._proc.kill()
        except Exception:
            pass
        # Killing the `docker run` client does not reliably stop the container;
        # force-remove by name (best-effort, idempotent under --rm).
        if self._name and self._runtime:
            try:
                subprocess.run(
                    [self._runtime, "rm", "-f", self._name],
                    capture_output=True, timeout=10,
                )
            except Exception:
                pass
