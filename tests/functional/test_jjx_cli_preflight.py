import json
import os
import pathlib
import subprocess

import pytest

PACKAGE_DIR = pathlib.Path(__file__).parent.parent.parent
SHIMS_DIR = pathlib.Path(__file__).parent / "shims"


def test_jjx_cli_needs_plugin(k8s_2_configurable):
    # Remove pytest-jubilant so jjx's preflight check fails fast.
    command = [
        "uv",
        "remove",
        "--group",
        "integration",
        "pytest-jubilant",
    ]
    subprocess.run(
        command,
        cwd=k8s_2_configurable,
        check=True,
    )
    # Run jjx. It should fail fast because pytest-jubilant is missing.
    command = [
        "uvx",
        "--with-editable",
        PACKAGE_DIR,
        "jjx",
    ]
    result = subprocess.run(
        command,
        cwd=k8s_2_configurable,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "Error: pytest-jubilant is not in the 'integration' dependency group." in result.stderr
    assert not (k8s_2_configurable / ".jjx").exists()
    assert not (k8s_2_configurable / "placeholder.charm").exists()


@pytest.mark.docker
def test_jjx_cli_needs_docker(k8s_2_configurable):
    docker_shim_dir = SHIMS_DIR / "docker-unavailable"
    env = {
        **os.environ,
        "PATH": f"{docker_shim_dir}:{os.environ['PATH']}",
    }
    # Run jjx. It should fail fast because Docker is not available.
    command = [
        "uvx",
        "--with-editable",
        PACKAGE_DIR,
        "jjx",
    ]
    result = subprocess.run(
        command,
        cwd=k8s_2_configurable,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "Error: Docker is not running." in result.stderr
    assert not (k8s_2_configurable / ".jjx").exists()
    assert not (k8s_2_configurable / "placeholder.charm").exists()


@pytest.mark.podman
def test_jjx_cli_needs_podman(k8s_2_configurable):
    podman_shim_dir = SHIMS_DIR / "podman-unavailable"
    env = {
        **os.environ,
        "PATH": f"{podman_shim_dir}:{os.environ['PATH']}",
    }
    # Run jjx. It should fail fast because Podman is not available.
    command = [
        "uvx",
        "--with-editable",
        PACKAGE_DIR,
        "jjx",
    ]
    result = subprocess.run(
        command,
        cwd=k8s_2_configurable,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "Error: Podman is not running." in result.stderr
    assert not (k8s_2_configurable / ".jjx").exists()
    assert not (k8s_2_configurable / "placeholder.charm").exists()


@pytest.mark.podman
def test_jjx_cli_rejects_privileged_port(k8s_2_configurable):
    # Restore pytest-jubilant so we reach the port check.
    command = [
        "uv",
        "add",
        "--group",
        "integration",
        "pytest-jubilant",
    ]
    subprocess.run(
        command,
        cwd=k8s_2_configurable,
        check=True,
    )
    # Check that port 80 is rejected.
    command = [
        "uvx",
        "--with-editable",
        PACKAGE_DIR,
        "jjx",
        "-d",
        "--stable",
        "80",
    ]
    result = subprocess.run(
        command,
        cwd=k8s_2_configurable,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "Error: Unable to publish ports: 80." in result.stderr
    assert "Lowest publishable port is 1024." in result.stderr
    assert not (k8s_2_configurable / ".jjx").exists()
    assert not (k8s_2_configurable / "placeholder.charm").exists()


def test_jjx_cli_unknown_argument(k8s_2_configurable):
    # jjx passes no options through to pytest, so an unknown option or
    # command fails fast at flag parsing, before any preflight touches state.
    command = [
        "uvx",
        "--with-editable",
        PACKAGE_DIR,
        "jjx",
        "-d",
        "--bogus",
    ]
    result = subprocess.run(
        command,
        cwd=k8s_2_configurable,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "Error: Unknown option or command: --bogus" in result.stderr
    assert not (k8s_2_configurable / ".jjx").exists()
    assert not (k8s_2_configurable / "placeholder.charm").exists()


def test_jjx_cli_stable_rejects_non_ascii_digit(k8s_2_configurable):
    # "²" is a Unicode digit that int() rejects, so the flag parser must
    # reject it rather than crash.
    command = [
        "uvx",
        "--with-editable",
        PACKAGE_DIR,
        "jjx",
        "-d",
        "--stable",
        "²",
    ]
    result = subprocess.run(
        command,
        cwd=k8s_2_configurable,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "Error: No port specified." in result.stderr
    assert not (k8s_2_configurable / ".jjx").exists()
    assert not (k8s_2_configurable / "placeholder.charm").exists()


def test_jjx_cli_needs_pyproject(temp_dir):
    # An empty directory is not a charm root, so jjx fails fast rather
    # than report a missing dependency group that never existed.
    empty_dir = temp_dir / "not-a-charm"
    empty_dir.mkdir()
    command = [
        "uvx",
        "--with-editable",
        PACKAGE_DIR,
        "jjx",
    ]
    result = subprocess.run(
        command,
        cwd=empty_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "Error: No charm in this directory." in result.stderr
    assert not (empty_dir / ".jjx").exists()
    assert not (empty_dir / "placeholder.charm").exists()


def test_jjx_cli_needs_integration_tests(k8s_2_configurable):
    # A project without tests/integration is not a charm root, so jjx
    # fails fast rather than build a venv and let pytest report the
    # missing directory.
    tests_dir = k8s_2_configurable / "tests" / "integration"
    tests_dir.rename(k8s_2_configurable / "tests" / "integration-moved")
    try:
        command = [
            "uvx",
            "--with-editable",
            PACKAGE_DIR,
            "jjx",
        ]
        result = subprocess.run(
            command,
            cwd=k8s_2_configurable,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 1
        assert "Error: No tests directory: tests/integration" in result.stderr
        assert not (k8s_2_configurable / ".jjx").exists()
        assert not (k8s_2_configurable / "placeholder.charm").exists()
    finally:
        # Safety net: restore the tests even if an assertion failed.
        (k8s_2_configurable / "tests" / "integration-moved").rename(tests_dir)


def test_jjx_cli_needs_lockfile(k8s_2_configurable):
    # jjx never creates a lockfile, so hiding the charm's uv.lock makes
    # the preflight fail fast instead of letting an inner uv run lock.
    lockfile = k8s_2_configurable / "uv.lock"
    lockfile.rename(k8s_2_configurable / "uv.lock-moved")
    try:
        command = [
            "uvx",
            "--with-editable",
            PACKAGE_DIR,
            "jjx",
        ]
        result = subprocess.run(
            command,
            cwd=k8s_2_configurable,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 1
        assert "Error: No lockfile. Run 'uv lock'." in result.stderr
        assert not (k8s_2_configurable / ".jjx").exists()
        assert not (k8s_2_configurable / "placeholder.charm").exists()
    finally:
        # Safety net: restore the lockfile even if an assertion failed.
        (k8s_2_configurable / "uv.lock-moved").rename(lockfile)


def test_jjx_cli_needs_fresh_lockfile(k8s_2_configurable):
    # Widening a dependency's version range makes the lockfile stale, so
    # the preflight fails fast instead of letting an inner uv run re-lock.
    pyproject = k8s_2_configurable / "pyproject.toml"
    original = pyproject.read_text()
    modified = original.replace('"PyYAML>=6.0,<7",', '"PyYAML>=6.0,<8",')
    assert modified != original
    pyproject.write_text(modified)
    try:
        command = [
            "uvx",
            "--with-editable",
            PACKAGE_DIR,
            "jjx",
        ]
        result = subprocess.run(
            command,
            cwd=k8s_2_configurable,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 1
        assert "Error: Stale lockfile. Run 'uv lock'." in result.stderr
        assert not (k8s_2_configurable / ".jjx").exists()
        assert not (k8s_2_configurable / "placeholder.charm").exists()
    finally:
        # Safety net: restore the pyproject even if an assertion failed.
        pyproject.write_text(original)


def test_jjx_cli_surfaces_uv_error(k8s_2_configurable):
    # An unparesable pyproject.toml is not a lockfile problem. jjx should
    # surface uv's error message and exit code.
    pyproject = k8s_2_configurable / "pyproject.toml"
    original = pyproject.read_text()
    pyproject.write_text("this is not valid toml [[[\n")
    try:
        command = [
            "uvx",
            "--with-editable",
            PACKAGE_DIR,
            "jjx",
        ]
        result = subprocess.run(
            command,
            cwd=k8s_2_configurable,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 2
        assert "Failed to parse: pyproject.toml" in result.stderr
        assert not (k8s_2_configurable / ".jjx").exists()
        assert not (k8s_2_configurable / "placeholder.charm").exists()
    finally:
        # Safety net: restore the pyproject even if an assertion failed.
        pyproject.write_text(original)


def test_jjx_cli_version(temp_dir):
    # The version command dispatches before any preflight, so it works
    # from a directory that is not a charm root.
    empty_dir = temp_dir / "not-a-charm-version"
    empty_dir.mkdir()
    command = [
        "uvx",
        "--with-editable",
        PACKAGE_DIR,
        "jjx",
        "version",
    ]
    result = subprocess.run(
        command,
        cwd=empty_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert result.stdout.startswith("jjx ")


def test_jjx_cli_version_flag_points_at_command(temp_dir):
    # The GNU habit gets a direct answer rather than the generic
    # unknown-option error.
    empty_dir = temp_dir / "not-a-charm-version-flag"
    empty_dir.mkdir()
    command = [
        "uvx",
        "--with-editable",
        PACKAGE_DIR,
        "jjx",
        "--version",
    ]
    result = subprocess.run(
        command,
        cwd=empty_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "Error: Unknown option or command: --version." in result.stderr
    assert "Use 'jjx version' instead." in result.stderr


def test_jjx_cli_help(temp_dir):
    # The help command dispatches before any preflight, so it works
    # from a directory that is not a charm root.
    empty_dir = temp_dir / "not-a-charm-help"
    empty_dir.mkdir()
    command = [
        "uvx",
        "--with-editable",
        PACKAGE_DIR,
        "jjx",
        "help",
    ]
    result = subprocess.run(
        command,
        cwd=empty_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "Run a charm's workload, using the charm's integration tests:" in result.stdout
    assert "jjx down" in result.stdout
    assert "jjx system" in result.stdout
    assert "jjx version" in result.stdout


def test_jjx_cli_system(temp_dir):
    # The 'system' command can be run from anywhere.
    empty_dir = temp_dir / "not-a-charm-system"
    empty_dir.mkdir()
    command = [
        "uvx",
        "--with-editable",
        PACKAGE_DIR,
        "jjx",
        "system",
    ]
    result = subprocess.run(
        command,
        cwd=empty_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"jjx system exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    assert "jjx will use " in result.stdout


def test_jjx_cli_system_rejects_options(temp_dir):
    # Like the other non-run commands, 'system' takes no options.
    empty_dir = temp_dir / "not-a-charm-system-options"
    empty_dir.mkdir()
    command = [
        "uvx",
        "--with-editable",
        PACKAGE_DIR,
        "jjx",
        "system",
        "--docker",
    ]
    result = subprocess.run(
        command,
        cwd=empty_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "Error: This command has no options." in result.stderr


@pytest.mark.podman
def test_jjx_cli_system_fails_when_podman_down(temp_dir):
    # The 'system' command exits 1 if the active runtime is unavailable.
    empty_dir = temp_dir / "not-a-charm-system-down"
    empty_dir.mkdir()
    podman_shim_dir = SHIMS_DIR / "podman-unavailable"
    env = {
        **os.environ,
        "PATH": f"{podman_shim_dir}:{os.environ['PATH']}",
    }
    command = [
        "uvx",
        "--with-editable",
        PACKAGE_DIR,
        "jjx",
        "system",
    ]
    result = subprocess.run(
        command,
        cwd=empty_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "✘ Running" in result.stdout
    assert "jjx will fail because Podman is not running." in result.stdout


@pytest.mark.podman
def test_jjx_cli_down_fails_when_podman_down(temp_dir):
    # The 'down' command exits 1 if the runtime can't remove a container.
    empty_dir = temp_dir / "not-a-charm-down"
    empty_dir.mkdir()
    (empty_dir / ".jjx").mkdir()
    (empty_dir / ".jjx" / "state.json").write_text(
        json.dumps(
            {
                "models": {
                    "test-model": {
                        "apps": {
                            "test-app": {
                                "container_name": "test-model-test-app",
                            },
                        },
                    },
                },
                "runtime": "podman",
            }
        ),
        encoding="utf-8",
    )
    podman_shim_dir = SHIMS_DIR / "podman-unavailable"
    env = {
        **os.environ,
        "PATH": f"{podman_shim_dir}:{os.environ['PATH']}",
    }
    command = [
        "uvx",
        "--with-editable",
        PACKAGE_DIR,
        "jjx",
        "down",
    ]
    result = subprocess.run(
        command,
        cwd=empty_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "Error: Unable to remove container: " in result.stderr


def test_jjx_cli_help_pointer_on_unknown_option(temp_dir):
    # An unknown option points at the help, so the usage is one command
    # away from any mistake. Flag parsing runs before any preflight, so
    # the test needs no charm.
    empty_dir = temp_dir / "not-a-charm-help-pointer"
    empty_dir.mkdir()
    command = [
        "uvx",
        "--with-editable",
        PACKAGE_DIR,
        "jjx",
        "-d",
        "--bogus",
    ]
    result = subprocess.run(
        command,
        cwd=empty_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "Error: Unknown option or command: --bogus. Check 'jjx help'." in result.stderr
