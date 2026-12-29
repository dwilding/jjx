"""Entrypoints for the `jjx` CLI and the `juju` compatibility CLI."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import FrameType

from . import (
    _cmd_add_model,
    _cmd_config,
    _cmd_debug_log,
    _cmd_deploy,
    _cmd_destroy_model,
    _cmd_hook_tool,
    _cmd_integrate,
    _cmd_misc,
    _cmd_offer,
    _cmd_remove_application,
    _cmd_run,
    _cmd_secret,
    _cmd_status,
    _cmd_wait_for,
    _engine,
    _port_scan,
    _test_select,
    _version,
)


def extract_model(args: list[str]) -> tuple[str | None, list[str]]:
    if "--model" not in args:
        return None, args

    idx = args.index("--model")
    if idx + 1 >= len(args):
        raise _engine.CliError("ERROR option --model needs an argument")
    model = args[idx + 1]
    stripped = args[:idx] + args[idx + 2 :]
    return model, stripped


def run_juju_command(argv: list[str]) -> int:
    if not argv:
        raise _engine.CliError("usage: juju <command> [options]")

    command = argv[0]
    if command == "_hook-tool":
        return _cmd_hook_tool.hook_tool(argv[1:])

    model, rest = extract_model(argv[1:])

    if command == "add-model":
        return _cmd_add_model.add_model(rest)
    if command == "deploy":
        return _cmd_deploy.deploy(rest, model)
    if command == "integrate":
        return _cmd_integrate.integrate(rest, model)
    if command == "remove-application":
        return _cmd_remove_application.remove_application(rest, model)
    if command == "config":
        return _cmd_config.config(rest, model)
    if command == "status":
        return _cmd_status.status(rest, model)
    if command == "wait-for":
        return _cmd_wait_for.wait_for(rest, model)
    if command == "debug-log":
        return _cmd_debug_log.debug_log(rest, model)
    if command == "destroy-model":
        return _cmd_destroy_model.destroy_model(rest)
    if command == "offer":
        return _cmd_offer.offer(rest, model)
    if command == "run":
        return _cmd_run.run(rest, model)
    if command == "switch":
        return _cmd_misc.switch(rest)
    if command == "set-model-constraints":
        return _cmd_misc.set_model_constraints(rest)
    if command == "version":
        return _cmd_misc.version(rest)
    if command == "show-model":
        return _cmd_misc.show_model(rest, model)
    if command == "models":
        return _cmd_misc.models(rest)
    if command == "add-secret":
        return _cmd_secret.add_secret(rest, model)
    if command == "grant-secret":
        return _cmd_secret.grant_secret(rest, model)
    if command == "update-secret":
        return _cmd_secret.update_secret(rest, model)
    if command == "secrets":
        return _cmd_secret.secrets(rest, model)
    if command == "show-secret":
        return _cmd_secret.show_secret(rest, model)
    if command == "remove-secret":
        return _cmd_secret.remove_secret(rest, model)

    raise _engine.CliError(f"unknown command: {command}")


def juju_dispatch(argv: list[str]) -> int:
    """Run a Juju-compatible argv vector and return an exit code."""
    try:
        return run_juju_command(argv)
    except _engine.CliError as exc:
        if exc.message:
            sys.stderr.write(exc.message + "\n")
        return exc.exit_code
    except KeyboardInterrupt:
        # Ctrl-C tears the jjx session down, and the relayed SIGINT reaches any
        # in-flight `juju` shim call. Exit quietly with the standard code.
        return 130  # Standard exit code for SIGINT


def run_hook_tool(tool: str, args: list[str]) -> int:
    """Run one internal hook tool with the given arguments."""
    return juju_dispatch(["_hook-tool", tool, *args])


def juju_cli() -> int:
    """Run the `juju` compatibility CLI and return an exit code.

    The `juju` CLI is intended to be run when the `jjx` package is installed in the charm's venv.
    """
    return juju_dispatch(sys.argv[1:])


def teardown_all_models() -> None:
    """Destroy all models currently in state."""
    state = _engine._load_state()
    # Teardown drives the runtime the state recorded, so it finds the
    # containers that runtime created (a Docker run's containers are
    # invisible to Podman and vice versa).
    with _engine._teardown_runtime_active(state):
        # Destroy models in reverse creation order so that COS models (created
        # later by JujuFactory) are torn down before the charm's model. This
        # produces a more natural teardown order: COS containers first.
        for model_name in reversed(list(state.get("models", {}))):
            _cmd_destroy_model.destroy_model([model_name])
        # Sweep for orphaned jjx-layer-copy-* helper containers. These are created
        # by deploy to extract Pebble layers and removed in a finally block, but a
        # Ctrl-C mid-deploy can leave them behind. They aren't tracked in state.
        _engine._remove_layer_copy_containers()


def _cos_endpoint_lines() -> list[str]:
    """Return human-readable endpoint lines for virtual COS charms across all models.

    Uses the virtual charm registry to find charms with display names.
    The URLs are host-facing, built from each charm's allocated host IP.
    Returns lines like ``Loki API     http://127.220.1.2:3100`` so the user
    can interact with them directly in a browser or with curl.
    """
    from . import _virtual_registry

    state = _engine._load_state()
    endpoints: dict[str, str] = {}
    for model_state in state.get("models", {}).values():
        for app_state in model_state.get("apps", {}).values():
            if not app_state.get("virtual"):
                continue
            virtual_kind = app_state.get("virtual_kind")
            spec = _virtual_registry.get_spec(virtual_kind or "")
            if spec is None or spec.display_name is None:
                continue
            info = app_state.get(spec.info_key, {})
            url = _virtual_registry.resolve_endpoint_url(info, spec.default_port, host_view=True)
            if url:
                endpoints[spec.display_name] = url

    # Return sorted by teardown_priority (grafana first, then prometheus, loki)
    specs_with_endpoints = [
        (s, endpoints[s.display_name])
        for s in _virtual_registry._REGISTRY.values()
        if s.display_name and s.display_name in endpoints
    ]
    specs_with_endpoints.sort(key=lambda x: x[0].teardown_priority)
    return [f"{spec.display_name:<12} {url}" for spec, url in specs_with_endpoints]


def jjx_pytest_env_args(charm_root: Path) -> list[str]:
    """Return uv-run args that keep jjx resolution consistent with launch mode.

    Three launch modes are supported:

    1. **Charm venv** — the user added ``jjx`` to their charm's dependencies and
       runs ``uv run jjx``.  The ``juju`` shim lives in the charm's ``.venv/bin``
       with a shebang pointing at the charm venv Python.  Pin uv to that
       interpreter so the inner ``uv run`` reuses the same venv.

    2. **Local checkout** — the developer runs ``uvx --with-editable <repo> jjx``
       (or ``uv tool install <repo>`` from a local path).  The ``jjx`` package
       is importable from a directory whose parent contains ``pyproject.toml``.
       Use ``--with-editable`` so the inner ``uv run`` installs the same source.

    3. **Tool install** — the user ran ``uv tool install jjx`` from PyPI (or
       ``git+<url>``).  The ``juju`` shim is on ``PATH`` with a hardcoded shebang
       pointing at the tool's own Python, which already has the correct ``jjx``.
       No injection is needed — the inner ``uv run`` only needs the charm's
       integration dependencies.
    """
    charm_venv_dir = (charm_root / ".venv").absolute()
    current_python = Path(sys.executable).absolute()

    # Case 1: running from the charm venv; pin uv to the current interpreter.
    if charm_venv_dir in current_python.parents:
        return ["--python", sys.executable]

    package_root = Path(__file__).resolve().parents[2]

    # Case 2: running from a local checkout; use editable source.
    if (package_root / "pyproject.toml").exists():
        return ["--with-editable", str(package_root)]

    # Case 3: installed as a tool (PyPI or git).  The `juju` shim is already on
    # PATH with a shebang pointing at a Python that has jjx — no injection needed.
    return []


def _parse_jjx_flags(argv: list[str]) -> tuple[bool, bool, int | None, str | None, bool]:
    """Parse jjx's own flags: detach, run-everything, stable port, cut, docker.

    Returns ``(detach, run_everything, stable_port, until_value, force_docker)``.
    The ``--stable`` and ``--until`` flags each imply ``-e``: a pinned address
    makes a dialer's verdict carry no information, and a cut is the
    explicit end of the run. Any argument outside the known flags is an
    error; jjx passes no options through to pytest.
    """
    detach = run_everything = force_docker = False
    stable_port: int | None = None
    until_value: str | None = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "-d":
            detach = True
        elif arg == "-e":
            run_everything = True
        elif arg == "--docker":
            force_docker = True
        elif arg == "--stable":
            if i + 1 >= len(argv) or not (argv[i + 1].isascii() and argv[i + 1].isdigit()):
                raise _engine.CliError("Error: No port specified.", exit_code=2)
            stable_port = int(argv[i + 1])
            if not 1 <= stable_port <= 65535:
                raise _engine.CliError("Error: Port must be in the range 1-65535.", exit_code=2)
            run_everything = True
            i += 1
        elif arg == "--until":
            if i + 1 >= len(argv):
                raise _engine.CliError("Error: No test specified.", exit_code=2)
            until_value = argv[i + 1]
            run_everything = True
            i += 1
        else:
            if arg == "--version":
                # A nod to GNU convention.
                raise _engine.CliError(
                    "Error: Unknown option or command: --version. Use 'jjx version' instead.",
                    exit_code=2,
                )
            raise _engine.CliError(
                f"Error: Unknown option or command: {arg}. Check 'jjx help'.",
                exit_code=2,
            )
        i += 1
    return detach, run_everything, stable_port, until_value, force_docker


_PYTEST_ARGS = ["tests/integration", "--no-juju-teardown", "-v"]

# The error a command with no options prints when given one.
_NO_OPTIONS_ERROR = "Error: This command has no options.\n"

# The text `jjx help` prints. One way to do anything: no --help, no -h.
_HELP = """Run a charm's workload, using the charm's integration tests:
  jjx [options]

Options:
  -d                Run the workload in the background
  -e                Request all tests; don't stop if a test connects to the workload and passes
  --until <test>    Request all tests up to and including <test>
  --stable <port>   Request all tests and publish workload port <port> at 127.220.0.1:<port>
  --docker          Use Docker even when Podman is installed

Stop a workload that is running in the background:
  jjx down

Check which container runtimes are ready to use with jjx:
  jjx system

Other commands:
  jjx help
  jjx version
"""


def _check_lockfile(charm_root: Path) -> None:
    """Fail fast unless the charm's uv.lock exists and is up to date.

    jjx is strict about lockfiles: it never creates or rewrites one, so a
    missing or stale lockfile is the user's to fix with ``uv lock``. uv
    itself locates the lockfile — at the workspace root when the charm is a
    workspace member — so the check delegates to ``uv lock --check`` rather
    than probing for a file, and tells missing from stale by uv's error.
    Any other uv failure is uv's to report; it is surfaced verbatim rather
    than blamed on the lockfile.
    """
    env = os.environ.copy()
    env.pop("VIRTUAL_ENV", None)
    result = subprocess.run(
        ["uv", "lock", "--check"],
        cwd=charm_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0:
        return
    if "Unable to find lockfile" in result.stderr:
        raise _engine.CliError("Error: No lockfile. Run 'uv lock'.")
    if "needs to be updated" in result.stderr:
        raise _engine.CliError("Error: Stale lockfile. Run 'uv lock'.")
    # Any other uv failure is uv's to report; surface it verbatim rather
    # than blame the lockfile.
    sys.stderr.write(result.stderr)
    raise _engine.CliError("", exit_code=result.returncode)


def _has_pytest_jubilant(charm_root: Path) -> bool:
    """Check whether pytest-jubilant is available in the charm's integration group."""
    env = os.environ.copy()
    env.pop("VIRTUAL_ENV", None)
    result = subprocess.run(
        [
            "uv",
            "run",
            "--locked",
            "--group",
            "integration",
            "--quiet",
            "python",
            "-c",
            "import importlib.util; raise SystemExit(0 if importlib.util.find_spec('pytest_jubilant') else 1)",
        ],
        cwd=charm_root,
        env=env,
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


_INTERRUPT_GRACE_SECONDS = 60.0


def _group_alive(pgid: int) -> bool:
    """Return whether any process still exists in the given process group."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    return True


def _killpg_safe(pgid: int, sig: int) -> None:
    """Send a signal to a process group, tolerating its death between calls."""
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass


def _wait_group_gone(pgid: int, received: list[tuple[int, float]], grace: float) -> None:
    """Block until no processes remain in the group, SIGKILLing after the grace period.

    A further Ctrl-C arriving more than a quarter-second after the first also
    escalates to SIGKILL. Launchers such as uvx relay their own duplicate copy
    of each SIGINT jjx receives; those land within milliseconds and must not
    count as a second press. Once SIGKILLed, a few more seconds are allowed
    for stragglers stuck in uninterruptible sleep, then the wait is abandoned
    so teardown can still proceed.
    """
    first_time = received[0][1]
    deadline = first_time + grace
    while _group_alive(pgid):
        last_time = received[-1][1]
        if last_time - first_time > 0.25 or time.monotonic() >= deadline:
            _killpg_safe(pgid, signal.SIGKILL)
        if time.monotonic() >= deadline + 5:
            break
        time.sleep(0.2)


def _pause_until_signalled() -> None:
    """Sit at the 'Press Ctrl-C' prompt until SIGINT or SIGHUP arrives.

    Never raises: just like in the test phase, launchers such as uvx relay a
    duplicate of the interrupt back to jjx within milliseconds, and that
    must not tear the teardown logic of the caller apart with an unexpected
    KeyboardInterrupt. If teardown is interrupted deliberately with a second
    press a quarter-second or more later, SIGINT propagates normally again
    once the caller's exception handlers are gone; the standard handler is
    restored before returning.
    """
    received: list[tuple[int, float]] = []

    def count(signum: int, frame: FrameType | None) -> None:
        received.append((signum, time.monotonic()))

    priors = [(sig, signal.signal(sig, count)) for sig in (signal.SIGINT, signal.SIGHUP)]
    try:
        while not received:
            signal.pause()
    finally:
        for sig, prior in priors:
            signal.signal(sig, prior)


def _run_pytest_session(cmd: list[str], env: dict[str, str]) -> tuple[int, bool]:
    """Run pytest in its own session and relay interrupts, waiting for exit.

    Returns ``(returncode, interrupted)``. The test tree runs in its own
    session so a terminal Ctrl-C reaches jjx only; jjx decides what reaches
    pytest. On SIGINT it kills `uv` (which would relay a second SIGINT and
    abort pytest's graceful shutdown) and forwards one SIGINT to the tree,
    then waits for the tree to finish before returning, so model teardown
    cannot race the debug-log dump pytest-jubilant does at the end of a
    failing session. SIGHUP instead SIGKILLs the tree: with the terminal
    gone there is no output left to preserve.
    """
    received: list[tuple[int, float]] = []

    def count(signum: int, frame: FrameType | None) -> None:
        received.append((signum, time.monotonic()))

    # Never raises: uvx relays a duplicate of jjx's SIGINT back to it. Installed
    # before Popen so there is no window where an interrupt escapes handling.
    priors = [(sig, signal.signal(sig, count)) for sig in (signal.SIGINT, signal.SIGHUP)]

    try:
        proc = subprocess.Popen(cmd, env=env, start_new_session=True)
        # start_new_session: the child leads its own session and group, so its
        # pgid is its pid and terminal Ctrl-C never reaches the test tree.
        pgid = proc.pid
    except BaseException:
        for sig, prior in priors:
            signal.signal(sig, prior)
        raise

    try:
        while True:
            try:
                returncode = proc.wait(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                if not received:
                    continue
                if received[0][0] != signal.SIGHUP:
                    print(flush=True)  # move off the terminal's "^C" line
                proc.kill()  # then reap: a zombie uv keeps the group alive
                proc.wait()
                if received[0][0] == signal.SIGHUP:
                    _killpg_safe(pgid, signal.SIGKILL)
                    _wait_group_gone(pgid, received, grace=1.0)
                else:
                    _killpg_safe(pgid, signal.SIGINT)
                    _wait_group_gone(pgid, received, _INTERRUPT_GRACE_SECONDS)
                returncode = proc.returncode
                break
        if received:
            returncode = 130
        return returncode, bool(received)
    finally:
        for sig, prior in priors:
            signal.signal(sig, prior)


def jjx_cli() -> int:
    """Run the `jjx` CLI and return an exit code.

    The `jjx` CLI can be run when the `jjx` package is installed in the charm's venv,
    or as a tool outside the charm's venv.
    """
    argv = sys.argv[1:]

    try:
        return _jjx_cli_dispatch(argv)
    except _engine.CliError as exc:
        # Teardown failures (a container that will not remove, a recorded
        # runtime that is no longer installed) must surface as the design's
        # `Error: ...` message, not a traceback from the console entry
        # point. Every other CliError site already prints and returns; the
        # teardown paths raise through this handler.
        if exc.message:
            sys.stderr.write(exc.message + "\n")
        return exc.exit_code


def _jjx_cli_dispatch(argv: list[str]) -> int:
    # Handle explicit down command.
    if argv and argv[0] == "down":
        if len(argv) > 1:
            sys.stderr.write(_NO_OPTIONS_ERROR)
            return 2
        teardown_all_models()
        return 0

    # Handle explicit system command. Dispatched before any preflight, so
    # it works from any directory: it reports on the machine, not a charm.
    # It is the one place jjx names the runtimes — a run's own output
    # stays silent about them. Like the other non-run commands, it takes
    # no options.
    if argv and argv[0] == "system":
        if len(argv) > 1:
            sys.stderr.write(_NO_OPTIONS_ERROR)
            return 2
        lines, usable = _engine.system_report()
        for line in lines:
            print(line)
        return 0 if usable else 1

    # Handle explicit version command. Dispatched before any preflight, so
    # it works from any directory.
    if argv and argv[0] == "version":
        if len(argv) > 1:
            sys.stderr.write(_NO_OPTIONS_ERROR)
            return 2
        print(f"jjx {_version.__version__}")
        return 0

    # Handle explicit help command. Dispatched before any preflight, so it
    # works from any directory.
    if argv and argv[0] == "help":
        if len(argv) > 1:
            sys.stderr.write(_NO_OPTIONS_ERROR)
            return 2
        sys.stdout.write(_HELP)
        return 0

    # Parse jjx's own flags before any preflight touches state, so a bad
    # flag fails fast with no side effects.
    try:
        detach, run_everything, stable_port, until_value, force_docker = _parse_jjx_flags(argv)
    except _engine.CliError as exc:
        if exc.message:
            sys.stderr.write(exc.message + "\n")
        return exc.exit_code

    # --docker forces the Docker pick. The juju shim runs as a separate
    # process inside the pytest tree and re-picks the runtime at its own
    # import, so the force must cross the process boundary: set the
    # internal environment variable before anything resolves the runtime,
    # and the shim (and every jjx subprocess) honors it. On a Docker-only
    # machine the flag changes nothing.
    if force_docker:
        os.environ[_engine.RUNTIME_FORCED_ENV] = "docker"

    # Preflight: fail fast when the working directory is not a charm root,
    # rather than letting the pytest-jubilant check report a missing
    # dependency group that never existed. First of the preflights, so a
    # non-charm directory fails before jjx touches state or the runtime.
    # pytest runs in jjx's working directory, so that is the directory
    # the checks read.
    cwd = Path.cwd()
    if not (cwd / "pyproject.toml").exists():
        sys.stderr.write("Error: No charm in this directory.\n")
        return 1
    if not (cwd / "tests" / "integration").is_dir():
        sys.stderr.write("Error: No tests directory: tests/integration\n")
        return 1

    # Preflight: jjx is strict about lockfiles — it never creates or
    # rewrites one, so a missing or stale uv.lock fails here, before any
    # inner uv run could silently re-lock. Runs before the state cleanup so
    # a bad lockfile fails with no side effects at all.
    try:
        _check_lockfile(cwd)
    except _engine.CliError as exc:
        if exc.message:
            sys.stderr.write(exc.message + "\n")
        return exc.exit_code

    # Preflight: clean up any stale state from a previous run. The is-up
    # check and the teardown both run inside the recorded-runtime context,
    # so a stale run's live workload is found and destroyed by the runtime
    # that created it — a Docker-created workload is invisible to Podman
    # and vice versa.
    if (_engine._project_root() / _engine.STATE_DIR_NAME).exists():
        stale_state = _engine._load_state()
        with _engine._teardown_runtime_active(stale_state):
            running = _engine._running_workload_container()
            if running is not None:
                sys.stderr.write(f"Container {running.name} is up\nRun 'jjx down' to tear down\n")
                return 1
            teardown_all_models()

    # Preflight: fail fast if the container runtime is not available, rather
    # than letting pytest surface a confusing 'failed to connect to the
    # docker API' error later. The pick itself stays silent: `jjx system`
    # is where a user checks which runtime a run will use.
    try:
        _engine._check_docker_available()
    except _engine.CliError as exc:
        if exc.message:
            sys.stderr.write(exc.message + "\n")
        return exc.exit_code

    charm_root = _engine._project_root()
    # Preflight: gate on charm-user here, where the user sees it. Deploy
    # re-checks when the test harness invokes the juju shim, but its stderr
    # is captured by pytest, so only this preflight's message reaches the
    # terminal. Rejecting root/sudoer here also means pytest never starts.
    if (charm_root / "charmcraft.yaml").exists():
        charm_user = _cmd_deploy.read_charm_user(charm_root)
        if charm_user is not None and charm_user != "non-root":
            sys.stderr.write(
                f"Error: charm-user {charm_user!r} is not supported. jjx expects rootless "
                "charm code. Set 'charm-user: non-root' in charmcraft.yaml.\n"
            )
            return 1
        if charm_user is None:
            # The blank line separates the warning from the pytest banner.
            sys.stderr.write(
                "Warning: charm-user is not set. jjx expects rootless charm code, whereas "
                "Juju grants root, so this charm might misbehave. Set 'charm-user: non-root' "
                "in charmcraft.yaml.\n\n"
            )
            sys.stderr.flush()

    # The built-in pytest args: the integration directory, no model teardown
    # (jjx owns teardown), and verbose output. jjx passes no other options
    # through to pytest.
    pytest_args = list(_PYTEST_ARGS)
    try:
        if not _has_pytest_jubilant(charm_root):
            raise _engine.CliError(
                "Error: pytest-jubilant is not in the 'integration' dependency group."
            )
    except _engine.CliError as exc:
        if exc.message:
            sys.stderr.write(exc.message + "\n")
        return exc.exit_code
    except KeyboardInterrupt:
        # Ctrl-C during preflight: nothing has been created yet.
        return 130  # Standard exit code for SIGINT

    # The test directory, fixed by jjx's built-in args: detection scans it
    # after the run whatever the cut, because the JUnit cross-reference
    # already confines the winner to tests that ran.
    tests_dir = charm_root / "tests" / "integration"

    # Every run collects first: the listing is what tells jjx which tests
    # will run, so the port scan reads only those. --until additionally
    # slices the listing at the named test, and the slice is what will
    # run. The pass runs before the placeholder charm exists, so a bad
    # --until value never starts a container.
    run_ids: list[str] = []
    try:
        node_ids = _test_select.collect_tests(
            charm_root, pytest_args, jjx_pytest_env_args(charm_root)
        )
        run_ids = node_ids
        if until_value is not None:
            prefix = _test_select.prefix_ids(until_value, node_ids)
            pytest_args = _test_select.rewrite_args(pytest_args, prefix)
            run_ids = prefix
    except _engine.CliError as exc:
        if exc.message:
            sys.stderr.write(exc.message + "\n")
        return exc.exit_code
    except KeyboardInterrupt:
        # Ctrl-C during the collect pass: no container has started yet.
        return 130  # Standard exit code for SIGINT

    # Port detection reads the integration tests for dialed port literals and
    # cross-references them against the JUnit report pytest writes during the
    # run. --stable bypasses detection. Otherwise jjx appends its own report
    # path under .jjx/ and removes it in the finally below. The rootdir pin
    # keeps the report's classnames relative to the charm root, matching the
    # scanner's keys.
    junit_path: Path | None = None
    if not stable_port:
        junit_path = charm_root / _engine.STATE_DIR_NAME / "junit.xml"
        junit_path.parent.mkdir(parents=True, exist_ok=True)
        pytest_args.append(f"--junit-xml={junit_path}")
        pytest_args.append(f"--rootdir={charm_root}")

    placeholder_charm = charm_root / "placeholder.charm"
    placeholder_charm.touch()

    env = os.environ.copy()
    env["CHARM_PATH"] = str(placeholder_charm)
    # The inner `uv run` must resolve the charm's project, not whatever venv
    # launched us. When jjx is run via uvx (or `uv run`), VIRTUAL_ENV points
    # at the launcher's venv; if inherited, uv may reuse it instead of creating
    # one in the charm dir, causing pytest to run from the wrong project root.
    env.pop("VIRTUAL_ENV", None)
    # One scan feeds both the publish set and the autostop stop set: the
    # scan's keys are exactly the tests that dial a literal, so they are
    # exactly the tests whose passing verdict can stop the run. The collect
    # pass gates the scan: a test pytest will not run publishes nothing.
    scanned = _port_scan.scan_test_ports(charm_root, tests_dir)
    collected = _test_select.collected_names(run_ids)
    scanned = {key: scanned[key] for key in collected if key in scanned}
    union = set().union(*scanned.values()) if scanned else set()
    # The privileged-port reject runs here — after the scan, before the
    # pytest tree starts — because the dialed-literal publish set only
    # exists once the scan has run. The reject's publish set is the dialed
    # union plus the stable port (both publish identity-mapped); the env
    # var stays the dialed union, because the stable port publishes via
    # JJX_STABLE_PORT. The reject is keyed on capability, not on
    # rootless-ness alone: it fires only when the runtime cannot bind
    # the port. A rejected run removes the placeholder charm it created,
    # so no artifact is left behind.
    try:
        _engine._reject_privileged_ports(sorted(union | ({stable_port} if stable_port else set())))
    except _engine.CliError as exc:
        placeholder_charm.unlink(missing_ok=True)
        # A rejected run created no state, so remove the .jjx/ directory
        # it may have made for the JUnit report: the failure must leave
        # no artifact behind.
        if junit_path is not None:
            state_dir = charm_root / _engine.STATE_DIR_NAME
            if not (state_dir / _engine.STATE_FILE_NAME).exists():
                shutil.rmtree(state_dir, ignore_errors=True)
        if exc.message:
            sys.stderr.write(exc.message + "\n")
        return exc.exit_code
    env["JJX_PUBLISH_PORTS"] = ",".join(str(port) for port in sorted(union))
    if stable_port:
        env["JJX_STABLE_PORT"] = str(stable_port)
    # Autostop: by default the run stops at the first passing test that
    # dials the workload. -e disables it, and --stable and --until imply
    # -e. The plugin loads with -p from the package directory, which
    # PYTHONPATH prepends so the charm's integration environment finds it
    # even when jjx itself is not importable there. When the stop lands,
    # the plugin writes the stopped node ID to the sentinel file, which
    # jjx reads after the run to tell the user that not all tests ran.
    stop_active = not run_everything and bool(scanned)
    sentinel_path: Path | None = None
    if stop_active:
        sentinel_path = charm_root / _engine.STATE_DIR_NAME / "stopped-at"
        env["JJX_STOP_KEYS"] = ",".join(scanned)
        env["JJX_STOP_SENTINEL"] = str(sentinel_path)
        package_dir = str(Path(__file__).resolve().parent)
        env["PYTHONPATH"] = (
            f"{package_dir}{os.pathsep}{env['PYTHONPATH']}" if "PYTHONPATH" in env else package_dir
        )
        pytest_args.append("-p")
        pytest_args.append("_jjx_autostop")
    cmd = [
        "uv",
        "run",
        # jjx never re-locks: the preflight check guarantees the lockfile
        # is fresh, and --locked keeps this run honest if it has gone stale
        # since (for example, an editor touched pyproject mid-run).
        "--locked",
        *jjx_pytest_env_args(charm_root),
        "--group",
        "integration",
        "pytest",
        *pytest_args,
    ]

    try:
        returncode, interrupted = _run_pytest_session(cmd, env)
        # The placeholder charm has done its job as soon as the run is over.
        placeholder_charm.unlink()
        if interrupted:
            # The test tree was interrupted: tear models down before jjx exits.
            print()  # separate the teardown output from the interrupt report
            teardown_all_models()
            return 130  # Standard exit code for SIGINT
        container = _engine._running_workload_container()
        if container is None:
            print()  # separate the teardown output from the test report
            teardown_all_models()
            return returncode
        # The autostop sentinel: the plugin wrote it when the run stopped
        # at the first passing dialer, so the remaining tests never ran.
        stopped_early = sentinel_path is not None and sentinel_path.exists()
        if stopped_early:
            sentinel_path.unlink()
            # The rerun command keeps -d when the run detached.
            rerun = "jjx -d -e" if detach else "jjx -e"
            print(f"\nNot all tests ran. To run all tests, use '{rerun}' instead.", flush=True)
        if stable_port:
            print(
                f"\nWorkload running at {_engine.STABLE_PORT_ADDRESS}:{stable_port}",
                flush=True,
            )
        else:
            # The ports dialed by the last passing test that dialed any
            # literal, read from the tests' ASTs and the JUnit report.
            # Every dialed port publishes on the app's allocated host IP,
            # identity-mapped, so the host reaches the printed address
            # directly.
            ports = _port_scan.detected_ports(charm_root, junit_path)
            if ports:
                print(flush=True)
                for port in sorted(ports):
                    print(f"Workload running at {container.host_ip}:{port}", flush=True)
            else:
                # No passing test dialed the workload, so no port can be considered valid.
                message = (
                    "\nWorkload running with no validated port. "
                    "Validation requires a passing integration test that connects to the workload."
                )
                print(message, flush=True)
        # List user-facing endpoints for virtual COS charms (loki, etc.)
        # so the user can interact with them directly.
        cos_lines = _cos_endpoint_lines()
        if cos_lines:
            print(flush=True)
            for line in cos_lines:
                print(line, flush=True)
        if detach:
            print("\nRun 'jjx down' to tear down")
            return returncode
        print("\nPress Ctrl-C to tear down", flush=True)
        _pause_until_signalled()
        print()
        teardown_all_models()
        return 130  # Standard exit code for SIGINT
    except KeyboardInterrupt:
        # Destroy all models on Ctrl+C racing the pytest tree's return: a ^C
        # can arrive while the final prints are going out, before the pause.
        # The pytest and pause phases use non-raising handlers, so a press
        # landing during either is handled by that phase's own choreography.
        teardown_all_models()
        return 130  # Standard exit code for SIGINT
    finally:
        # Safety net: remove the placeholder even when the run ends by
        # exception, so no stray .charm file is ever left behind.
        placeholder_charm.unlink(missing_ok=True)
        # Also the JUnit report jjx asked pytest to write, the autostop
        # sentinel the plugin may have written, and the .jjx/ directory
        # jjx created for them — unless a detaching run left state
        # behind, which 'jjx down' owns.
        if junit_path is not None:
            junit_path.unlink(missing_ok=True)
        if sentinel_path is not None:
            sentinel_path.unlink(missing_ok=True)
        if junit_path is not None:
            state_dir = charm_root / _engine.STATE_DIR_NAME
            if not (state_dir / _engine.STATE_FILE_NAME).exists():
                shutil.rmtree(state_dir, ignore_errors=True)
