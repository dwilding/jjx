import os
import pathlib
import shutil
import signal
import subprocess
import time
import urllib.error
import urllib.request

import helpers_functional as helpers
import pytest

PACKAGE_DIR = pathlib.Path(__file__).parent.parent.parent


def wait_for_output_line(proc: subprocess.Popen[str], text: str) -> str:
    assert proc.stdout is not None
    deadline = time.monotonic() + 60.0
    while time.monotonic() < deadline:
        line = proc.stdout.readline()
        if not line:
            if proc.poll() is not None:
                break
            continue
        if text in line:
            return line.strip()
    raise AssertionError(f"did not find {text!r} in process output before timeout")


def assert_no_jjx_in_charm_venv(charm_dir: pathlib.Path) -> None:
    command = [
        charm_dir / ".venv" / "bin" / "python",
        "-c",
        "import importlib.util; raise SystemExit(0 if importlib.util.find_spec('jjx') is None else 1)",
    ]
    subprocess.run(
        command,
        check=True,
    )


def assert_connection(url: str) -> None:
    try:
        with urllib.request.urlopen(url, timeout=1):
            pass
    except urllib.error.URLError:
        raise AssertionError(f"expected connection to succeed for {url}")


def assert_no_connection(url: str) -> None:
    try:
        with urllib.request.urlopen(url, timeout=1):
            pass
    except urllib.error.URLError:
        return
    raise AssertionError(f"expected connection to fail for {url}")


def test_uvx_jjx(k8s_2_configurable):
    command = [
        "uvx",
        "--with-editable",
        PACKAGE_DIR,
        "jjx",
    ]
    proc = subprocess.Popen(
        command,
        cwd=k8s_2_configurable,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        model_line = wait_for_output_line(proc, "--juju-model ")
        model_name = model_line.split("--juju-model ")[1].split()[0]
        container_name = f"{model_name}-test-charm-demo-server"
        operator_container_name = f"{model_name}-test-charm-operator"
        status_line = wait_for_output_line(proc, "Workload running at ")
        _, _, workload_address = status_line.partition("Workload running at ")
        # The charm's integration tests dial the workload, so a port should be detected.
        assert workload_address.endswith(":8000")
        assert_connection(f"http://{workload_address}")
        assert_no_connection("http://127.0.0.1:8000")
        assert not (k8s_2_configurable / "placeholder.charm").exists()
        assert_no_jjx_in_charm_venv(k8s_2_configurable)
        # TEARDOWN
        proc.send_signal(signal.SIGINT)
        assert proc.wait(timeout=30) == 130
        assert proc.stdout is not None
        output = proc.stdout.read()
        assert f"Removed {container_name}" in output
        assert f"Removed {operator_container_name}" in output
        helpers.assert_no_container(container_name)
        helpers.assert_no_container(operator_container_name)
        assert not (k8s_2_configurable / ".jjx").exists()
    finally:
        if proc.poll() is None:
            proc.kill()


def test_uvx_jjx_stable(k8s_2_configurable):
    command = [
        "uvx",
        "--with-editable",
        PACKAGE_DIR,
        "jjx",
        "--stable",
        "8000",
    ]
    proc = subprocess.Popen(
        command,
        cwd=k8s_2_configurable,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        wait_for_output_line(proc, "Workload running at 127.220.0.1:8000")
        assert_connection("http://127.220.0.1:8000")
        # TEARDOWN
        proc.send_signal(signal.SIGINT)
        assert proc.wait(timeout=30) == 130
    finally:
        if proc.poll() is None:
            proc.kill()


def test_uv_run_jjx(k8s_2_configurable):
    command = [
        "uv",
        "pip",
        "install",
        "--editable",
        PACKAGE_DIR,
    ]
    subprocess.run(
        command,
        cwd=k8s_2_configurable,
        check=True,
    )
    command = [
        "uv",
        "run",
        "jjx",
    ]
    proc = subprocess.Popen(
        command,
        cwd=k8s_2_configurable,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        wait_for_output_line(proc, "Workload running at ")
        # TEARDOWN
        proc.send_signal(signal.SIGINT)
        assert proc.wait(timeout=30) == 130
    finally:
        if proc.poll() is None:
            proc.kill()


@pytest.mark.podman
def test_jjx_docker_override(k8s_2_configurable):
    # The Podman lane keeps Docker installed, so --docker is the only way
    # to exercise the override where it means something. A Podman-only
    # machine (a local single-runtime VM, say) has no Docker to force, so
    # the test skips there.
    if shutil.which("docker") is None:
        pytest.skip("docker is not installed; the override has nothing to force")
    command = [
        "uv",
        "run",
        "jjx",
        "-d",
        "--docker",
    ]
    result = subprocess.run(
        command,
        cwd=k8s_2_configurable,
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        assert result.returncode == 0, (
            f"jjx exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        # The preflight names the winner, and --docker means the winner is Docker.
        assert "using docker." in result.stdout
        assert "Workload running at " in result.stdout
        model_name = result.stdout.split("--juju-model ")[1].split()[0]
        container_name = f"{model_name}-test-charm-demo-server"
        operator_container_name = f"{model_name}-test-charm-operator"
        # The containers live in Docker, not the active Podman runtime.
        for name in (container_name, operator_container_name):
            subprocess.run(
                ["docker", "inspect", name],
                check=True,
            )
        # TEARDOWN
        # jjx down auto-picks Podman on this machine, so it must route to
        # the runtime the run recorded, or the Docker containers stay up.
        command = [
            "uv",
            "run",
            "jjx",
            "down",
        ]
        result = subprocess.run(
            command,
            cwd=k8s_2_configurable,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, (
            f"jjx down exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert f"Removed {container_name}" in result.stdout
        assert f"Removed {operator_container_name}" in result.stdout
        for name in (container_name, operator_container_name):
            result = subprocess.run(
                ["docker", "inspect", name],
                capture_output=True,
                text=True,
                check=False,
            )
            assert result.returncode != 0, f"container {name} still exists"
        assert not (k8s_2_configurable / ".jjx").exists()
    finally:
        # Safety net for jjx -d: run jjx down in case an assertion
        # failed before TEARDOWN completed.
        command = [
            "uv",
            "run",
            "jjx",
            "down",
        ]
        subprocess.run(
            command,
            cwd=k8s_2_configurable,
            capture_output=True,
            text=True,
            check=False,
        )


def test_jjx_detach_then_down(k8s_2_configurable):
    command = [
        "uv",
        "run",
        "jjx",
        "-d",
    ]
    result = subprocess.run(
        command,
        cwd=k8s_2_configurable,
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        assert result.returncode == 0, (
            f"jjx exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert "Workload running at " in result.stdout
        model_name = result.stdout.split("--juju-model ")[1].split()[0]
        container_name = f"{model_name}-test-charm-demo-server"
        operator_container_name = f"{model_name}-test-charm-operator"
        helpers.assert_container(container_name)
        helpers.assert_container(operator_container_name)
        assert not (k8s_2_configurable / "placeholder.charm").exists()
        # TEARDOWN
        command = [
            "uv",
            "run",
            "jjx",
            "down",
        ]
        result = subprocess.run(
            command,
            cwd=k8s_2_configurable,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, (
            f"jjx down exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert f"Removed {container_name}" in result.stdout
        assert f"Removed {operator_container_name}" in result.stdout
        helpers.assert_no_container(container_name)
        helpers.assert_no_container(operator_container_name)
        assert not (k8s_2_configurable / ".jjx").exists()
    finally:
        # Safety net for jjx -d: run jjx down in case an assertion
        # failed before TEARDOWN completed.
        command = [
            "uv",
            "run",
            "jjx",
            "down",
        ]
        subprocess.run(
            command,
            cwd=k8s_2_configurable,
            capture_output=True,
            text=True,
            check=False,
        )


def test_jjx_detach_then_rerun(k8s_2_configurable):
    command = [
        "uv",
        "run",
        "jjx",
        "-d",
    ]
    subprocess.run(
        command,
        cwd=k8s_2_configurable,
        check=True,
    )
    result = subprocess.run(
        command,
        cwd=k8s_2_configurable,
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        assert result.returncode == 1
        assert "Workload running at " not in result.stdout
        assert " is up" in result.stderr
        assert (k8s_2_configurable / ".jjx").exists()
        # TEARDOWN
        command = [
            "uv",
            "run",
            "jjx",
            "down",
        ]
        result = subprocess.run(
            command,
            cwd=k8s_2_configurable,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, (
            f"jjx down exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert result.stdout.count("Removed ") == 2
    finally:
        # Safety net for jjx -d: run jjx down in case an assertion
        # failed before TEARDOWN completed.
        command = [
            "uv",
            "run",
            "jjx",
            "down",
        ]
        subprocess.run(
            command,
            cwd=k8s_2_configurable,
            capture_output=True,
            text=True,
            check=False,
        )


def test_jjx_no_deploy(k8s_2_configurable):
    # Break the integration test that deploys the charm.
    test_charm = k8s_2_configurable / "tests" / "integration" / "test_charm.py"
    test_charm.write_text(test_charm.read_text().replace("juju.deploy", "juju.dont_deploy"))
    command = [
        "uv",
        "run",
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
    assert "Workload running at " not in result.stdout
    model_name = result.stdout.split("--juju-model ")[1].split()[0]
    helpers.assert_no_container(f"{model_name}-test-charm-operator")
    helpers.assert_no_container(f"{model_name}-test-charm-demo-server")
    assert not (k8s_2_configurable / ".jjx").exists()
