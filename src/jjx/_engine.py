"""Runtime engine for the ``juju`` compatibility CLI.

This module implements the minimal Juju-like behavior described in DESIGN.md.
"""

from __future__ import annotations

import errno
import glob
import io
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import time
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import yaml

from ._version import JUJU_VERSION, PEBBLE_VERSION

STATE_DIR_NAME = ".jjx"
STATE_FILE_NAME = "state.json"
HOOK_TOOLS_DIR_NAME = "hook-tools"
GITIGNORE_FILE_NAME = ".gitignore"

PEBBLE_RELEASES_DOWNLOAD = "https://github.com/canonical/pebble/releases/download/{tag}/{asset}"

# Charm runner container image. This is a chiseled Ubuntu image that contains
# only the runtime libraries (glibc, libssl, libz, ca-certs) needed to run
# Python. No shell, no Python, no Pebble — everything is bind-mounted.
CHARM_RUNNER_IMAGE = "docker.io/ubuntu/dotnet-deps:8.0-24.04_stable"

# The container runtime. The pick is automatic: Podman when it is on PATH,
# Docker otherwise. A machine with Podman chose rootless containers on
# purpose; a machine with Docker often picked it up as a side effect of
# something else. `--docker` forces the Docker pick across the process
# boundary via JJX_RUNTIME_FORCED (an internal crossing, not a user-facing
# configuration surface). Resolved once, not per call.
_CONTAINER_BINARY: str | None = None

# The environment variable that carries the `--docker` force across the
# process boundary. The juju shim runs as a separate process inside the
# pytest tree and re-picks the runtime at its own import, so setting the
# module variable in the CLI process is not enough.
RUNTIME_FORCED_ENV = "JJX_RUNTIME_FORCED"


def _pick_container_binary() -> str:
    forced = os.environ.get(RUNTIME_FORCED_ENV)
    if forced in ("docker", "podman"):
        # The force names a specific runtime — the `--docker` flag, the
        # recorded runtime a teardown drives, or the test override. Falling
        # back to the auto-pick here would silently drive the wrong
        # runtime: a recorded-Podman teardown would report success while
        # the Podman containers stay up. Fail loudly instead.
        if shutil.which(forced) is None:
            raise CliError(
                f"Error: '{forced}' not found on PATH. "
                f"Install {forced.capitalize()} and try again."
            )
        return forced
    if shutil.which("podman") is not None:
        return "podman"
    return "docker"


def container_binary() -> str:
    """Return the active container runtime binary, resolving it once."""
    global _CONTAINER_BINARY
    if _CONTAINER_BINARY is None:
        _CONTAINER_BINARY = _pick_container_binary()
    return _CONTAINER_BINARY


# The rootless probe's answer, cached per process. The readiness polls call
# it once per attempt, and a slow COS start would otherwise run dozens of
# `podman info` subprocesses. The cache resets with the runtime pick
# because the answer is per-runtime.
_RUNTIME_IS_ROOTLESS: bool | None = None


def _runtime_is_rootless() -> bool:
    """Return whether the active runtime runs its port forwarder as the user.

    Docker's daemon and rootful Podman hold the privilege to bind any port;
    rootless Podman's port forwarder (rootlessport on 4.x, pasta on 5+) runs
    as the user and cannot bind below the unprivileged-port floor. One probe
    serves both the privileged-port reject and the COS poll-routing switch.
    """
    global _RUNTIME_IS_ROOTLESS
    if _RUNTIME_IS_ROOTLESS is None:
        if container_binary() != "podman":
            _RUNTIME_IS_ROOTLESS = False
        else:
            result = subprocess.run(
                ["podman", "info", "--format", "{{.Host.Security.Rootless}}"],
                capture_output=True,
                text=True,
                check=False,
            )
            _RUNTIME_IS_ROOTLESS = result.stdout.strip().lower() == "true"
    return _RUNTIME_IS_ROOTLESS


def _unprivileged_port_start() -> int:
    """Return the lowest port the current user may bind, from the sysctl.

    Reading the sysctl keeps the privileged-port reject consistent with its
    own escape: after the user lowers it, the reject condition is gone, so
    the run proceeds.
    """
    try:
        text = Path("/proc/sys/net/ipv4/ip_unprivileged_port_start").read_text(encoding="utf-8")
        return int(text.strip())
    except (OSError, ValueError):
        return 1024


# The container-side id span rootless Podman must map to unpack charm
# workload images. Rocks chown their files to Canonical's reserved
# shared-username identities: Rockcraft reserves 584792–585287
# (`rockcraft/usernames.py`, `_daemon_` = 584792 being the only name
# registered today), and 584788 is the deprecated `snap_daemon` it
# replaced (charmlint's CHARMCRAFT-009 treats both as the standard
# identities and any other id as nonstandard). A mapping that cannot hold
# the span makes the container fail to start. The README's widening
# recipe covers it with room to spare.
_ROCKS_ID_SPAN = (584788, 585287)

# The report's check and cross marks. Non-ASCII, like the symbols in real
# Juju's status output; they read in every terminal and in CI logs.
_CHECK = "✔"
_CROSS = "✘"

# The fix block the report prints when rootless Podman cannot unpack rocks.
# The sed line is the idempotency guard: delete-then-append leaves exactly
# one canonical line whatever the starting state, so the recipe is safe to
# run twice. The same three commands appear in the README and the CI
# workflow.
_WIDEN_RECIPE = [
    "To support rocks, widen Podman's user ID range:",
    '    sudo sed -i "/^$USER:/d" /etc/subuid /etc/subgid',
    '    echo "$USER:100000:1000001" | sudo tee -a /etc/subuid /etc/subgid >/dev/null',
    "    podman system migrate",
]


@dataclass
class _RuntimeState:
    """One runtime's report facts, from the probes the report runs."""

    installed: bool
    running: bool
    rootless: bool = False
    rocks_ready: bool = True


def _probe_runtime(binary: str) -> _RuntimeState:
    """Probe one runtime's state for the report."""
    if shutil.which(binary) is None:
        return _RuntimeState(installed=False, running=False)
    probe = subprocess.run([binary, "info"], capture_output=True, text=True, check=False)
    if probe.returncode != 0:
        return _RuntimeState(installed=True, running=False)
    if binary != "podman":
        # Docker's rocks readiness is not checked: the daemon holds the
        # privilege and the mapping concerns do not apply.
        return _RuntimeState(installed=True, running=True)
    rootless = subprocess.run(
        ["podman", "info", "--format", "{{.Host.Security.Rootless}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    is_rootless = rootless.stdout.strip().lower() == "true"
    return _RuntimeState(installed=True, running=True, rootless=is_rootless)


def _mapping_covers(format: str) -> bool:
    """Return whether one of Podman's id maps covers the rocks' id span.

    The map prints as [{0 1020336102 1} {1 100000 1000000}]: container-id,
    host-id, size triples. The subordinate ranges are the entries whose
    container-id is nonzero, and the span is covered when the union of
    those entries' container-side ranges holds it — a mapping split across
    entries still passes. The span is container-side: the image's file ids
    are ids inside the container, which is what unpacking needs. Both maps
    must cover: rocks chown their files to the shared identities' UID and
    GID, and the failure the widening prevents is `crun: setgroups:
    Invalid argument` — a group-mapping failure, so a widened subuid with
    a stock subgid still breaks.
    """
    result = subprocess.run(
        ["podman", "info", "--format", format],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return False
    low, high = _ROCKS_ID_SPAN
    # Interval coverage: the span is fixed and small, so test it against
    # the entries' ranges rather than materializing the allocation (a set
    # of the README recipe's million ids is ~67 MB; an interval test is
    # constant memory).
    ranges = [
        (int(container_id), int(container_id) + int(size))
        for container_id, _host_id, size in re.findall(r"\{(\d+) (\d+) (\d+)\}", result.stdout)
        if int(container_id) > 0
    ]
    return all(any(start <= id < end for start, end in ranges) for id in range(low, high + 1))


def _rocks_ready() -> bool:
    """Return whether rootless Podman's mappings can hold the rocks' ids."""
    return _mapping_covers("{{.Host.IDMappings.UIDMap}}") and _mapping_covers(
        "{{.Host.IDMappings.GIDMap}}"
    )


def _runtime_block(binary: str, state: _RuntimeState) -> list[str]:
    """Return the report block for one runtime."""
    if not state.installed:
        return [f"{binary.capitalize()} not installed"]
    mark = _CHECK if state.running else _CROSS
    lines = [f"{binary.capitalize()}", f" {mark} Running"]
    if state.running and binary == "podman":
        if state.rootless:
            lines[1] += " rootless"
        # Rootful Podman shares the host's uid/gid namespaces, so rocks
        # unpack by construction; rootless needs the mapping check.
        mark = _CHECK if state.rocks_ready else _CROSS
        lines.append(f" {mark} Ready for rocks")
    return lines


def system_report() -> tuple[list[str], bool]:
    """Return the `jjx system` report lines and whether jjx can run.

    The report is the one place jjx names the runtimes. Each runtime gets a
    block: its state, and — for Podman — whether it can unpack rocks
    (probed under rootless, assumed under rootful). The verdict line says
    what jjx will do. The boolean is True only when a run would pass the
    availability preflight, so the exit code mirrors the preflight: 1 means
    jjx would immediately fail, not that the machine has a fixable warning.
    """
    states = {binary: _probe_runtime(binary) for binary in ("docker", "podman")}
    if states["podman"].running:
        if states["podman"].rootless:
            states["podman"].rocks_ready = _rocks_ready()
        else:
            # Rootful Podman shares the host's uid/gid namespaces, so rocks
            # unpack by construction; no mapping probe applies.
            states["podman"].rocks_ready = True
    # The active pick resolves exactly the way a run resolves it, so the
    # report cannot drift from what jjx will actually do.
    pick_error: CliError | None = None
    try:
        active = container_binary()
    except CliError as exc:
        # The forced runtime is missing from PATH: the pick itself fails,
        # which the availability preflight would surface. Report the
        # states, surface the pick's error like the preflight would, and
        # fail like the preflight.
        pick_error = exc
        active = None
    # The runtime jjx will try comes first; the other follows.
    if active is None:
        order = ["podman", "docker"]
    else:
        order = [active, "docker" if active == "podman" else "podman"]

    lines: list[str] = []
    for binary in order:
        lines.extend(_runtime_block(binary, states[binary]))
        lines.append("")
    if active is None:
        while lines and not lines[-1]:
            lines.pop()
        if pick_error is not None and pick_error.message:
            lines.append(pick_error.message)
        return lines, False

    # The verdict: what a run will do, and the constraints that come with it.
    active_state = states[active]
    if not active_state.installed:
        while lines and not lines[-1]:
            lines.pop()
        return lines, False
    if not active_state.running:
        verdict = f"jjx will fail because {active.capitalize()} is not running."
        other = "docker" if active == "podman" else "podman"
        if states[other].running:
            verdict += f" Start {active.capitalize()} or use `jjx --docker`."
        lines.append(verdict)
        return lines, False
    verdict = f"jjx will use {active.capitalize()}"
    if os.environ.get(RUNTIME_FORCED_ENV) in ("docker", "podman"):
        # Disclose the force without naming the internal variable.
        verdict += " (forced)"
    verdict += "."
    if active == "podman" and active_state.rootless:
        verdict += f" Lowest publishable port: {_unprivileged_port_start()}"
    lines.append(verdict)
    if active == "podman" and active_state.rootless and not active_state.rocks_ready:
        lines.append("")
        lines.extend(_WIDEN_RECIPE)
    return lines, True


def _reject_privileged_ports(ports: list[int]) -> None:
    """Fail when the publish set contains a port the runtime cannot bind.

    The allocator's bind probe treats a privilege refusal (EACCES, EPERM) as
    free, because the runtime's daemon holds the privilege jjx lacks. That
    assumption fails for rootless Podman, whose port forwarder runs as the
    user, so the failure would surface raw at publish time. The policy is a
    hard reject keyed on capability, not on rootless-ness alone: it fires
    only when the runtime cannot bind the port.
    """
    if not ports or not _runtime_is_rootless():
        return
    floor = _unprivileged_port_start()
    privileged = sorted(port for port in set(ports) if port < floor)
    if not privileged:
        return
    names = ", ".join(str(port) for port in privileged)
    raise CliError(
        f"Error: Cannot publish privileged port(s) {names} with rootless Podman "
        f"(ports below {floor} require root). Dial a higher port, or lower "
        "ip_unprivileged_port_start (sysctl net.ipv4.ip_unprivileged_port_start)."
    )


def _container_ips_host_reachable() -> bool:
    """Return whether container IPs answer from the host.

    Docker and rootful Podman put a bridge interface on the host, so
    container IPs answer from the host. Rootless Podman runs the network
    stack inside a user namespace with no host-side interface, so
    container IPs answer only from inside the container network. The
    signal is the same rootless probe the privileged-port reject uses.
    """
    return not _runtime_is_rootless()


# The client image the readiness polls exec when container IPs are not
# host-reachable: busybox wget answers from inside the container network.
# Pinned like every other image the repo runs.
POLL_CLIENT_IMAGE = "docker.io/library/busybox:1.38.0"


def _poll_http(
    ip_address: str,
    port: int,
    path: str,
    method: str = "GET",
    timeout: float = 5.0,
) -> int | None:
    """Probe one HTTP endpoint of a container, host-side or in-network.

    The virtual charms' readiness polls run in the ``juju`` shim process on
    the host, so host-side urlopen is the natural probe — but under rootless
    Podman container IPs answer only from inside the container network, so
    the probe execs a short-lived busybox wget client container on the
    bridge network instead. Returns the HTTP status on a response, or None
    when the endpoint did not answer within the timeout.
    """
    url = f"http://{ip_address}:{port}{path}"
    if _container_ips_host_reachable():
        try:
            request = Request(url, method=method)
            with urlopen(request, timeout=timeout) as response:
                return response.status
        except HTTPError as exc:
            return exc.code
        except URLError:
            return None
    # In-network probe: busybox wget exits 0 on any HTTP response (busybox
    # treats a server error as retrieval failure), so map exit codes rather
    # than parse output. --post-data sends the POST _reload_prometheus needs.
    # The image is pre-pulled so the probe stays short: a cold machine's
    # first pull would otherwise blow the probe timeout and, worse, the
    # pull's own failure would surface as a traceback from the poll loop.
    _docker_pull_with_retry(POLL_CLIENT_IMAGE)
    command = ["wget", "-q", "-O", "-", "-T", str(int(timeout)), url]
    if method == "POST":
        command = ["wget", "-q", "-O", "-", "-T", str(int(timeout)), "--post-data", "", url]
    try:
        result = subprocess.run(
            [
                container_binary(),
                "run",
                "--rm",
                "--network",
                "bridge",
                POLL_CLIENT_IMAGE,
                *command,
            ],
            capture_output=True,
            text=True,
            timeout=timeout + 10.0,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None
    return 200 if result.returncode == 0 else None


def _shared_dir_group() -> str:
    """Return the supplemental group for containers writing shared state.

    Under Docker and rootful Podman the supplemental group is the host GID —
    both share the host's gid namespace, so the container can hold it
    directly. Under rootless Podman the host GID is outside the container's
    gid map, but container group 0 maps to the host user's own group, which
    yields the same host-owned outcome.
    """
    if _runtime_is_rootless():
        return "0"
    return str(os.getgid())


# The runtime a state.json recorded, when the recording is missing but the
# state predates it. Warn once per process: the stale-state preflight and
# the teardown it triggers both enter the context manager, and the warning
# is about the state, not the entry.
_legacy_runtime_warned = False


@contextmanager
def _teardown_runtime_active(state: dict[str, Any]) -> Generator[None]:
    """Run teardown against the runtime the state recorded.

    Teardown must drive the same runtime that created the containers, or it
    will not find them: a Docker-created run's containers are invisible to
    Podman and vice versa. The recorded runtime comes from the state's
    ``runtime`` field; when it is missing (state predates the recording)
    but models exist, the state is old enough that it can only be Docker,
    so fall back to Docker with a warning naming manual cleanup. When the
    state has no models, there is nothing recorded to honor — auto-pick,
    so the orphan sweep works on Podman machines.
    """
    global _legacy_runtime_warned
    recorded = state.get("runtime")
    if recorded not in ("docker", "podman"):
        if state.get("models"):
            recorded = "docker"
            if not _legacy_runtime_warned:
                _legacy_runtime_warned = True
                sys.stderr.write(
                    "Warning: state.json predates runtime recording; assuming "
                    "Docker. If your containers were created with Podman, "
                    "remove them manually with 'podman rm --force <name>'.\n"
                )
                sys.stderr.flush()
        else:
            recorded = None
    if recorded is None:
        yield
        return
    prior = os.environ.get(RUNTIME_FORCED_ENV)
    os.environ[RUNTIME_FORCED_ENV] = recorded
    _reset_container_binary()
    try:
        yield
    finally:
        if prior is None:
            os.environ.pop(RUNTIME_FORCED_ENV, None)
        else:
            os.environ[RUNTIME_FORCED_ENV] = prior
        _reset_container_binary()


def _reset_container_binary() -> None:
    """Clear the cached runtime pick so the next call re-resolves it."""
    global _CONTAINER_BINARY, _RUNTIME_IS_ROOTLESS
    _CONTAINER_BINARY = None
    _RUNTIME_IS_ROOTLESS = None


# 127.220.x is jjx's loopback namespace: the digits echo the name, and
# nothing else claims the street. The .0 rack is reserved: --stable
# pins to the fixed address below, and later PRs can reserve more fixed
# plots after it (for example 127.220.0.2). App allocations scan the .1
# rack upward.
STABLE_PORT_ADDRESS = "127.220.0.1"

# The loopback range an app's host IP allocates from, scanned upward.
ALLOCATION_START_ADDRESS = "127.220.1.1"
ALLOCATION_LAST_ADDRESS = "127.220.1.254"


@dataclass
class CliError(Exception):
    """Error type with exit code for CLI usage and runtime failures."""

    message: str
    exit_code: int = 1


@dataclass(frozen=True)
class ContainerDetails:
    """Resolved container metadata for one workload container."""

    name: str
    ip_address: str
    running: bool
    host_ip: str | None = None
    """The app's allocated host IP, or None when no ports publish."""


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _project_root() -> Path:
    cwd = Path.cwd().resolve()
    for candidate in (cwd, *cwd.parents):
        if (candidate / STATE_DIR_NAME / STATE_FILE_NAME).exists():
            return candidate
    return cwd


def _jjx_dir() -> Path:
    env_dir = os.environ.get("JJX_STATE_DIR")
    if env_dir:
        return Path(env_dir).resolve()
    return _project_root() / STATE_DIR_NAME


def _state_path() -> Path:
    return _jjx_dir() / STATE_FILE_NAME


def _hook_tools_dir() -> Path:
    return _jjx_dir() / HOOK_TOOLS_DIR_NAME


def _gitignore_path() -> Path:
    return _jjx_dir() / GITIGNORE_FILE_NAME


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        return data
    return {}


def _load_state() -> dict[str, Any]:
    path = _state_path()
    if not path.exists():
        return {"models": {}}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise CliError(f"invalid state file: {path}: {exc}") from None


def _save_state(state: dict[str, Any]) -> None:
    jjx = _jjx_dir()
    jjx.mkdir(parents=True, exist_ok=True)
    _write_gitignore_atomic()
    _hook_tools_dir().mkdir(parents=True, exist_ok=True)
    # Write to a temp file then atomically replace, so a concurrent _load_state
    # reader sees either the old or new file, never a half-written one. Pin 0644:
    # a container running under umask 0077 must not produce a state file the
    # host (or the next container) cannot read. Directory write access is
    # sufficient because of the rename; the file perms only need to allow reads.
    tmp_path = _state_path().with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(state, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    os.chmod(tmp_path, 0o644)
    os.replace(tmp_path, _state_path())


def _write_gitignore_atomic() -> None:
    """Write .jjx/.gitignore using temp-file + rename.

    In-place rewrite breaks once a container-side save has made the file
    root/170-owned: the host's next in-place write fails at any umask. The
    rename pattern keeps every writer working regardless of the old file's
    ownership (host or container).
    """
    tmp_path = _gitignore_path().with_suffix(".gitignore.tmp")
    tmp_path.write_text("*\n", encoding="utf-8")
    os.chmod(tmp_path, 0o644)
    os.replace(tmp_path, _gitignore_path())


def _first_busy_port(ip: str, ports: list[int]) -> int | None:
    """Return the first port the ip cannot bind, or None when all bind.

    The container runtime binds a real host socket for each published port,
    so a bind failure here predicts the refusal the runtime would report.
    An empty ports list binds nothing and is always free. A bind the OS
    refuses for privilege (EACCES, EPERM) is not busy: the runtime's
    daemon holds the privilege jjx lacks, so the port stays a candidate.
    """
    for port in sorted(set(ports)):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind((ip, port))
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EPERM):
                continue
            return port
    return None


def _claimed_host_ips(state: dict[str, Any]) -> set[str]:
    """Return the host IPs running apps hold, in any model.

    A workload records its host IP at app level. A virtual charm records it
    at app level too (copied from its info dict at deploy), and the info
    dict remains the in-model source of truth.
    """
    claimed: set[str] = set()
    from . import _virtual_registry

    for model in state.get("models", {}).values():
        for app in model.get("apps", {}).values():
            ip = app.get("host_ip")
            if ip:
                claimed.add(ip)
                continue
            kind = app.get("virtual_kind")
            if not kind:
                continue
            spec = _virtual_registry.get_spec(kind)
            if spec is None:
                continue
            info: dict[str, Any] = app.get(spec.info_key, {})
            if info.get("host_ip"):
                claimed.add(info["host_ip"])
    return claimed


def _allocate_host_ip(
    state: dict[str, Any],
    ports: list[int],
    start: str | None = None,
) -> str:
    """Return the first loopback IP at or after start that can take ports.

    Skips the IPs running apps hold and probes the rest upward for one that
    binds every port. start defaults to ALLOCATION_START_ADDRESS. A retry
    passes the IP after the one the runtime refused.
    """
    claimed = _claimed_host_ips(state)
    first = ipaddress.IPv4Address(start or ALLOCATION_START_ADDRESS)
    last = ipaddress.IPv4Address(ALLOCATION_LAST_ADDRESS)
    if first > last:
        raise CliError(f"Error: Unable to allocate beyond address: {ALLOCATION_LAST_ADDRESS}")
    candidate = first
    while candidate <= last:
        ip = str(candidate)
        if ip not in claimed and _first_busy_port(ip, ports) is None:
            return ip
        candidate += 1
    raise CliError(
        f"Error: No free host IP from {first} to {last} for ports: {sorted(set(ports))}"
    )


def _stable_host_ip(state: dict[str, Any], ports: list[int]) -> str:
    """Return STABLE_PORT_ADDRESS, or raise when a port on it is busy.

    --stable pins the address, so a busy port is an error, not a reason
    to scan upward.
    """
    ip = STABLE_PORT_ADDRESS
    if ip in _claimed_host_ips(state):
        raise CliError(f"Error: {ip} is already held by a running app.")
    busy = _first_busy_port(ip, ports)
    if busy is not None:
        raise CliError(f"Error: {ip} cannot bind port {busy}, already in use.")
    return ip


def _ip_after(ip: str) -> str:
    """Return the loopback IP one slot after ip."""
    return str(ipaddress.IPv4Address(ip) + 1)


def _publish_refused(exc: CliError) -> bool:
    """Return True when the runtime refused to bind a published port.

    The markers cover both runtimes: Docker says "port is already
    allocated" or "driver failed programming external connectivity";
    rootless Podman (rootlessport on 4.x, pasta on 5+) says "bind:
    address already in use" — verified on 4.9.3.
    """
    text = exc.message.lower()
    return any(
        marker in text
        for marker in (
            "port is already allocated",
            "address already in use",
            "driver failed programming external connectivity",
        )
    )


def _prepare_shared_dirs(workload_name: str | None = None) -> None:
    """Make the shared state directories writable by the host group.

    The charm runner runs as UID 170, which has no corresponding host user.
    Adding the host GID to the runner's groups and making the state directories
    group-writable (0775) lets 170 create state files (hook results, logs,
    pebble-ready markers) that the host can still read and remove — and vice
    versa. Call before starting any container that mounts .jjx.

    With a workload name, also pre-create the charm runner's socket directory
    (charm/containers/<workload>). The pebble-ready subprocess creates it inside
    the container otherwise, where the runner's umask leaves it 0755 and owned
    by UID 170 — permissions the host cannot relax, so later chmod-based setup
    and cleanup on it fail. Deploy's host-side precreation sidesteps that: the
    directory stays owned (and re-chmoddable) by the host.
    """
    modes = {
        _jjx_dir(): 0o775,
        _jjx_dir() / "charm": 0o775,
        _jjx_dir() / "pebble": 0o775,
    }
    if workload_name:
        modes[_jjx_dir() / "charm" / "containers" / workload_name] = 0o775
    for path, mode in modes.items():
        path.mkdir(parents=True, exist_ok=True)
        if path.is_dir():
            try:
                os.chmod(path, mode)
            except OSError:
                # An earlier container run may have left the directory owned by
                # UID 170; the host cannot chmod it. Group write on the parents
                # still lets teardown delete it (rmtree needs no ownership of
                # what it removes under a writable parent).
                pass


def _write_pebble_identity(jjx_dir: Path) -> Path:
    """Write .jjx/pebble/identities.yaml granting admin access to UID 170 and the host user.

    The file is passed to `pebble run --identities` by deploy. Pebble reads
    identities only from its state, seeded at daemon startup via that flag —
    simply placing the file in $PEBBLE has no effect.

    Why they're needed: the socket grants admin only to the daemon's own UID (or
    root). The charm runner (always 170) is rarely the daemon's UID — the daemon
    runs as the image's declared user (or root) — so without the 170 identity the
    charm's Container.push/replan/add-layer calls would be read-only. The host
    identity keeps host-side tools (borescope against .jjx/socket) working for
    any workload user, and grants nothing the host user doesn't already have:
    they control the containers, so the socket was never a boundary against
    them.
    """
    pebble_dir = jjx_dir / "pebble"
    pebble_dir.mkdir(parents=True, exist_ok=True)
    identity = yaml.safe_dump(
        {
            "identities": {
                "charm": {
                    "access": "admin",
                    "local": {"user-id": 170},
                },
                "host": {
                    "access": "admin",
                    "local": {"user-id": os.getuid()},
                },
            }
        },
        sort_keys=False,
    )
    path = pebble_dir / "identities.yaml"
    path.write_text(identity, encoding="utf-8")
    os.chmod(path, 0o664)
    return path


def _cleanup_model_artifacts() -> None:
    """Remove all project-local runtime state from .jjx/.

    The versioned pebble cache at ~/.cache/jjx/pebble-bin-<version> is preserved for reuse.
    """
    shutil.rmtree(_jjx_dir(), ignore_errors=True)


def _append_log(model_state: dict[str, Any], message: str) -> None:
    logs = model_state.setdefault("logs", [])
    logs.append(f"{_now_iso()} {message}")


# ---------------------------------------------------------------------------
# Relation state helpers
#
# Relations are stored in model_state["relations"] as a list of dicts:
#   {
#     "id": 0,
#     "interface": "postgresql_client",
#     "endpoints": {"fastapi-demo": "database", "postgresql-k8s": "database"},
#     "data": {
#       "fastapi-demo": {"app": {...}, "fastapi-demo/0": {...}},
#       "postgresql-k8s": {"app": {...}, "postgresql-k8s/0": {...}},
#     },
#   }
# ---------------------------------------------------------------------------


def _relations(model_state: dict[str, Any]) -> list[dict[str, Any]]:
    return model_state.setdefault("relations", [])


def _find_relation_by_id(model_state: dict[str, Any], relation_id: int) -> dict[str, Any] | None:
    for rel in _relations(model_state):
        if rel.get("id") == relation_id:
            return rel
    return None


def _find_relations_for_endpoint(
    model_state: dict[str, Any], app_name: str, endpoint_name: str
) -> list[dict[str, Any]]:
    result = []
    for rel in _relations(model_state):
        endpoints = rel.get("endpoints", {})
        if endpoints.get(app_name) == endpoint_name:
            result.append(rel)
    return result


def _next_relation_id(model_state: dict[str, Any]) -> int:
    relations = _relations(model_state)
    if not relations:
        return 0
    return max(rel.get("id", -1) for rel in relations) + 1


def _relation_data_bucket(
    relation: dict[str, Any], app_name: str, unit_name: str | None = None
) -> dict[str, str]:
    """Get the databag for an app or unit within a relation.

    If unit_name is None, returns the app databag; otherwise the unit databag.
    """
    data = relation.setdefault("data", {})
    app_data = data.setdefault(app_name, {})
    if unit_name is None:
        return app_data.setdefault("app", {})
    return app_data.setdefault(unit_name, {})


def _relation_remote_app(relation: dict[str, Any], local_app: str) -> str | None:
    """Return the remote app name for a relation, given the local app."""
    endpoints = relation.get("endpoints", {})
    for app_name in endpoints:
        if app_name != local_app:
            return app_name
    return None


# ---------------------------------------------------------------------------
# Secret state helpers
#
# Secrets are stored in model_state["secrets"] as a list of dicts:
#   {
#     "id": "secret://<uuid>/<id>",
#     "label": "...",              # owner label (app secrets) or None
#     "name": "...",               # user-facing name (user secrets) or None
#     "owner": "<app>" | "model",  # app name for app secrets, "model" for user secrets
#     "content": {...},            # latest revision content (revisions[-1])
#     "revisions": [{...}, ...],   # all revisions; index 0 == revision 1
#     "revision": 2,               # latest revision number
#     "grants": [{"app": "<app>", "relation_id": null, "unit": null}],
#     "rotate": "monthly" | None,
#     "expire": "<rfc3339>" | None,
#     "description": "..." | None,
#     "observers": {               # per-app observer tracking
#       "<app>": {"label": "<label>", "tracked_revision": 2}
#     },
#   }
# ---------------------------------------------------------------------------


def _secrets(model_state: dict[str, Any]) -> list[dict[str, Any]]:
    return model_state.setdefault("secrets", [])


def _next_secret_id(model_state: dict[str, Any]) -> str:
    """Generate a new secret ID in the canonical URI form."""
    model_uuid = model_state.get("uuid", "00000000-0000-0000-0000-000000000000")
    raw_id = uuid.uuid4().hex
    return f"secret://{model_uuid}/{raw_id}"


def _find_secret_by_id(model_state: dict[str, Any], secret_id: str) -> dict[str, Any] | None:
    # Normalize: accept "secret://uuid/id", "secret:id", or bare "id"
    normalized = _canonical_secret_id(secret_id, model_state.get("uuid", ""))
    for secret in _secrets(model_state):
        if secret.get("id") == normalized:
            return secret
    return None


def _find_secret_by_label(
    model_state: dict[str, Any], label: str, app_name: str | None = None
) -> dict[str, Any] | None:
    """Find a secret by label.

    If app_name is given, first check observer labels scoped to that app (so an
    observer can look up a secret by the label it assigned), then fall back to
    the owner label. If app_name is None, only the owner label is checked.
    """
    if app_name is not None:
        for secret in _secrets(model_state):
            observer = secret.get("observers", {}).get(app_name)
            if observer and observer.get("label") == label:
                return secret
    for secret in _secrets(model_state):
        if secret.get("label") == label:
            return secret
    return None


def _secret_revisions(secret: dict[str, Any]) -> list[dict[str, str]]:
    """Return the revision content list, migrating the legacy single-content form."""
    revisions = secret.get("revisions")
    if isinstance(revisions, list):
        return revisions
    content = secret.get("content", {})
    migrated = [content]
    secret["revisions"] = migrated
    return migrated


def _secret_latest_revision(secret: dict[str, Any]) -> int:
    return int(secret.get("revision", 1))


def _secret_content_for_revision(secret: dict[str, Any], revision: int) -> dict[str, str]:
    revisions = _secret_revisions(secret)
    idx = revision - 1
    if 0 <= idx < len(revisions):
        return dict(revisions[idx])
    # Fallback to latest content if revision out of range.
    return dict(secret.get("content", {}))


def _secret_observer(secret: dict[str, Any], app_name: str) -> dict[str, Any]:
    observers = secret.setdefault("observers", {})
    return observers.setdefault(app_name, {"label": None, "tracked_revision": None})


def _secret_grants(secret: dict[str, Any]) -> list[dict[str, Any]]:
    return secret.setdefault("grants", [])


def _canonical_secret_id(secret_id: str, model_uuid: str) -> str:
    """Normalize a secret ID to the canonical secret://<uuid>/<id> form."""
    secret_id = secret_id.strip()
    if secret_id.startswith("secret://"):
        return secret_id
    if secret_id.startswith("secret:"):
        bare = secret_id[len("secret:") :]
        return f"secret://{model_uuid}/{bare}" if model_uuid else f"secret:{bare}"
    # Bare ID
    return f"secret://{model_uuid}/{secret_id}" if model_uuid else f"secret:{secret_id}"


def _secret_uri_for_juju(secret: dict[str, Any]) -> str:
    """Return the secret URI in the ``secret:<id>`` form jubilant/ops expect.

    jubilant's SecretURI parses the unique identifier from the last ``/``
    segment of a ``secret://<uuid>/<id>`` URI, or from ``secret:<id>``. We
    return the shorter ``secret:<id>`` form to match real Juju CLI output.
    """
    full = secret.get("id", "")
    if full.startswith("secret://"):
        return "secret:" + full.rsplit("/", 1)[-1]
    return full


def _require_model_name(state: dict[str, Any], model: str | None) -> str:
    if model:
        if model not in state.get("models", {}):
            raise CliError(f"ERROR model {model} does not exist")
        return model

    models = state.get("models", {})
    if len(models) == 1:
        return next(iter(models))

    raise CliError("ERROR no model selected; use --model")


def _sanitize_container_name(name: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9_.-]", "-", name)
    return safe[:128]


# The UID:GID the charm runner always runs as. Real Juju runs charm code as
# user 170 when charm-user is non-root; jjx runs it as 170 unconditionally.
CHARM_RUNNER_USER = "170:170"


def _charm_runner_user() -> str:
    """Return the ``--user`` value for the charm runner container.

    Always 170:170 — jjx never runs charm code as root, regardless of what the
    charm declares. ``charm-user: root``/``sudoer`` fail the deploy (see
    _cmd_deploy._check_charm_user); unset is treated as non-root with a
    warning. This is a deliberate divergence from real Juju, which runs charm
    code as root when charm-user is unset: jjx shows the charm its destination
    (non-root), not its legacy (root).

    UID 170 has no corresponding host user, so for its writes into the shared
    state directories to survive, the directories are group-writable and both
    containers carry the host group (see _prepare_shared_dirs).
    """
    return CHARM_RUNNER_USER


def _split_resource(raw: str) -> tuple[str, str]:
    if "=" not in raw:
        raise CliError(f"invalid --resource value: {raw}")
    key, value = raw.split("=", 1)
    return key, value


def _default_config(charm_root: Path) -> dict[str, Any]:
    data = _read_yaml(charm_root / "charmcraft.yaml")
    config = data.get("config", {}).get("options", {})
    defaults: dict[str, Any] = {}
    if not isinstance(config, dict):
        return defaults
    for key, spec in config.items():
        if isinstance(spec, dict) and "default" in spec:
            defaults[key] = spec["default"]
    return defaults


def _discover_charm_source(charm_path: str, app_name: str) -> Path:
    charm_arg = Path(charm_path)
    cwd = _project_root()

    if charm_arg.suffix == ".charm":
        candidate = charm_arg if charm_arg.is_absolute() else cwd / charm_arg
        if candidate.parent == cwd and (cwd / "src" / "charm.py").exists():
            return cwd

    if (cwd / "src" / "charm.py").exists() and (cwd / "charmcraft.yaml").exists():
        return cwd

    for child in cwd.iterdir() if cwd.exists() else []:
        if not child.is_dir():
            continue
        if not (child / "src" / "charm.py").exists():
            continue
        text = (child / "charmcraft.yaml").read_text(encoding="utf-8")
        if f"name: {app_name}" in text:
            return child

    raise CliError("unable to discover charm source for deployment")


def _status_dict(
    status: str = "maintenance",
    message: str = "initializing",
) -> dict[str, Any]:
    return {"status": status, "message": message, "status-data": {}}


def _check_docker_available() -> None:
    """Fail fast with a clear message if the runtime is not reachable.

    Runs ``<binary> info`` so the user gets an immediate, clear error instead
    of a confusing ``failed to connect to the docker API`` surfaced later
    from pytest. Raises :class:`CliError` if the binary is missing or the
    daemon is not running. The error names the runtime it could not reach.
    """
    binary = container_binary()
    if shutil.which(binary) is None:
        raise CliError(f"Error: '{binary}' not found on PATH.")
    try:
        subprocess.run(
            [binary, "info"],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError:
        if binary == "podman":
            raise CliError("Error: Podman is not running.") from None
        raise CliError("Error: Docker is not running.") from None


def _docker_run(
    image: str,
    container_name: str,
    mounts: list[tuple[str, str, bool]] | None = None,
    tmpfs_mounts: list[str] | None = None,
    host_ip: str | None = None,
    publish_ports: list[int] | None = None,
    env: dict[str, str] | None = None,
    user: str | None = None,
    workdir: str | None = None,
    entrypoint: str | None = None,
    command: list[str] | None = None,
    network: str | None = None,
    group_add: str | None = None,
) -> str:
    binary = container_binary()
    cmd = [
        binary,
        "run",
        "--detach",
        "--restart",
        "unless-stopped",
        "--name",
        container_name,
    ]

    if network:
        cmd.extend(["--network", network])

    if group_add:
        cmd.extend(["--group-add", group_add])

    if host_ip:
        for port in sorted(publish_ports or []):
            cmd.extend(["--publish", f"{host_ip}:{port}:{port}"])

    for src, dst, read_only in mounts or []:
        mode = "ro" if read_only else "rw"
        cmd.extend(["--volume", f"{src}:{dst}:{mode}"])

    for tmpfs in tmpfs_mounts or []:
        cmd.extend(["--tmpfs", tmpfs])

    for key, value in (env or {}).items():
        cmd.extend(["--env", f"{key}={value}"])

    if user:
        cmd.extend(["--user", user])

    if workdir:
        cmd.extend(["--workdir", workdir])

    if entrypoint:
        cmd.extend(["--entrypoint", entrypoint])

    cmd.append(image)
    if command:
        cmd.extend(command)

    try:
        proc = subprocess.run(cmd, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        raise CliError(
            exc.stderr.strip() or exc.stdout.strip() or f"{binary} run failed"
        ) from None
    return proc.stdout.strip()


def _docker_restart(container_name: str, timeout: float = 30.0) -> None:
    """Restart a container via ``<binary> restart``."""
    binary = container_binary()
    try:
        subprocess.run(
            [binary, "restart", "--time", "10", container_name],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=True,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise CliError(f"{binary} restart failed for {container_name}: {exc}") from None


def _docker_rm(container_name: str) -> None:
    binary = container_binary()
    # Docker's `rm -f` SIGKILLs; Podman's stops first and waits out a
    # 10-second timeout on SIGTERM-ignoring containers, so pass --time 0
    # there. Docker does not support --time on rm.
    cmd = [binary, "rm", "--force"]
    if binary == "podman":
        cmd.extend(["--time", "0"])
    cmd.append(container_name)
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
    )
    # Wait for the container to be fully removed. Without this, a subsequent
    # _docker_run with the same name can race with the old container's cleanup,
    # causing issues like postgres reporting "the database system is shutting down".
    # We check both `inspect` (for the container object) and `ps --all`
    # (for the container listing), because `ps --all` can lag behind
    # `inspect` briefly after `rm --force`.
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        inspect_result = subprocess.run(
            [binary, "inspect", "--format", "{{.State.Status}}", container_name],
            capture_output=True,
            text=True,
            check=False,
        )
        if inspect_result.returncode != 0:
            # Container no longer exists according to inspect.
            # Double-check it's also gone from `ps --all`.
            ps_result = subprocess.run(
                [
                    binary,
                    "ps",
                    "--all",
                    "--filter",
                    f"name=^{container_name}$",
                    "--format",
                    "{{.Names}}",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if not ps_result.stdout.strip():
                break
        time.sleep(0.1)
    else:
        # The poll timed out with the container still present: the removal
        # failed. Raise rather than print Removed unconditionally, so the
        # failure surfaces instead of masking a still-running container.
        raise CliError(
            f"failed to remove container {container_name}: "
            f"{result.stderr.strip() or result.stdout.strip() or 'still present after 10s'}"
        )
    print(f"Removed {container_name}")


def _docker_container_details(container_name: str) -> ContainerDetails:
    binary = container_binary()
    try:
        proc = subprocess.run(
            [
                binary,
                "inspect",
                "--format",
                "{{.Name}}|{{.State.Running}}|{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
                container_name,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as exc:
        raise CliError(
            f"failed to inspect container {container_name}: {exc.stderr.strip()}"
        ) from None

    name, separator, remainder = proc.stdout.rstrip("\n").partition("|")
    running_str, separator2, ip_address = remainder.partition("|")
    if not separator or not separator2:
        raise CliError(f"failed to inspect container {container_name}: unexpected {binary} output")

    running_value = running_str.strip().lower()
    if running_value not in {"true", "false"}:
        raise CliError(f"failed to inspect container {container_name}: unexpected running state")

    running = running_value == "true"
    normalized_name = name.strip().lstrip("/") or container_name
    ip_address = ip_address.strip()
    if running and not ip_address:
        raise CliError(f"container {normalized_name} has no IP address (is it running?)")

    return ContainerDetails(
        name=normalized_name,
        ip_address=ip_address,
        running=running,
    )


def _docker_container_ip(container_name: str) -> str:
    return _docker_container_details(container_name).ip_address


def _running_workload_container() -> ContainerDetails | None:
    """Find the charm's workload container, if it is running.

    Only non-virtual apps (the real charm) are considered — virtual charm
    containers (postgres, COS) should not keep jjx alive on their own.

    The returned details carry the app's allocated host IP, or None when
    no ports publish.
    """
    state = _load_state()
    for model_state in state.get("models", {}).values():
        apps = model_state.get("apps", {})
        if not isinstance(apps, dict):
            continue
        for app_state in apps.values():
            if not isinstance(app_state, dict):
                continue
            if app_state.get("virtual"):
                continue
            container_name = app_state.get("container_name")
            if not isinstance(container_name, str) or not container_name:
                continue
            try:
                container = _docker_container_details(container_name)
            except CliError:
                continue
            if container.running:
                return replace(container, host_ip=app_state.get("host_ip"))
    return None


def _docker_list_model_containers(model_name: str) -> list[str]:
    model_prefix = _sanitize_container_name(f"{model_name}-")
    try:
        proc = subprocess.run(
            [container_binary(), "ps", "--all", "--format", "{{.Names}}"],
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError:
        return []

    names = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return [name for name in names if name.startswith(model_prefix)]


# Prefix used by _cmd_deploy._copy_image_pebble_layers for its throwaway
# helper container. The helper is created with `create` and removed in
# a `finally` block, but if the process is interrupted (e.g. Ctrl-C) between
# create and the `finally`, the container is orphaned. It is not tracked in
# state.json (it's intentionally transient), so teardown must sweep for it by
# name prefix.
_LAYER_COPY_PREFIX = "jjx-layer-copy-"


def _remove_layer_copy_containers() -> None:
    """Remove any orphaned ``jjx-layer-copy-*`` helper containers.

    These throwaway containers are created by deploy to extract baked-in
    Pebble layers from an OCI image. They are removed in a ``finally`` block
    when deploy runs to completion, but a Ctrl-C mid-deploy can orphan them.
    They are not tracked in state, so this sweep is the only way they get
    cleaned up.
    """
    try:
        proc = subprocess.run(
            [container_binary(), "ps", "--all", "--format", "{{.Names}}"],
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError:
        return
    for line in proc.stdout.splitlines():
        name = line.strip()
        if name.startswith(_LAYER_COPY_PREFIX):
            _docker_rm(name)


def _resolve_uv_python() -> Path:
    """Find a uv-managed Python installation to bind-mount into the charm runner.

    The charm runner container is a minimal image with no Python — the
    interpreter is bind-mounted from the host.  This requires a standalone
    Python *directory* (not a single binary), which is why we need a
    uv-managed Python (e.g. ``~/.local/share/uv/python/cpython-3.14.0-…``).

    If the charm's ``.venv/bin/python`` already points to a uv-managed
    Python, that directory is returned directly.  Otherwise (e.g. the venv
    uses system Python), we ask ``uv python find`` for a uv-managed Python
    matching the venv's version, downloading one if necessary.
    """
    venv_python = _project_venv_python()
    if venv_python is None:
        raise CliError("charm .venv not found; run 'uv sync' first")
    real_python = venv_python.resolve()
    # uv Python is at ~/.local/share/uv/python/cpython-3.X.Y-.../bin/python3.X
    # The directory we want to bind-mount is the cpython-3.X.Y-... directory.
    python_dir = real_python.parent.parent
    if "cpython" in python_dir.name and "uv" in str(python_dir):
        return python_dir
    # The venv's Python is not uv-managed (e.g. system Python on a CI runner).
    # Use ``uv python find`` to locate (or download) a uv-managed Python with
    # the same major.minor version, so we have a standalone directory to
    # bind-mount into the charm runner container.
    version = _python_version(real_python)
    return _find_uv_python(version)


def _python_version(python_binary: Path) -> str:
    """Return the ``major.minor`` version of *python_binary* (e.g. ``3.12``)."""
    proc = subprocess.run(
        [
            str(python_binary),
            "-c",
            "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise CliError(
            f"could not determine Python version of {python_binary}: {proc.stderr.strip()}"
        )
    version = proc.stdout.strip()
    if not re.fullmatch(r"\d+\.\d+", version):
        raise CliError(f"unexpected Python version output from {python_binary}: {version!r}")
    return version


def _find_uv_python(version: str) -> Path:
    """Use ``uv python find`` to locate a uv-managed Python for *version*.

    If no managed Python is installed, ``uv python install`` is called to
    download one, then the lookup is retried.
    """
    uv_binary = shutil.which("uv")
    if uv_binary is None:
        raise CliError(
            "charm Python is not uv-managed and uv is not on PATH; "
            "install uv or use a uv-managed Python"
        )
    # Clear VIRTUAL_ENV and UV_PYTHON so that ``uv python find`` doesn't
    # pick up the active venv or the UV_PYTHON override (which may point to
    # system Python) — we want a uv-managed Python specifically.
    clean_env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "UV_PYTHON")}
    try:
        proc = subprocess.run(
            [uv_binary, "python", "find", "--no-project", "--managed-python", version],
            capture_output=True,
            text=True,
            check=True,
            env=clean_env,
        )
    except subprocess.CalledProcessError:
        # No uv-managed Python for this version is installed.  Download one
        # and retry the lookup.
        print(
            f"No uv-managed Python {version} found; downloading one...",
            flush=True,
        )
        try:
            subprocess.run(
                [uv_binary, "python", "install", version],
                capture_output=True,
                text=True,
                check=True,
                env=clean_env,
            )
        except subprocess.CalledProcessError as install_exc:
            raise CliError(
                f"could not find or install a uv-managed Python {version}: "
                f"{install_exc.stderr.strip() or install_exc.stdout.strip()}"
            ) from None
        try:
            proc = subprocess.run(
                [uv_binary, "python", "find", "--no-project", "--managed-python", version],
                capture_output=True,
                text=True,
                check=True,
                env=clean_env,
            )
        except subprocess.CalledProcessError as exc:
            raise CliError(
                f"could not find a uv-managed Python {version} after install: "
                f"{exc.stderr.strip() or exc.stdout.strip()}"
            ) from None
    managed_python = Path(proc.stdout.strip()).resolve()
    python_dir = managed_python.parent.parent
    if "cpython" not in python_dir.name or "uv" not in str(python_dir):
        raise CliError(
            f"uv python find returned an unexpected path ({managed_python}); "
            "jjx currently requires uv-managed Python"
        )
    return python_dir


def _container_python_binary(python_dir: Path) -> str:
    """Return the container-internal Python binary path (e.g. ``/python/bin/python3.14``)."""
    # The uv Python directory has a bin/ folder with python3.XX
    bin_dir = python_dir / "bin"
    for candidate in sorted(bin_dir.iterdir()):
        if candidate.name.startswith("python3."):
            return f"/python/bin/{candidate.name}"
    raise CliError(f"could not find python3.X binary in {bin_dir}")


def _charm_runner_name(model_name: str) -> str:
    """Return the container name for the charm runner.

    The charm runner is named ``<model>-operator``, mirroring the postgres
    naming convention (``<model>-<app>-postgres``) — no app name, just a
    fixed suffix.
    """
    return _sanitize_container_name(f"{model_name}-operator")


def _docker_pull_with_retry(image: str) -> None:
    """Pull a container image, retrying on failure with linear backoff.

    Skips the pull when the image is already present locally. Retries up to
    3 times (5s, then 10s) and prints a message on each retry. Retries
    ``<binary> pull`` rather than ``<binary> run`` — retrying container
    creation would leave orphaned containers behind.
    """
    binary = container_binary()
    inspect = subprocess.run(
        [binary, "image", "inspect", image],
        capture_output=True,
        text=True,
        check=False,
    )
    if inspect.returncode == 0:
        return

    delays = (5, 10)
    last_exc: subprocess.CalledProcessError | None = None
    for attempt in range(1, 4):
        print(f"Pulling image {image} ...", flush=True)
        try:
            subprocess.run(
                [binary, "pull", image],
                check=True,
                capture_output=True,
                text=True,
            )
            return
        except subprocess.CalledProcessError as exc:
            last_exc = exc
            if attempt >= 3:
                break
            print(
                f"  pull failed (attempt {attempt}/3): "
                f"{exc.stderr.strip() or exc.stdout.strip() or 'unknown error'}; "
                f"retrying in {delays[attempt - 1]}s",
                flush=True,
            )
            time.sleep(delays[attempt - 1])

    raise CliError(
        f"failed to pull image {image} after 3 attempts: "
        f"{last_exc.stderr.strip() or last_exc.stdout.strip() if last_exc else 'unknown error'}"
    ) from None


def _ensure_charm_runner_image() -> None:
    """Pull the charm runner image if it is not present locally."""
    _docker_pull_with_retry(CHARM_RUNNER_IMAGE)


def _start_charm_runner(
    model_name: str,
    workload_container_name: str,
    app_state: dict[str, Any],
) -> str:
    """Start the charm runner container and return its name.

    The charm runner shares the workload container's network namespace
    (``--network=container:<workload>``), so ``localhost`` inside the charm
    runner reaches the workload directly — matching real K8s pod semantics.
    """
    charm_runner_name = _charm_runner_name(model_name)
    _docker_rm(charm_runner_name)

    python_dir = _resolve_uv_python()
    container_python = _container_python_binary(python_dir)
    project_root = _project_root()
    jjx_dir = _jjx_dir()
    venv_dir = project_root / ".venv"
    # Parent of the jjx package directory. In a dev checkout this is
    # <repo>/src; when installed as a uv tool this is site-packages.
    # Either way, mounting it at /jjx-src and adding /jjx-src to PYTHONPATH
    # makes `import jjx` work inside the charm runner container.
    package_root = Path(__file__).resolve().parents[1]

    workload = app_state.get("workload", "")
    if not isinstance(workload, str) or not workload:
        raise CliError("application has no workload container configured")

    # Determine the venv site-packages directory for PYTHONPATH.
    venv_site_packages = _venv_site_packages(venv_dir, container_python)

    mounts: list[tuple[str, str, bool]] = [
        (str(python_dir), "/python", True),
        (str(venv_dir), "/venv", True),
        (str(package_root), "/jjx-src", True),
        (str(jjx_dir / "charm"), "/charm", False),
        (str(jjx_dir), "/jjx", False),
    ]

    pythonpath_parts = []
    if venv_site_packages:
        pythonpath_parts.append(f"/venv/lib/{venv_site_packages}")
    # /jjx-src is the parent of the jjx package directory, so `import jjx`
    # works for both dev checkouts and installed tools.
    pythonpath_parts.append("/jjx-src")
    pythonpath_parts.append("/charm/lib")
    container_pythonpath = ":".join(pythonpath_parts)

    container_id = _docker_run(
        CHARM_RUNNER_IMAGE,
        charm_runner_name,
        mounts=mounts,
        network=f"container:{workload_container_name}",
        env={
            "PYTHONPATH": container_pythonpath,
            "TERM": "dumb",
            # The chiseled image has passwd entries only for root and app (101):
            # UID 170 cannot resolve a home directory, which confuses tools
            # that write dotfiles. /tmp is writable by all UIDs and stateless.
            "HOME": "/tmp",
            # Never write __pycache__ to the bind-mounted /charm: 170-owned
            # bytecode would break rmtree on the next _stage_runtime_charm.
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        user=_charm_runner_user(),
        # Give the charm runner the shared-state group so its files in the
        # shared state directories remain readable/removable by the host.
        group_add=_shared_dir_group(),
        workdir="/charm",
        entrypoint=container_python,
        command=["-c", "import time; time.sleep(999999)"],
    )

    app_state["charm_runner_name"] = charm_runner_name
    app_state["charm_runner_id"] = container_id
    app_state["container_python"] = container_python
    app_state["container_pythonpath"] = container_pythonpath

    return charm_runner_name


def _venv_site_packages(venv_dir: Path, container_python: str) -> str:
    """Return the site-packages directory name relative to /venv, or empty string.

    e.g. ``python3.14/site-packages`` — the path inside the container would be
    ``/venv/lib/python3.14/site-packages``.
    """
    # container_python is like "/python/bin/python3.14"
    py_version = container_python.rsplit("python", 1)[-1]  # e.g. "3.14"
    if not py_version:
        return ""
    # venv site-packages is at .venv/lib/python3.XX/site-packages
    candidate = venv_dir / "lib" / f"python{py_version}" / "site-packages"
    if candidate.is_dir():
        return f"python{py_version}/site-packages"
    return ""


def _docker_exec(
    container_name: str,
    command: list[str],
    env: dict[str, str] | None = None,
    timeout: float | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run a command inside a container via ``<binary> exec``."""
    binary = container_binary()
    cmd = [binary, "exec"]
    for key, value in (env or {}).items():
        cmd.extend(["-e", f"{key}={value}"])
    cmd.append(container_name)
    cmd.extend(command)
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=check,
        )
    except subprocess.CalledProcessError as exc:
        raise CliError(
            f"{binary} exec failed in {container_name}: {exc.stderr.strip() or exc.stdout.strip()}"
        ) from None
    except subprocess.TimeoutExpired as exc:
        raise CliError(f"{binary} exec timed out in {container_name}: {exc}") from None


def _wait_for_charm_runner_socket(
    charm_runner_name: str,
    container_python: str,
    timeout: float = 20.0,
) -> None:
    """Wait for the Pebble socket to be connectable inside the charm runner."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = subprocess.run(
            [
                container_binary(),
                "exec",
                charm_runner_name,
                container_python,
                "-c",
                (
                    "import socket; s=socket.socket(socket.AF_UNIX); s.settimeout(0.5); "
                    "s.connect('/jjx/socket'); s.close()"
                ),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            return
        time.sleep(0.1)
    raise CliError(f"timed out waiting for pebble socket in charm runner {charm_runner_name}")


def _pebble_cache_path() -> Path:
    """Return the cache path for the pinned Pebble version.

    The path is versioned (e.g. ``pebble-bin-v1.32.1``) so bumping
    :data:`jjx._version.PEBBLE_VERSION` triggers a fresh download rather than
    reusing a stale binary from a previous jjx release.
    """
    return Path.home() / ".cache" / "jjx" / f"pebble-bin-{PEBBLE_VERSION}"


def _resolve_pebble_binary() -> Path:
    cache_path = _pebble_cache_path()
    if cache_path.exists():
        return cache_path

    arch_map = {
        "x86_64": "amd64",
        "amd64": "amd64",
        "aarch64": "arm64",
        "arm64": "arm64",
    }
    arch = arch_map.get(os.uname().machine)
    if not arch:
        raise CliError(f"unsupported architecture for pebble download: {os.uname().machine}")

    # Construct the download URL directly from the pinned tag. The asset
    # naming pattern (pebble_<tag>_linux_<arch>.tar.gz) is stable across
    # Pebble releases, so we don't need to query the GitHub Releases API
    # for metadata — that API is rate-limited for unauthenticated requests
    # (60/hour per IP), which caused CI failures on shared runner IPs.
    asset_name = f"pebble_{PEBBLE_VERSION}_linux_{arch}.tar.gz"
    download_url = PEBBLE_RELEASES_DOWNLOAD.format(tag=PEBBLE_VERSION, asset=asset_name)

    cache_path.parent.mkdir(parents=True, exist_ok=True)

    # Retry the download with the same linear backoff as image pulls.
    delays = (5, 10)
    last_exc: Exception | None = None
    for attempt in range(1, 4):
        try:
            _download_pebble_binary(download_url, asset_name, cache_path)
            cache_path.chmod(0o755)
            return cache_path
        except (HTTPError, URLError, TimeoutError, tarfile.TarError, OSError, CliError) as exc:
            last_exc = exc
            if attempt >= 3:
                break
            print(
                f"  pebble download failed (attempt {attempt}/3): {exc}; "
                f"retrying in {delays[attempt - 1]}s",
                flush=True,
            )
            time.sleep(delays[attempt - 1])

    raise CliError(f"failed to download pebble after 3 attempts: {last_exc}") from None


def _download_pebble_binary(download_url: str, asset_name: str, cache_path: Path) -> None:
    """Download and extract the pebble binary from the GitHub release archive.

    Raises on any HTTP, URL, timeout, tar, or OS error so the caller can retry.
    """
    request = Request(download_url, headers={"User-Agent": "jjx"})
    with urlopen(request, timeout=60) as response:
        archive_bytes = io.BytesIO(response.read())
        with tarfile.open(fileobj=archive_bytes, mode="r:gz") as archive:
            member = next(
                (
                    item
                    for item in archive.getmembers()
                    if item.name.endswith("/pebble") or item.name == "pebble"
                ),
                None,
            )
            if member is None:
                raise CliError(f"pebble archive did not contain a pebble binary: {asset_name}")
            extracted = archive.extractfile(member)
            if extracted is None:
                raise CliError(f"failed to extract pebble binary from {asset_name}")
            cache_path.write_bytes(extracted.read())


def _project_venv_python() -> Path | None:
    venv_bin = _project_root() / ".venv" / "bin"
    for name in ("python3", "python"):
        candidate = venv_bin / name
        if candidate.exists():
            return candidate
    return None


def _project_venv_bin() -> Path | None:
    venv_bin = _project_root() / ".venv" / "bin"
    if venv_bin.is_dir():
        return venv_bin
    return None


def _python_executable() -> str:
    """Return the container-internal Python path for hook tool scripts.

    Hook tools run inside the charm runner container, so the Python path must
    be container-internal (e.g. ``/python/bin/python3.14``).
    """
    python_dir = _resolve_uv_python()
    return _container_python_binary(python_dir)


def _ensure_hook_tools(python_exe: str) -> None:
    tools = [
        "application-version-set",
        "config-get",
        "status-get",
        "status-set",
        "is-leader",
        "juju-log",
        "relation-ids",
        "relation-list",
        "relation-get",
        "relation-set",
        "relation-model-get",
        "secret-add",
        "secret-get",
        "secret-grant",
        "secret-info-get",
        "secret-ids",
        "secret-remove",
        "secret-revoke",
        "secret-set",
        "network-get",
        "action-get",
        "action-set",
        "action-fail",
        "action-log",
    ]
    root = _hook_tools_dir()
    root.mkdir(parents=True, exist_ok=True)
    for tool in tools:
        path = root / tool
        path.write_text(
            (
                f"#!{python_exe}\n"
                "import sys\n"
                "import jjx\n"
                f'raise SystemExit(jjx.run_hook_tool("{tool}", sys.argv[1:]))\n'
            ),
            encoding="utf-8",
        )
        path.chmod(0o755)


def _stage_runtime_charm(charm_source: Path, runtime_charm_dir: Path) -> None:
    runtime_charm_dir.mkdir(parents=True, exist_ok=True)

    # Copy src/ and lib/ rather than symlinking — the charm runner container
    # only has runtime_charm_dir bind-mounted at /charm, so symlinks pointing
    # to host paths would be unreachable inside the container.
    src_link = runtime_charm_dir / "src"
    if src_link.exists() or src_link.is_symlink():
        if src_link.is_dir() and not src_link.is_symlink():
            shutil.rmtree(src_link)
        else:
            src_link.unlink()
    shutil.copytree(charm_source / "src", src_link)

    # Stage the lib/ directory (charm libraries) if it exists.
    lib_source = charm_source / "lib"
    if lib_source.is_dir():
        lib_link = runtime_charm_dir / "lib"
        if lib_link.exists() or lib_link.is_symlink():
            if lib_link.is_dir() and not lib_link.is_symlink():
                shutil.rmtree(lib_link)
            else:
                lib_link.unlink()
        shutil.copytree(lib_source, lib_link)

    data = _read_yaml(charm_source / "charmcraft.yaml")

    metadata: dict[str, Any] = {}
    for key in (
        "name",
        "summary",
        "description",
        "charm-user",
        "containers",
        "resources",
        "requires",
        "provides",
        "peers",
        "storage",
    ):
        if key in data:
            metadata[key] = data[key]

    (runtime_charm_dir / "metadata.yaml").write_text(
        yaml.safe_dump(metadata, sort_keys=False),
        encoding="utf-8",
    )
    # ops reads charm-user from metadata.yaml (Charmcraft packs it there from
    # charmcraft.yaml), so stage it. jjx always runs the charm as non-root, so
    # if the charm leaves it unset, stage what jjx actually does: non-root.
    if "charm-user" not in metadata:
        with (runtime_charm_dir / "metadata.yaml").open("a", encoding="utf-8") as f:
            f.write("charm-user: non-root\n")
    (runtime_charm_dir / "config.yaml").write_text(
        yaml.safe_dump(data.get("config", {}), sort_keys=False),
        encoding="utf-8",
    )
    # ops reads actions from a separate actions.yaml file.
    actions = data.get("actions")
    if actions:
        (runtime_charm_dir / "actions.yaml").write_text(
            yaml.safe_dump(actions, sort_keys=False),
            encoding="utf-8",
        )


def _ensure_runtime_layout(app_state: dict[str, Any]) -> None:
    charm_source = Path(app_state["charm_source"]).resolve()
    runtime_charm_dir = _jjx_dir() / "charm"
    _stage_runtime_charm(charm_source, runtime_charm_dir)
    app_state["runtime"] = {"charm_dir": str(runtime_charm_dir)}


def _build_charm_env(
    model_name: str,
    model_state: dict[str, Any],
    app_name: str,
    app_state: dict[str, Any],
    hook_name: str,
    dispatch_path: str,
    workload_name: str | None = None,
    relation: dict[str, Any] | None = None,
    secret: dict[str, Any] | None = None,
    secret_revision: int | None = None,
    action_name: str | None = None,
    action_uuid: str | None = None,
) -> dict[str, str]:
    unit_name = app_state.get("unit", f"{app_name}/0")

    env: dict[str, str] = {}
    env.update(
        {
            "JUJU_DISPATCH_PATH": dispatch_path,
            "JUJU_HOOK_NAME": hook_name,
            "JUJU_MODEL_NAME": model_name,
            "JUJU_MODEL_UUID": model_state["uuid"],
            "JUJU_UNIT_NAME": unit_name,
            # ops's JujuVersion parser accepts only major.minor[.patch]; the
            # -release-arch suffix used for the jubilant-facing version string
            # would be rejected here, so JUJU_VERSION is the bare form.
            "JUJU_VERSION": JUJU_VERSION,
            # Inside the charm runner container, the charm directory is
            # bind-mounted at /charm, matching the path real Juju uses.
            "JUJU_CHARM_DIR": "/charm",
            # Hook tools run inside the charm runner where cwd is /charm; they
            # need to find .jjx/state.json, so pass the state directory explicitly.
            "JJX_STATE_DIR": "/jjx",
        }
    )

    if workload_name:
        env["JUJU_WORKLOAD_NAME"] = workload_name
    else:
        env.pop("JUJU_WORKLOAD_NAME", None)

    if relation is not None:
        endpoint = relation.get("endpoints", {}).get(app_name, "")
        remote_app = _relation_remote_app(relation, app_name)
        env["JUJU_RELATION"] = endpoint
        env["JUJU_RELATION_ID"] = f"{endpoint}:{relation['id']}"
        if remote_app:
            env["JUJU_REMOTE_APP"] = remote_app
            env["JUJU_REMOTE_UNIT"] = f"{remote_app}/0"
    else:
        for var in ("JUJU_RELATION", "JUJU_RELATION_ID", "JUJU_REMOTE_APP", "JUJU_REMOTE_UNIT"):
            env.pop(var, None)

    if secret is not None:
        # ops canonicalizes the secret id to "secret:<id>" form; pass the
        # full URI so the charm's get_secret(id=...) resolves correctly.
        env["JUJU_SECRET_ID"] = _secret_uri_for_juju(secret)
        observer = secret.get("observers", {}).get(app_name, {})
        label = observer.get("label") or secret.get("label")
        if label:
            env["JUJU_SECRET_LABEL"] = label
        else:
            env.pop("JUJU_SECRET_LABEL", None)
        if secret_revision is not None:
            env["JUJU_SECRET_REVISION"] = str(secret_revision)
        else:
            env.pop("JUJU_SECRET_REVISION", None)
    else:
        for var in ("JUJU_SECRET_ID", "JUJU_SECRET_LABEL", "JUJU_SECRET_REVISION"):
            env.pop(var, None)

    if action_name is not None and action_uuid is not None:
        env["JUJU_ACTION_NAME"] = action_name
        env["JUJU_ACTION_UUID"] = action_uuid
    else:
        for var in ("JUJU_ACTION_NAME", "JUJU_ACTION_UUID"):
            env.pop(var, None)

    # Hook tools are at /jjx/hook-tools inside the charm runner container.
    env["PATH"] = "/jjx/hook-tools:/usr/bin:/bin"
    # Hook tools do `import jjx`, so they need the same PYTHONPATH as the
    # charm runner container itself.  exec does NOT inherit env vars
    # set at run time, so we must pass it explicitly.
    pythonpath = app_state.get("container_pythonpath")
    if pythonpath:
        env["PYTHONPATH"] = pythonpath
    # The charm runner runs as UID 170, which cannot resolve a home directory
    # in the chiseled image (passwd has only root and app). Give hooks the same
    # writable, stateless HOME as the runner container itself.
    env["HOME"] = "/tmp"
    # Never write __pycache__ into the bind-mounted /charm or /jjx trees from a
    # hook exec: 170-owned bytecode would break the host's next stage/clean.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run_charm_event(
    model_name: str,
    app_name: str,
    hook_name: str,
    dispatch_path: str,
    workload_name: str | None = None,
    relation: dict[str, Any] | None = None,
    secret: dict[str, Any] | None = None,
    secret_revision: int | None = None,
    action_name: str | None = None,
    action_uuid: str | None = None,
) -> None:
    state = _load_state()
    model_state = state["models"][model_name]
    app_state = model_state["apps"][app_name]

    _ensure_runtime_layout(app_state)
    _save_state(state)

    hook_tool_python = _python_executable()
    _ensure_hook_tools(hook_tool_python)

    runtime = app_state.get("runtime") or {}
    charm_root = Path(runtime.get("charm_dir", app_state["charm_source"])).resolve()
    charm_entrypoint = charm_root / "src" / "charm.py"
    if not charm_entrypoint.exists():
        raise CliError(f"charm entrypoint not found: {charm_entrypoint}")
    # Inside the charm runner, charm_root is bind-mounted at /charm.
    charm_entry = "/charm/src/charm.py"

    workload = workload_name or app_state.get("workload")
    if not isinstance(workload, str) or not workload:
        raise CliError(f"application {app_name} has no workload container configured")
    env = _build_charm_env(
        model_name=model_name,
        model_state=model_state,
        app_name=app_name,
        app_state=app_state,
        hook_name=hook_name,
        dispatch_path=dispatch_path,
        workload_name=workload,
        relation=relation,
        secret=secret,
        secret_revision=secret_revision,
        action_name=action_name,
        action_uuid=action_uuid,
    )

    container_name = app_state.get("container_name", "")
    if not container_name:
        raise CliError(f"application {app_name} has no container name in state")
    container = _docker_container_details(container_name)
    if not container.running:
        raise CliError(f"container {container.name} is not running")

    charm_runner_name = app_state.get("charm_runner_name", "")
    if not charm_runner_name:
        raise CliError(f"application {app_name} has no charm runner in state")

    container_python = app_state.get("container_python") or hook_tool_python
    _wait_for_charm_runner_socket(charm_runner_name, container_python)

    proc = _docker_exec(
        charm_runner_name,
        [container_python, charm_entry],
        env=env,
        check=False,
    )

    state = _load_state()
    model_state = state["models"][model_name]
    _append_log(model_state, f"event {hook_name} exit={proc.returncode}")
    if proc.stdout.strip():
        _append_log(model_state, f"event {hook_name} stdout:\n{proc.stdout.strip()}")
    if proc.stderr.strip():
        _append_log(model_state, f"event {hook_name} stderr:\n{proc.stderr.strip()}")

    if proc.returncode != 0:
        # Mirror real Juju: set error status with a generic message. The
        # actual exception is in juju debug-log (ops logs it via juju-log).
        error_status = _status_dict("error", f'hook failed: "{hook_name}"')
        app_state = model_state["apps"][app_name]
        app_state["unit_status"] = error_status
        app_state["app_status"] = error_status
        app_state["updated_at"] = _now_iso()
        _save_state(state)
        raise CliError(
            proc.stderr.strip() or f"hook {hook_name} failed with exit code {proc.returncode}"
        )
    _save_state(state)


def _create_pebble_socket_symlink(
    charm_runner_name: str,
    container_python: str,
    workload_name: str,
) -> None:
    """Create the pebble socket symlink so ops can find it at the expected path.

    ops constructs the socket path from JUJU_CHARM_DIR:
    /charm/containers/<workload>/pebble.socket

    Use Python instead of mkdir/ln because the charm runner image is minimal
    and may not have coreutils in PATH.
    """
    pebble_socket_dir = f"/charm/containers/{workload_name}"
    _docker_exec(
        charm_runner_name,
        [
            container_python,
            "-c",
            (
                f"import os, pathlib; pathlib.Path({pebble_socket_dir!r}).mkdir(parents=True, exist_ok=True); "
                f"src='/jjx/socket'; dst={pebble_socket_dir!r}+'/pebble.socket'; "
                f"os.symlink(src, dst) if not os.path.exists(dst) else None"
            ),
        ],
    )


def _run_config_changed_event(model_name: str, app_name: str) -> None:
    """Fire config-changed synchronously.

    This models real Juju, where config-changed fires before the workload
    container has started, so the charm cannot reach Pebble yet. The charm's
    _replan_workload will hit a ConnectionError and return early, just like
    it does in real Juju.
    """
    _run_charm_event(model_name, app_name, "config-changed", "hooks/config-changed")


def _run_pebble_ready_event(model_name: str, app_name: str, workload_name: str) -> None:
    """Create the pebble socket symlink and dispatch pebble-ready.

    This is called by the background subprocess after the minimum deploy delay.
    """
    state = _load_state()
    app_state = state["models"][model_name]["apps"][app_name]
    charm_runner_name = app_state.get("charm_runner_name", "")
    container_python = app_state.get("container_python", "")
    if charm_runner_name and container_python:
        _create_pebble_socket_symlink(charm_runner_name, container_python, workload_name)

    _run_charm_event(
        model_name,
        app_name,
        f"{workload_name}-pebble-ready",
        f"hooks/{workload_name}-pebble-ready",
        workload_name=workload_name,
    )


def _run_deploy_event_flow(model_name: str, app_name: str, workload_name: str) -> None:
    """Run config-changed then pebble-ready synchronously (for tests)."""
    _run_config_changed_event(model_name, app_name)
    _run_pebble_ready_event(model_name, app_name, workload_name)


def _run_action_event(
    model_name: str,
    app_name: str,
    action_name: str,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run an action hook on the real charm and return the task result dict.

    This mirrors real Juju's action dispatch: the charm's ``actions/<name>``
    hook is executed via ``exec`` into the charm runner, with
    ``JUJU_ACTION_NAME`` and ``JUJU_ACTION_UUID`` set (and ``JUJU_HOOK_NAME``
    empty, per ops). The action hook tools (``action-get``, ``action-set``,
    ``action-fail``, ``action-log``) write to a per-action results file in
    ``.jjx/``; this function reads that file after the hook exits to build
    the result jubilant expects.

    Returns a dict with keys: ``id``, ``status``, ``results``, ``return-code``,
    ``stderr``, ``message``, ``log``.
    """
    action_uuid = uuid.uuid4().hex[:8]
    results_path = _jjx_dir() / f"action-{action_uuid}.json"
    results_path.write_text(
        json.dumps(
            {"params": params or {}, "results": {}, "log": [], "message": "", "failed": False}
        ),
        encoding="utf-8",
    )

    try:
        _run_charm_event(
            model_name,
            app_name,
            hook_name="",
            dispatch_path=f"actions/{action_name}",
            action_name=action_name,
            action_uuid=action_uuid,
        )
        # _run_charm_event raises CliError on non-zero exit, so reaching here
        # means the hook succeeded.
        return_code = 0
        stderr = ""
    except CliError as exc:
        # The hook exited non-zero. Real Juju marks the task as "failed".
        # The error status has already been written to state by
        # _run_charm_event; the exception message goes to the task's stderr.
        return_code = 1
        stderr = exc.message
    finally:
        if results_path.exists():
            data = json.loads(results_path.read_text(encoding="utf-8"))
            results_path.unlink(missing_ok=True)
        else:
            data = {}

    results = data.get("results", {})
    failed = data.get("failed", False)
    message = data.get("message", "")
    log = data.get("log", [])

    status = "completed" if return_code == 0 and not failed else "failed"

    # jubilant's Task._from_dict pops these special keys out of results.
    task_results = dict(results)
    task_results["return-code"] = return_code
    task_results["stdout"] = ""
    task_results["stderr"] = stderr

    return {
        "id": action_uuid,
        "status": status,
        "results": task_results,
        "message": message,
        "log": log,
    }


# Minimum delay (seconds) between deploy() returning and pebble-ready firing.
# Must exceed jubilant's wait() minimum return time (~2.0s with delay=1.0,
# successes=3) so that tests using wait() cannot race ahead of container
# readiness. This is a deliberate stress-test floor, not a model of real Juju
# latency.
PEBBLE_READY_DELAY = 3.0


def _spawn_background_pebble_ready(
    model_name: str,
    app_name: str,
    workload_name: str,
) -> None:
    """Spawn a detached subprocess that dispatches pebble-ready after a delay.

    The subprocess sleeps for PEBBLE_READY_DELAY, then creates the pebble socket
    symlink and dispatches the pebble-ready event. It survives the juju shim
    exiting (start_new_session=True) so deploy() can return before pebble-ready
    fires.
    """
    state_dir = str(_jjx_dir().resolve())
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "jjx._background_pebble_ready",
            state_dir,
            model_name,
            app_name,
            workload_name,
        ],
        start_new_session=True,  # detach from parent's process group
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    # Write a PID marker file so teardown can find and kill this process.
    # Format: <app_name>.<pid>.deploy — the app name lets remove-application
    # kill just this app's process without affecting others.
    marker = _jjx_dir() / f"{app_name}.{proc.pid}.deploy"
    marker.write_text(str(proc.pid), encoding="utf-8")


def _kill_background_processes(app_name: str | None = None) -> None:
    """Find and kill background pebble-ready processes.

    If app_name is given, kills only that app's process. Otherwise kills all.
    Looks for .jjx/<app_name>.<pid>.deploy marker files, reads the PID, and
    kills the process group (background processes are spawned with
    start_new_session=True).
    """
    jjx_dir = _jjx_dir()
    pattern = f"{app_name}.*.deploy" if app_name else "*.deploy"
    for marker in glob.glob(str(jjx_dir / pattern)):
        try:
            pid = int(Path(marker).read_text(encoding="utf-8").strip())
        except (ValueError, OSError):
            try:
                Path(marker).unlink(missing_ok=True)
            except OSError:
                pass
            continue
        try:
            os.killpg(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            Path(marker).unlink(missing_ok=True)
        except OSError:
            pass


def _run_config_event_flow(model_name: str, app_name: str) -> None:
    _run_charm_event(model_name, app_name, "config-changed", "hooks/config-changed")


def _run_secret_changed_event(model_name: str, app_name: str, secret: dict[str, Any]) -> None:
    """Dispatch a secret-changed event on the charm for the given secret.

    This is fired when a secret the charm is observing gets a new revision
    (via ``juju update-secret`` for user secrets, or ``secret-set`` for
    app-owned secrets). The charm reads the new content with
    ``get_content(refresh=True)``.
    """
    _run_charm_event(
        model_name,
        app_name,
        "secret-changed",
        "hooks/secret-changed",
        secret=secret,
    )


def _run_relation_event_flow(
    model_name: str,
    app_name: str,
    relation: dict[str, Any],
    event: str = "changed",
) -> None:
    """Fire relation-created then relation-changed on the charm.

    Args:
        event: "created" or "changed".
    """
    endpoint = relation.get("endpoints", {}).get(app_name, "")
    if not endpoint:
        raise CliError(f"app {app_name} not in relation {relation.get('id')}")
    hook_name = f"{endpoint}-relation-{event}"
    dispatch_path = f"hooks/{endpoint}-relation-{event}"
    _run_charm_event(
        model_name,
        app_name,
        hook_name,
        dispatch_path,
        relation=relation,
    )


def _status_for_app(app_name: str, app_state: dict[str, Any]) -> dict[str, Any]:
    app_stat = app_state.get("app_status") or _status_dict("maintenance", "unknown")
    unit_stat = app_state.get("unit_status") or _status_dict("maintenance", "unknown")
    unit_name = app_state.get("unit", f"{app_name}/0")

    current = app_stat.get("status", "unknown")
    message = app_stat.get("message", "")

    # Resolve the workload's address so callers (and Jubilant's
    # ``UnitStatus.address`` / ``UnitStatus.public_address``) can reach the
    # workload. A dialing test reaches the workload through the allocated
    # host IP, so report it when one exists. Fall back to the container IP
    # when no port publishes (no allocation).
    unit_address = ""
    host_ip = app_state.get("host_ip")
    if isinstance(host_ip, str) and host_ip:
        unit_address = host_ip
    else:
        container_name = app_state.get("container_name", "")
        if isinstance(container_name, str) and container_name:
            try:
                unit_address = _docker_container_ip(container_name)
            except CliError:
                # The container may not be running yet; leave the address empty
                # rather than failing the status call entirely.
                unit_address = ""

    return {
        "charm": app_state.get("charm", "local:jjx"),
        "charm-origin": "local",
        "charm-name": app_name,
        "charm-rev": 0,
        "exposed": False,
        "version": app_state.get("workload_version", ""),
        "application-status": {
            "current": current,
            "message": message,
        },
        "units": {
            unit_name: {
                "workload-status": {
                    "current": unit_stat.get("status", current),
                    "message": unit_stat.get("message", message),
                },
                "juju-status": {
                    "current": "idle",
                    "message": "ready",
                },
                "leader": True,
                "address": unit_address,
                "public-address": unit_address,
            }
        },
    }
