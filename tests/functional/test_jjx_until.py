import pathlib

from helpers_functional import charm_test_source, jjx_down, run_jjx

PRISTINE = charm_test_source()

# A passing dialer after the stored charm's own dialer.
EXTRA_DIALER = '''

def test_extra_dial(charm: pathlib.Path, juju: jubilant.Juju):
    """Dial the workload again, after the stored charm's own dialer."""
    unit_address = juju.status().apps[APP_NAME].units[f"{APP_NAME}/0"].address
    urllib.request.urlopen(f"http://{unit_address}:8000/version", timeout=2)
'''

# A dialer whose case IDs contain "::" and a space. Both cases dial the
# same served port, so a cut that keeps them runs them to completion.
PARAM_DIALER = '''@pytest.mark.parametrize("path", ["/version", "/version"], ids=["a::b", "with space"])
def test_param_dial(charm: pathlib.Path, juju: jubilant.Juju, path: str):
    """Dial the workload at the given path."""
    unit_address = juju.status().apps[APP_NAME].units[f"{APP_NAME}/0"].address
    urllib.request.urlopen(f"http://{unit_address}:8000{path}", timeout=2)'''


def write_tests(charm_dir: pathlib.Path, text: str) -> None:
    (charm_dir / "tests" / "integration" / "test_charm.py").write_text(text)


def test_until_full_node_id(k8s_2_configurable):
    # The cut keeps the first two tests and stops before the dialer.
    result = run_jjx(
        k8s_2_configurable,
        "--until",
        "tests/integration/test_charm.py::test_workload_version_is_set",
    )
    try:
        assert result.returncode == 0, (
            f"jjx exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert "test_charm.py::test_deploy" in result.stdout
        assert "test_charm.py::test_workload_version_is_set" in result.stdout
        assert "test_charm.py::test_workload " not in result.stdout
        # The cut test never runs, so no passing test dialed the workload.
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


def test_until_bare_name(k8s_2_configurable):
    # The cut is inclusive: the dialer runs, so its port is detected.
    result = run_jjx(k8s_2_configurable, "--until", "test_workload")
    try:
        assert result.returncode == 0, (
            f"jjx exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert "test_charm.py::test_workload " in result.stdout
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


def test_until_no_such_test(k8s_2_configurable):
    # The error lands before the placeholder charm, so nothing started.
    result = run_jjx(k8s_2_configurable, "--until", "test_missing")
    assert result.returncode == 2
    assert "Error: no such test in the collected selection: test_missing." in result.stderr
    assert not (k8s_2_configurable / ".jjx").exists()
    assert not (k8s_2_configurable / "placeholder.charm").exists()


def test_until_ambiguous_name(k8s_2_configurable):
    # A second module defines a test sharing the dialer's name.
    extra = k8s_2_configurable / "tests" / "integration" / "test_extra.py"
    extra.write_text("def test_workload():\n    pass\n")
    try:
        result = run_jjx(k8s_2_configurable, "--until", "test_workload")
        assert result.returncode == 2
        # The error lists both collected candidates.
        assert "Error: test_workload matches several tests:" in result.stderr
        assert "tests/integration/test_charm.py::test_workload" in result.stderr
        assert "tests/integration/test_extra.py::test_workload" in result.stderr
        assert not (k8s_2_configurable / ".jjx").exists()
    finally:
        # Safety net: remove the extra module even if an assertion failed.
        extra.unlink(missing_ok=True)


def test_until_implies_e(k8s_2_configurable):
    # The cut ends at the second dialer. The first dialer is a passing
    # dialer that is not the prefix's last item, so an active stop would
    # cut the run short; the implied -e runs the whole prefix.
    write_tests(k8s_2_configurable, PRISTINE + EXTRA_DIALER)
    result = run_jjx(k8s_2_configurable, "--until", "test_extra_dial")
    try:
        assert result.returncode == 0, (
            f"jjx exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        # Both dialers ran: the stop never activated.
        assert "test_charm.py::test_workload " in result.stdout
        assert "test_charm.py::test_extra_dial " in result.stdout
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


def test_until_case_with_colons_in_id(k8s_2_configurable):
    # The cut names a case whose ID contains "::", which must not read
    # as a full node ID.
    # The cut keeps only the named case, so the group's second case never
    # runs.
    write_tests(
        k8s_2_configurable,
        PRISTINE.replace("def test_workload(", PARAM_DIALER + "\n\n\ndef test_workload(", 1),
    )
    result = run_jjx(k8s_2_configurable, "--until", "test_param_dial[a::b]")
    try:
        assert result.returncode == 0, (
            f"jjx exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        # The named case ran, and the cut kept nothing after the group.
        assert "test_charm.py::test_param_dial[a::b] " in result.stdout
        assert "test_charm.py::test_param_dial[with space] " not in result.stdout
        assert "test_charm.py::test_workload " not in result.stdout
        # The named case dialed the workload, so its port is detected.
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


def test_until_bare_name_with_colons_in_case_ids(k8s_2_configurable):
    # The bare-name cut ends at the group's last case, whose ID contains
    # a space.
    # The same-name module check must not read the case's "::" as a module
    # boundary.
    write_tests(
        k8s_2_configurable,
        PRISTINE.replace("def test_workload(", PARAM_DIALER + "\n\n\ndef test_workload(", 1),
    )
    result = run_jjx(k8s_2_configurable, "--until", "test_param_dial")
    try:
        assert result.returncode == 0, (
            f"jjx exited with code {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        # The cut kept the whole group, and nothing after it.
        assert "test_charm.py::test_param_dial[a::b] " in result.stdout
        assert "test_charm.py::test_param_dial[with space] " in result.stdout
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


def test_until_case_qualified_same_case_in_two_modules(k8s_2_configurable):
    # Two modules define test_param_dial with the same case ID.
    # The case-qualified cut must refuse the ambiguous name rather than
    # silently pick the first module.
    write_tests(
        k8s_2_configurable,
        PRISTINE.replace("def test_workload(", PARAM_DIALER + "\n\n\ndef test_workload(", 1),
    )
    extra = k8s_2_configurable / "tests" / "integration" / "test_extra.py"
    extra.write_text(
        "import pathlib\n"
        "import urllib.request\n"
        "\n"
        "import jubilant\n"
        "import pytest\n"
        "\n"
        'APP_NAME = "fastapi-demo"\n'
        "\n"
        "\n"
        '@pytest.mark.parametrize("path", ["/version"], ids=["a::b"])\n'
        "def test_param_dial(charm: pathlib.Path, juju: jubilant.Juju, path: str):\n"
        '    """Dial the workload at the given path."""\n'
        '    unit_address = juju.status().apps[APP_NAME].units[f"{APP_NAME}/0"].address\n'
        '    urllib.request.urlopen(f"http://{unit_address}:8000{path}", timeout=2)\n'
    )
    try:
        result = run_jjx(k8s_2_configurable, "--until", "test_param_dial[a::b]")
        assert result.returncode == 2
        # The error lists both collected candidates.
        assert "Error: test_param_dial[a::b] matches several tests:" in result.stderr
        assert "tests/integration/test_charm.py::test_param_dial[a::b]" in result.stderr
        assert "tests/integration/test_extra.py::test_param_dial[a::b]" in result.stderr
        assert not (k8s_2_configurable / ".jjx").exists()
    finally:
        # Safety net: remove the extra module even if an assertion failed.
        extra.unlink(missing_ok=True)
