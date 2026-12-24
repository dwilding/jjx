"""Deploy command wrapper.

This module is kept intentionally small so command-specific logic lives in one
place, while external imports of ``jjx._cmd_deploy`` remain stable.
"""

from __future__ import annotations

import os
import subprocess
import uuid
from pathlib import Path
from typing import Any

from . import (
    _engine,
    _virtual_bundle,
    _virtual_registry,
)

# Charm names that jjx handles as "virtual" charms — no real charm code is
# run; instead jjx manages the workload and relation data directly.
_VIRTUAL_CHARMS = {
    "postgresql-k8s": "postgresql",
    "loki-k8s": "loki",
    "prometheus-k8s": "prometheus",
    "grafana-k8s": "grafana",
}


def _stable_port_from_env() -> int | None:
    """Return the port --stable requested, or None.

    The CLI sets ``JJX_STABLE_PORT`` when invoked with --stable. The
    port publishes identity-mapped on the fixed loopback address
    ``127.220.0.1``, so the port the tests dial is exactly the workload's
    port.
    """
    raw = os.environ.get("JJX_STABLE_PORT", "").strip()
    if not raw:
        return None
    try:
        port = int(raw)
    except ValueError:
        raise _engine.CliError(f"JJX_STABLE_PORT is not a port number: {raw!r}") from None
    if not 1 <= port <= 65535:
        raise _engine.CliError(f"JJX_STABLE_PORT port out of range: {port}")
    return port


def _dialed_ports_from_env() -> list[int]:
    """Return the ports the pre-run scan found in the integration tests.

    The CLI sets ``JJX_PUBLISH_PORTS`` to the union of the ports the
    collected test functions dial as literals.
    """
    raw = os.environ.get("JJX_PUBLISH_PORTS", "").strip()
    if not raw:
        return []
    ports: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            port = int(part)
        except ValueError:
            raise _engine.CliError(f"JJX_PUBLISH_PORTS is not a port list: {raw!r}") from None
        ports.add(port)
    return sorted(ports)


def _copy_image_pebble_layers(image: str, dest_layers_dir: Path) -> None:
    """Copy baked-in Pebble layers from an OCI image into the state directory.

    Some OCI images (e.g. rocks built with Rockcraft) ship Pebble layers at
    ``/var/lib/pebble/default/layers/``. These define service defaults like
    ``startup: enabled`` that charm layers using ``override: merge`` inherit.

    Since jjx uses a separate Pebble state path (not the image's
    ``/var/lib/pebble/default``), we copy these layers into our state directory
    so Pebble sees them. If the image has no layers, this is a no-op.
    """
    # Use a throwaway container to extract layers from the image filesystem.
    # We can't use `docker cp` from a running container because the image may
    # not have a shell or any entrypoint that stays alive.
    container_name = f"jjx-layer-copy-{uuid.uuid4().hex[:8]}"
    binary = _engine.container_binary()
    try:
        subprocess.run(
            [binary, "create", "--name", container_name, image, "true"],
            capture_output=True,
            text=True,
            check=False,
        )
        # Copy the layers directory out of the image.
        # Non-zero exit just means the image has no layers directory — that's fine.
        subprocess.run(
            [
                binary,
                "cp",
                f"{container_name}:/var/lib/pebble/default/layers/.",
                str(dest_layers_dir),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        subprocess.run(
            [binary, "rm", "--force", container_name],
            capture_output=True,
            text=True,
            check=False,
        )


def _parse_deploy_args(args: list[str]) -> tuple[str, str, dict[str, str]]:
    if not args:
        raise _engine.CliError("usage: juju deploy <charm> <app> [--resource name=image]")

    charm_path = args[0]
    resources: dict[str, str] = {}
    app_name: str | None = None

    i = 1
    while i < len(args):
        token = args[i]
        if token == "--resource":
            if i + 1 >= len(args):
                raise _engine.CliError("option --resource needs an argument")
            key, value = _engine._split_resource(args[i + 1])
            resources[key] = value
            i += 2
            continue
        if token.startswith("--resource="):
            key, value = _engine._split_resource(token.split("=", 1)[1])
            resources[key] = value
            i += 1
            continue
        if token.startswith("--"):
            if i + 1 < len(args) and not args[i + 1].startswith("--"):
                i += 2
            else:
                i += 1
            continue
        if app_name is None:
            app_name = token
        i += 1

    if app_name is None:
        # Default the app name to the charm name (like Juju does).
        app_name = charm_path
    return charm_path, app_name, resources


def _workload_spec(charm_source: Path) -> tuple[str, str, int | None, int | None]:
    """Return the first container's name, resource, and declared uid/gid.

    The ``uid``/``gid`` values come from the container spec in charmcraft.yaml;
    both are ``None`` when the charm does not declare them.
    """
    data = _engine._read_yaml(charm_source / "charmcraft.yaml")
    containers = data.get("containers", {})
    if isinstance(containers, dict) and containers:
        first_name = next(iter(containers.keys()))
        first_spec = containers[first_name]
        if not isinstance(first_name, str) or not first_name:
            raise _engine.CliError("charm metadata has an invalid container name")
        if not isinstance(first_spec, dict):
            raise _engine.CliError(f"container {first_name} metadata must be a mapping")
        resource_name = first_spec.get("resource")
        if not isinstance(resource_name, str) or not resource_name:
            raise _engine.CliError(f"container {first_name} must define a resource")
        uid, gid = _resolve_workload_uid_gid(first_name, first_spec)
        return first_name, resource_name, uid, gid
    raise _engine.CliError("charm must define at least one workload container")


def _resolve_workload_uid_gid(
    container_name: str, spec: dict[str, Any]
) -> tuple[int | None, int | None]:
    """Return the declared uid/gid for a container, or (None, None).

    Juju reserves uid/gid values in 1000-9999 for its container users and
    rejects charms that declare them; jjx matches that and fails the deploy.
    """
    uid = spec.get("uid")
    gid = spec.get("gid")
    result: list[int | None] = []
    for label, value in (("uid", uid), ("gid", gid)):
        if value is None:
            result.append(None)
            continue
        if not isinstance(value, int) or isinstance(value, bool):
            raise _engine.CliError(f"container {container_name} {label} must be an integer")
        if 1000 <= value <= 9999:
            raise _engine.CliError(
                f"container {container_name} {label} {value} is in Juju's reserved range "
                "(1000-9999); pick a value outside it"
            )
        result.append(value)
    return result[0], result[1]


def _workload_user_arg(uid: int | None, gid: int | None) -> str | None:
    """Return the --user value for the workload container, or None.

    None means "pass no --user" so the image's declared user applies, or root
    (the OCI default) when the image declares none.
    """
    if uid is None and gid is None:
        return None
    if uid is not None and gid is not None:
        return f"{uid}:{gid}"
    if uid is not None:
        # gid undeclared; Juju's shape ties the gid to the uid, so pass 0.
        return f"{uid}:0"
    raise _engine.CliError(
        "workload gid is declared without uid; declare both (Juju requires uid to set gid)"
    )


def read_charm_user(charm_source: Path) -> str | None:
    """Return the charm-user value charmcraft.yaml declares, if any."""
    data = _engine._read_yaml(charm_source / "charmcraft.yaml")
    return data.get("charm-user")


def _check_charm_user(charm_source: Path) -> None:
    """Gate on charm-user from charmcraft.yaml.

    `non-root` and unset both deploy; anything else fails the deploy: jjx has no
    code path that runs charm code as root. Under `jjx` this is a backstop — the
    CLI's preflight rejects `root`/`sudoer` before pytest starts, so the user
    sees one clean error instead of tracebacks from inside the test tree.
    """
    charm_user = read_charm_user(charm_source)
    if charm_user != "non-root" and charm_user is not None:
        raise _engine.CliError(
            f"Error: charm-user {charm_user!r} is not supported. jjx expects rootless "
            "charm code. Set 'charm-user: non-root' in charmcraft.yaml."
        )


def deploy(args: list[str], model: str | None) -> int:
    """Execute the deploy command."""
    if not args:
        raise _engine.CliError("usage: juju deploy <charm> <app> [--resource name=image]")

    state = _engine._load_state()
    # Record the runtime this run uses, so teardown (jjx down, the stale-state
    # preflight) drives the same runtime that created the containers. Hook
    # tools run inside the charm runner, where no runtime binary is on PATH,
    # so the recording happens here at run start, not in _save_state.
    state["runtime"] = _engine.container_binary()
    _engine._save_state(state)
    if model is None and not state.get("models"):
        model = "jjx-default"
        state.setdefault("models", {})[model] = {
            "created_at": _engine._now_iso(),
            "uuid": str(uuid.uuid4()),
            "apps": {},
            "logs": [],
        }
        _engine._save_state(state)

    model_name = _engine._require_model_name(state, model)
    model_state = state["models"][model_name]

    charm_path, app_name, resources = _parse_deploy_args(args)
    existing = model_state["apps"].get(app_name)
    if existing:
        # Remove the charm runner before the workload: the runner joins the
        # workload's network, and Podman refuses to remove a container that
        # has dependents.
        if existing.get("charm_runner_name"):
            _engine._docker_rm(existing["charm_runner_name"])
        if existing.get("container_name"):
            _engine._docker_rm(existing["container_name"])

    # Handle virtual bundles (e.g. cos-lite) — deploy multiple virtual charms.
    if _virtual_bundle.is_virtual_bundle(charm_path):
        return _virtual_bundle.deploy_bundle(state, model_name, charm_path)

    # Handle virtual charms (e.g. postgresql-k8s) — no charm code, no Pebble.
    virtual_kind = _VIRTUAL_CHARMS.get(charm_path)
    if virtual_kind is None and app_name:
        virtual_kind = _VIRTUAL_CHARMS.get(app_name)
    if virtual_kind is not None:
        return _deploy_virtual(state, model_name, app_name, virtual_kind)

    charm_source = _engine._discover_charm_source(charm_path, app_name)
    _check_charm_user(charm_source)
    workload, resource_name, workload_uid, workload_gid = _workload_spec(charm_source)
    image = resources.get(resource_name)
    if not image:
        raise _engine.CliError(f"missing required --resource {resource_name}=<image>")

    # Name the workload container after the container name (from charmcraft.yaml),
    # not the app name — matching real Juju, where the pod/container is named
    # after the workload container, not the application.
    container_name = _engine._sanitize_container_name(f"{model_name}-{workload}")
    defaults = _engine._default_config(charm_source)

    model_state["apps"][app_name] = {
        "charm": charm_path,
        "charm_source": str(charm_source),
        "resources": resources,
        "config": defaults,
        "container_name": container_name,
        "container_id": "",
        "unit": f"{app_name}/0",
        "workload": workload,
        "unit_status": _engine._status_dict("maintenance", "deploying"),
        "app_status": _engine._status_dict("maintenance", "deploying"),
        "updated_at": _engine._now_iso(),
    }
    _engine._ensure_runtime_layout(model_state["apps"][app_name])

    jjx_dir = _engine._jjx_dir()
    jjx_dir.mkdir(parents=True, exist_ok=True)

    python_exe = _engine._python_executable()
    _engine._ensure_hook_tools(python_exe)

    socket_path = jjx_dir / "socket"
    if socket_path.exists() or socket_path.is_symlink():
        socket_path.unlink()

    pebble_binary = _engine._resolve_pebble_binary()
    if not pebble_binary.is_file():
        raise _engine.CliError(f"pebble cache path is not a file: {pebble_binary}")

    # Prepare Pebble state directory on the host (bind-mounted at /jjx).
    # We use /jjx/pebble as the Pebble state path (PEBBLE env) instead of
    # the image's /var/lib/pebble/default. This avoids shadowing the image's
    # baked-in Pebble layers with a tmpfs mount. Instead, we copy any layers
    # from the image into our state directory so they are visible to Pebble.
    pebble_state_dir = jjx_dir / "pebble"
    pebble_layers_dir = pebble_state_dir / "layers"
    pebble_layers_dir.mkdir(parents=True, exist_ok=True)

    # Copy baked-in Pebble layers from the OCI image (if any) into our state
    # directory. This preserves the image's service definitions (e.g. startup:
    # enabled) so that charm layers using override: merge inherit them correctly.
    _copy_image_pebble_layers(image, pebble_layers_dir)

    # Write the identity granting user 170 (the charm runner) admin access.
    # `pebble run --identities` seeds it into the daemon at startup, below.
    _engine._write_pebble_identity(jjx_dir)

    # Make the shared state directories group-writable before either container
    # starts. The workload's Pebble daemon writes its socket and state file into
    # .jjx; the charm runner (170) writes hook state. Neither UID owns the
    # directories, so both need the group grant. Pre-creating the socket
    # directory keeps the pebble-ready subprocess from leaving UID-170-owned
    # directories the host cannot remove at teardown.
    _engine._prepare_shared_dirs(workload)

    _engine._docker_pull_with_retry(image)

    mounts = [
        (str(pebble_binary), "/charm/bin/pebble", True),
        (str(jjx_dir), "/jjx", False),
    ]
    publish_ports = _dialed_ports_from_env()
    stable_port = _stable_port_from_env()
    if stable_port:
        publish_ports = sorted(set(publish_ports) | {stable_port})

    # Every dialed port publishes on the app's own loopback IP, identity-
    # mapped. On a runtime refusal, retry once from the next IP.
    def _run_workload(ip: str | None) -> str:
        return _engine._docker_run(
            image,
            container_name,
            mounts=mounts,
            tmpfs_mounts=["/plan:mode=1777"],
            host_ip=ip,
            publish_ports=publish_ports,
            env={
                "PEBBLE": "/jjx/pebble",
                "PEBBLE_SOCKET": "/jjx/socket",
                "PYTHONPATH": "/",
            },
            user=_workload_user_arg(workload_uid, workload_gid),
            # The Pebble daemon writes into the shared state directories as the
            # workload user, so it needs the same group grant as the charm runner.
            # A root workload is unaffected; root needs no supplemental group.
            group_add=_engine._shared_dir_group(),
            network="bridge",
            workdir="/plan",
            entrypoint="/charm/bin/pebble",
            command=[
                "run",
                "--hold",
                "--create-dirs",
                "--identities",
                "/jjx/pebble/identities.yaml",
            ],
        )

    if not publish_ports:
        host_ip = None
        container_id = _run_workload(None)
    elif stable_port:
        host_ip = _engine._stable_host_ip(state, publish_ports)
        container_id = _run_workload(host_ip)
    else:
        host_ip = _engine._allocate_host_ip(state, publish_ports)
        try:
            container_id = _run_workload(host_ip)
        except _engine.CliError as exc:
            if not _engine._publish_refused(exc):
                raise
            # The runtime refused the IP after the probe passed: resume the
            # scan from the next IP and retry once. The refused run leaves a
            # created container behind, so remove it before the retry. A
            # second refusal raises, reporting the runtime's message.
            _engine._docker_rm(container_name)
            host_ip = _engine._allocate_host_ip(
                state, publish_ports, start=_engine._ip_after(host_ip)
            )
            container_id = _run_workload(host_ip)

    model_state["apps"][app_name]["container_id"] = container_id
    model_state["apps"][app_name]["host_ip"] = host_ip
    # Store the workload container's IP address in state so hook tools
    # (e.g. network-get) can access it without calling docker directly,
    # which isn't available inside the charm runner container.
    try:
        container_ip = _engine._docker_container_ip(container_name)
    except _engine.CliError:
        container_ip = ""
    model_state["apps"][app_name]["container_ip"] = container_ip

    # Start the charm runner container — a persistent container that shares
    # the workload's network namespace and runs charm hooks via docker exec.
    _engine._ensure_charm_runner_image()
    _engine._start_charm_runner(model_name, container_name, model_state["apps"][app_name])
    _engine._save_state(state)

    charm_runner_name = model_state["apps"][app_name].get("charm_runner_name", "")
    container_python = model_state["apps"][app_name].get("container_python", "")
    if charm_runner_name and container_python:
        _engine._wait_for_charm_runner_socket(charm_runner_name, container_python)

    _engine._append_log(model_state, f"application {app_name} deployed with image {image}")
    _engine._save_state(state)

    try:
        # Run config-changed synchronously so the charm can set status before
        # the test's wait() starts polling. Pebble-ready is dispatched
        # asynchronously after a minimum delay (see _spawn_background_pebble_ready).
        _engine._run_config_changed_event(model_name, app_name)
        _engine._spawn_background_pebble_ready(model_name, app_name, workload)
    except Exception:
        state = _engine._load_state()
        app_state = state.get("models", {}).get(model_name, {}).get("apps", {}).get(app_name)
        if app_state:
            # Teardown order: charm runner → workload. The runner joins the
            # workload's network, and Podman refuses to remove a container
            # that has dependents.
            if app_state.get("charm_runner_name"):
                _engine._docker_rm(app_state["charm_runner_name"])
            if app_state.get("container_name"):
                _engine._docker_rm(app_state["container_name"])
        raise

    state = _engine._load_state()
    state["models"][model_name]["apps"][app_name]["updated_at"] = _engine._now_iso()
    _engine._save_state(state)
    return 0


def _deploy_virtual(
    state: dict[str, Any],
    model_name: str,
    app_name: str,
    virtual_kind: str,
) -> int:
    """Deploy a virtual charm (no charm code, no Pebble).

    Uses the virtual charm registry to start the workload and create the
    app state. The relation data is populated later when ``juju integrate``
    is called.
    """
    spec = _virtual_registry.get_spec(virtual_kind)
    if spec is None:
        raise _engine.CliError(f"unknown virtual charm kind: {virtual_kind}")

    model_state = state["models"][model_name]
    # Allocate a host IP before starting: the app's port publishes on it.
    ports = [spec.default_port] if spec.default_port else []
    host_ip = None
    if ports:
        host_ip = _engine._allocate_host_ip(state, ports)
    info = spec.start(model_name, app_name, host_ip)
    model_state["apps"][app_name] = _virtual_registry.make_app_state(virtual_kind, app_name, info)
    _engine._append_log(
        model_state,
        f"virtual {app_name} deployed ({virtual_kind} at {info.get('ip_address', 'no IP')})",
    )
    _engine._save_state(state)
    return 0
