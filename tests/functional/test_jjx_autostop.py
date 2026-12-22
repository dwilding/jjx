import pathlib

import helpers_functional as helpers
from helpers_functional import charm_test_source, jjx_down, run_jjx

PRISTINE = charm_test_source()

# A passing dialer after the stored charm's own dialer. A run that stops at
# the first passing dialer never reaches it.
EXTRA_DIALER = '''

def test_extra_dial(charm: pathlib.Path, juju: jubilant.Juju):
    """Dial the workload again, after the stored charm's own dialer."""
    unit_address = juju.status().apps[APP_NAME].units[f"{APP_NAME}/0"].address
    urllib.request.urlopen(f"http://{unit_address}:8000/version", timeout=2)
'''

# A failing test after the stored charm's dialer.
FAILING = '\n\ndef test_always_fails():\n    raise AssertionError("deliberate failure")\n'

# A passing test that does not dial, for runs where the dialer itself fails.
EXTRA = '''

def test_extra():
    """Pass without dialing the workload."""
'''

# A dialer whose case IDs contain "::" and a space, which the node ID
# parsing must survive. Both ports appear as literals in the body, so
# the port scanner sees them.
PARAM_DIALER = '''@pytest.mark.parametrize("port", [8000, 8001], ids=["a::b", "with space"])
def test_param_dial(charm: pathlib.Path, juju: jubilant.Juju, port: int):
    """Dial the workload at the parametrized port."""
    unit_address = juju.status().apps[APP_NAME].units[f"{APP_NAME}/0"].address
    if port == 8000:
        urllib.request.urlopen(f"http://{unit_address}:8000/version", timeout=2)
    else:
        urllib.request.urlopen(f"http://{unit_address}:8001/version", timeout=2)'''

# A dialer whose only case ID contains a space, which the collect
# listing must keep.
SPACE_DIALER = '''@pytest.mark.parametrize("path", ["/version"], ids=["get version"])
def test_space_dial(charm: pathlib.Path, juju: jubilant.Juju, path: str):
    """Dial the workload at the given path."""
    unit_address = juju.status().apps[APP_NAME].units[f"{APP_NAME}/0"].address
    urllib.request.urlopen(f"http://{unit_address}:8000{path}", timeout=2)'''

# A second module whose test_workload shares the stored charm's dialer
# name and dials a second port.
EXTRA_MODULE = '''import pathlib
import urllib.request

import jubilant

APP_NAME = "fastapi-demo"


def test_workload(charm: pathlib.Path, juju: jubilant.Juju):
    """Dial the workload on a second port."""
    unit_address = juju.status().apps[APP_NAME].units[f"{APP_NAME}/0"].address
    urllib.request.urlopen(f"http://{unit_address}:8001/version", timeout=2)
'''

# A module pytest does not collect (helpers.py, not test_*.py) whose
# test_workload shares the stored charm's dialer name and dials a second
# port. Its ports must not publish.
UNCOLLECTED_MODULE = '''import pathlib
import urllib.request

import jubilant

APP_NAME = "fastapi-demo"


def test_workload(charm: pathlib.Path, juju: jubilant.Juju):
    """Dial the workload on a second port."""
    unit_address = juju.status().apps[APP_NAME].units[f"{APP_NAME}/0"].address
    urllib.request.urlopen(f"http://{unit_address}:8001/version", timeout=2)
'''

# A module collected before the stored charm's, whose test_workload does
# not dial. A passing verdict from it must not stop the run.
NON_DIALING_MODULE = '''import pathlib

import jubilant

APP_NAME = "fastapi-demo"


def test_workload(charm: pathlib.Path, juju: jubilant.Juju):
    """Pass without dialing the workload."""
'''


def write_tests(charm_dir: pathlib.Path, text: str) -> None:
    # Each test composes the suite from the pristine source, so the order
    # tests run in does not matter.
    (charm_dir / "tests" / "integration" / "test_charm.py").write_text(text)


def break_dialer(text: str) -> str:
    # Fail the stored charm's dialer before it dials.
    return text.replace(
        '"""Verify that the workload can be reached over HTTP."""',
        '"""Verify that the workload can be reached over HTTP."""\n'
        '    assert False, "deliberate failure"',
    )


def break_version_test(text: str) -> str:
    # Fail the test that runs before the stored charm's dialer.
    return text.replace(
        "juju.wait(lambda status: status.apps[APP_NAME].version == expected_version)",
        'assert False, "deliberate failure"',
    )


def test_autostop_stops_at_first_passing_dialer(k8s_2_configurable):
    # The run stops at the first passing dialer, skipping the second.
    write_tests(k8s_2_configurable, PRISTINE + EXTRA_DIALER)
    result = run_jjx(k8s_2_configurable)
    try:
        assert result.returncode == 0, (
            f"jjx exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert "test_charm.py::test_workload " in result.stdout
        # The second dialer never runs: the stop landed at the first.
        assert "test_charm.py::test_extra_dial " not in result.stdout
        assert "Workload running at " in result.stdout
        # TEARDOWN
        result = jjx_down(k8s_2_configurable)
        assert result.returncode == 0, (
            f"jjx down exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert "Removed " in result.stdout
    finally:
        # Safety net for jjx -d: run jjx down in case an assertion
        # failed before TEARDOWN completed.
        jjx_down(k8s_2_configurable)


def test_autostop_ignores_failure_after_dialer(k8s_2_configurable):
    # The stop lands before the failing test, so the run exits 0.
    write_tests(k8s_2_configurable, PRISTINE + FAILING)
    result = run_jjx(k8s_2_configurable)
    try:
        assert result.returncode == 0, (
            f"jjx exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert "test_charm.py::test_workload " in result.stdout
        assert "test_charm.py::test_always_fails " not in result.stdout
        assert "Workload running at " in result.stdout
        # TEARDOWN
        result = jjx_down(k8s_2_configurable)
        assert result.returncode == 0, (
            f"jjx down exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert "Removed " in result.stdout
    finally:
        # Safety net for jjx -d: run jjx down in case an assertion
        # failed before TEARDOWN completed.
        jjx_down(k8s_2_configurable)


def test_e_runs_every_test(k8s_2_configurable):
    # -e disables the stop: the failing test runs and fails the run.
    write_tests(k8s_2_configurable, PRISTINE + FAILING)
    result = run_jjx(k8s_2_configurable, "-e")
    try:
        assert result.returncode == 1
        assert "test_charm.py::test_always_fails " in result.stdout
        # The last passing dialer still wins, so its port is detected.
        assert "Workload running at " in result.stdout
        # TEARDOWN
        result = jjx_down(k8s_2_configurable)
        assert result.returncode == 0, (
            f"jjx down exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert "Removed " in result.stdout
    finally:
        # Safety net for jjx -d: run jjx down in case an assertion
        # failed before TEARDOWN completed.
        jjx_down(k8s_2_configurable)


def test_stable_implies_e(k8s_2_configurable):
    # --stable implies -e: the failing test runs and fails the run.
    write_tests(k8s_2_configurable, PRISTINE + FAILING)
    result = run_jjx(k8s_2_configurable, "--stable", "8000")
    try:
        assert result.returncode == 1
        assert "test_charm.py::test_always_fails " in result.stdout
        # The stable address prints instead of a detected port.
        assert "Workload running at 127.220.0.1:8000" in result.stdout
        # TEARDOWN
        result = jjx_down(k8s_2_configurable)
        assert result.returncode == 0, (
            f"jjx down exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert "Removed " in result.stdout
    finally:
        # Safety net for jjx -d: run jjx down in case an assertion
        # failed before TEARDOWN completed.
        jjx_down(k8s_2_configurable)


def test_failing_dialer_does_not_stop(k8s_2_configurable):
    # A failing dialer does not stop the run: only a passing dialer's
    # verdict validates an address.
    write_tests(k8s_2_configurable, break_dialer(PRISTINE) + EXTRA)
    result = run_jjx(k8s_2_configurable)
    try:
        assert result.returncode == 1
        # The later test ran, so the run did not stop at the dialer.
        assert "test_charm.py::test_extra " in result.stdout
        assert "Workload running with no validated port." in result.stdout
        assert "Workload running at " not in result.stdout
        # TEARDOWN
        result = jjx_down(k8s_2_configurable)
        assert result.returncode == 0, (
            f"jjx down exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert "Removed " in result.stdout
    finally:
        # Safety net for jjx -d: run jjx down in case an assertion
        # failed before TEARDOWN completed.
        jjx_down(k8s_2_configurable)


def test_stop_with_earlier_failure(k8s_2_configurable):
    # An earlier failure does not prevent the stop, and the run still
    # exits 1: the stop is a short-circuit, not a success.
    write_tests(k8s_2_configurable, break_version_test(PRISTINE) + FAILING)
    result = run_jjx(k8s_2_configurable)
    try:
        assert result.returncode == 1
        assert "test_charm.py::test_workload_version_is_set " in result.stdout
        # The stop landed at the dialer, before the failing test.
        assert "test_charm.py::test_always_fails " not in result.stdout
        assert "Workload running at " in result.stdout
        # TEARDOWN
        result = jjx_down(k8s_2_configurable)
        assert result.returncode == 0, (
            f"jjx down exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert "Removed " in result.stdout
    finally:
        # Safety net for jjx -d: run jjx down in case an assertion
        # failed before TEARDOWN completed.
        jjx_down(k8s_2_configurable)


def test_stop_prints_not_all_tests_ran(k8s_2_configurable):
    # The stopped run tells the user that tests remain, and names the
    # command that runs them. The run detached, so the command keeps -d.
    write_tests(k8s_2_configurable, PRISTINE + EXTRA_DIALER)
    result = run_jjx(k8s_2_configurable)
    try:
        assert result.returncode == 0, (
            f"jjx exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert "Not all tests ran. To run all tests, use 'jjx -d -e' instead." in result.stdout
        # TEARDOWN
        result = jjx_down(k8s_2_configurable)
        assert result.returncode == 0, (
            f"jjx down exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert "Removed " in result.stdout
    finally:
        # Safety net for jjx -d: run jjx down in case an assertion
        # failed before TEARDOWN completed.
        jjx_down(k8s_2_configurable)


def test_e_prints_no_not_all_tests_ran(k8s_2_configurable):
    # -e runs every test, so the run has nothing to announce.
    write_tests(k8s_2_configurable, PRISTINE + EXTRA_DIALER)
    result = run_jjx(k8s_2_configurable, "-e")
    try:
        assert result.returncode == 0, (
            f"jjx exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert "test_charm.py::test_extra_dial " in result.stdout
        assert "Not all tests ran." not in result.stdout
        # TEARDOWN
        result = jjx_down(k8s_2_configurable)
        assert result.returncode == 0, (
            f"jjx down exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert "Removed " in result.stdout
    finally:
        # Safety net for jjx -d: run jjx down in case an assertion
        # failed before TEARDOWN completed.
        jjx_down(k8s_2_configurable)


def test_uncollected_test_does_not_publish(k8s_2_configurable):
    # A test_ function in a module pytest never collects publishes
    # nothing: the collect pass gates the publish set.
    extra = k8s_2_configurable / "tests" / "integration" / "helpers.py"
    extra.write_text(
        "def test_uncollected_dial():\n"
        '    address = "http://127.220.0.1:9999"\n'
        "    assert address\n"
    )
    try:
        result = run_jjx(k8s_2_configurable, "-e")
        try:
            assert result.returncode == 0, (
                f"jjx exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )
            # The uncollected test's port never publishes: the workload
            # container's bindings do not include it.
            model_name = result.stdout.split("--juju-model ")[1].split()[0]
            container_name = f"{model_name}-test-charm-demo-server"
            assert helpers.published_ports(container_name) == {8000}
            # TEARDOWN
            result = jjx_down(k8s_2_configurable)
            assert result.returncode == 0, (
                f"jjx down exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )
            assert "Removed " in result.stdout
        finally:
            # Safety net for jjx -d: run jjx down in case an assertion
            # failed before TEARDOWN completed.
            jjx_down(k8s_2_configurable)
    finally:
        # Safety net: remove the extra module even if an assertion failed.
        extra.unlink(missing_ok=True)


def test_parametrized_dialer_stops_at_first_case(k8s_2_configurable):
    # The dialer's case IDs contain "::" and a space.
    # The charm's addopts raise the verbosity, which the collect pass must
    # override.
    # The run stops at the first passing case, and both dialed ports publish.
    write_tests(
        k8s_2_configurable,
        PRISTINE.replace("def test_workload(", PARAM_DIALER + "\n\n\ndef test_workload(", 1),
    )
    pyproject = k8s_2_configurable / "pyproject.toml"
    original = pyproject.read_text()
    marker = 'filterwarnings = ["error"]'
    pyproject.write_text(original.replace(marker, marker + '\naddopts = "-v"'))
    try:
        result = run_jjx(k8s_2_configurable)
        try:
            assert result.returncode == 0, (
                f"jjx exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )
            assert "Not all tests ran. To run all tests, use 'jjx -d -e' instead." in result.stdout
            assert "test_charm.py::test_param_dial[a::b] " in result.stdout
            # The second case never runs: the stop landed at the first.
            assert "test_charm.py::test_param_dial[with space] " not in result.stdout
            assert "test_charm.py::test_workload " not in result.stdout
            model_name = result.stdout.split("--juju-model ")[1].split()[0]
            container_name = f"{model_name}-test-charm-demo-server"
            assert helpers.published_ports(container_name) == {8000, 8001}
            assert "Workload running at " in result.stdout
            # TEARDOWN
            result = jjx_down(k8s_2_configurable)
            assert result.returncode == 0, (
                f"jjx down exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )
            assert "Removed " in result.stdout
        finally:
            # Safety net for jjx -d: run jjx down in case an assertion
            # failed before TEARDOWN completed.
            jjx_down(k8s_2_configurable)
    finally:
        # Restore the pyproject even if an assertion failed.
        pyproject.write_text(original)


def test_stop_at_dialer_with_space_in_case_id(k8s_2_configurable):
    # The dialer's only case ID contains a space, which the collect
    # listing must keep.
    # The stop lands at that dialer, before the stored charm's own dialer.
    write_tests(
        k8s_2_configurable,
        PRISTINE.replace("def test_workload(", SPACE_DIALER + "\n\n\ndef test_workload(", 1),
    )
    result = run_jjx(k8s_2_configurable)
    try:
        assert result.returncode == 0, (
            f"jjx exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert "Not all tests ran. To run all tests, use 'jjx -d -e' instead." in result.stdout
        assert "test_charm.py::test_space_dial[get version] " in result.stdout
        # The stop landed at the inserted dialer, before the stored charm's.
        assert "test_charm.py::test_workload " not in result.stdout
        assert "Workload running at " in result.stdout
        # TEARDOWN
        result = jjx_down(k8s_2_configurable)
        assert result.returncode == 0, (
            f"jjx down exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert "Removed " in result.stdout
    finally:
        # Safety net for jjx -d: run jjx down in case an assertion
        # failed before TEARDOWN completed.
        jjx_down(k8s_2_configurable)


def test_same_name_dialers_union_their_ports(k8s_2_configurable):
    # A second module defines a dialer sharing the stored charm's dialer
    # name, on a second port.
    # Both modules are collected, so both keys survive the gate and the
    # union publishes both ports.
    # The stop lands at the stored charm's dialer, and the second module's
    # never runs.
    write_tests(k8s_2_configurable, PRISTINE)
    extra = k8s_2_configurable / "tests" / "integration" / "test_extra.py"
    extra.write_text(EXTRA_MODULE)
    try:
        result = run_jjx(k8s_2_configurable)
        try:
            assert result.returncode == 0, (
                f"jjx exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )
            assert "Not all tests ran. To run all tests, use 'jjx -d -e' instead." in result.stdout
            assert "test_charm.py::test_workload " in result.stdout
            # The stop landed at the first same-name dialer, so the second
            # module's never ran.
            assert "test_extra.py::test_workload " not in result.stdout
            model_name = result.stdout.split("--juju-model ")[1].split()[0]
            container_name = f"{model_name}-test-charm-demo-server"
            assert helpers.published_ports(container_name) == {8000, 8001}
            assert "Workload running at " in result.stdout
            # TEARDOWN
            result = jjx_down(k8s_2_configurable)
            assert result.returncode == 0, (
                f"jjx down exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )
            assert "Removed " in result.stdout
        finally:
            # Safety net for jjx -d: run jjx down in case an assertion
            # failed before TEARDOWN completed.
            jjx_down(k8s_2_configurable)
    finally:
        # Safety net: remove the extra module even if an assertion failed.
        extra.unlink(missing_ok=True)


def test_uncollected_same_name_dialer_does_not_publish(k8s_2_configurable):
    # A helper module pytest never collects defines a same-named dialer.
    # Its port must not publish: the gate keys by node ID, so the helper
    # keys separately from the collected test.
    write_tests(k8s_2_configurable, PRISTINE)
    helper = k8s_2_configurable / "tests" / "integration" / "helpers.py"
    helper.write_text(UNCOLLECTED_MODULE)
    try:
        result = run_jjx(k8s_2_configurable)
        try:
            assert result.returncode == 0, (
                f"jjx exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )
            assert "test_charm.py::test_workload " in result.stdout
            model_name = result.stdout.split("--juju-model ")[1].split()[0]
            container_name = f"{model_name}-test-charm-demo-server"
            assert helpers.published_ports(container_name) == {8000}
            assert "Workload running at " in result.stdout
            # TEARDOWN
            result = jjx_down(k8s_2_configurable)
            assert result.returncode == 0, (
                f"jjx down exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )
            assert "Removed " in result.stdout
        finally:
            # Safety net for jjx -d: run jjx down in case an assertion
            # failed before TEARDOWN completed.
            jjx_down(k8s_2_configurable)
    finally:
        # Safety net: remove the helper module even if an assertion failed.
        helper.unlink(missing_ok=True)


def test_non_dialing_same_name_test_does_not_stop(k8s_2_configurable):
    # A module collected before the stored charm's defines a same-named
    # test that does not dial.
    # Its passing verdict must not stop the run: the stop set keys by
    # node ID, so only the real dialer's verdict can stop it.
    # A passing test after the dialer keeps the dialer off the final
    # slot, so its stop is real and announces itself.
    write_tests(k8s_2_configurable, PRISTINE + EXTRA)
    extra = k8s_2_configurable / "tests" / "integration" / "test_aaa.py"
    extra.write_text(NON_DIALING_MODULE)
    try:
        result = run_jjx(k8s_2_configurable)
        try:
            assert result.returncode == 0, (
                f"jjx exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )
            # The non-dialing same-name test ran and passed.
            assert "test_aaa.py::test_workload " in result.stdout
            # The stop landed at the real dialer, not at the non-dialer.
            assert "test_charm.py::test_workload " in result.stdout
            assert "test_charm.py::test_extra " not in result.stdout
            assert "Not all tests ran. To run all tests, use 'jjx -d -e' instead." in result.stdout
            assert "Workload running at " in result.stdout
            # TEARDOWN
            result = jjx_down(k8s_2_configurable)
            assert result.returncode == 0, (
                f"jjx down exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )
            assert "Removed " in result.stdout
        finally:
            # Safety net for jjx -d: run jjx down in case an assertion
            # failed before TEARDOWN completed.
            jjx_down(k8s_2_configurable)
    finally:
        # Safety net: remove the extra module even if an assertion failed.
        extra.unlink(missing_ok=True)
