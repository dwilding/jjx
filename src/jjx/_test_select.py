"""Prefix test selection: the ``--until`` option.

A collect pass lists the tests pytest would run. Every run does the pass:
the listing gates the port scan, so only tests that will run publish their
dialed ports. ``--until`` additionally slices the listing at the named
test, and the sliced node IDs replace the built-in positional in the real
run's args.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from . import _engine


def collect_tests(charm_root: Path, pytest_args: list[str], env_args: list[str]) -> list[str]:
    """Return the node IDs pytest collects, in collection order.

    The collect pass runs on the assembled args before jjx appends its JUnit
    report, because ``--collect-only`` would write an empty report. An empty
    suite collects nothing and exits 5; the real run reports that, so the
    pass reads it as an empty listing.
    """
    cmd = [
        "uv",
        "run",
        *env_args,
        "--group",
        "integration",
        "pytest",
        *pytest_args,
        "--collect-only",
        # Pinned last so it overrides any -v in the args or the charm's
        # addopts: the parser reads the flat listing, and the tree format
        # pytest prints at higher verbosity carries no node IDs.
        "--verbosity=-1",
        # Pinned so the listing's node IDs are relative to the charm
        # root: without it, a charm without pytest config of its own
        # inherits the nearest configfile's rootdir, and the paths in the
        # listing do not match the scanner's keys.
        f"--rootdir={charm_root}",
    ]
    # VIRTUAL_ENV points at the launcher's venv when jjx runs via uv or uvx;
    # inherited, uv would resolve the wrong project (see jjx_cli's env).
    env = os.environ.copy()
    env.pop("VIRTUAL_ENV", None)
    result = subprocess.run(
        cmd, cwd=charm_root, env=env, capture_output=True, text=True, check=False
    )
    if result.returncode not in (0, 5):
        # A collection error is pytest's to report; surface it verbatim.
        sys.stdout.write(result.stdout)
        sys.stderr.write(result.stderr)
        raise _engine.CliError("", exit_code=result.returncode)
    return _parse_listing(result.stdout)


def _parse_listing(stdout: str) -> list[str]:
    """Return the node IDs from a quiet collect-only listing.

    The listing is one node ID per line, ending in a warnings summary and a
    ``N tests collected`` line. Everything from the first ``=`` rule line on
    is not a node ID.
    """
    ids: list[str] = []
    for line in stdout.splitlines():
        if line.startswith("="):
            break
        line = line.strip()
        if "::" not in line:
            continue
        path, _, name = line.partition("::")
        if path and name:
            ids.append(line)
    return ids


def _bare_name(node_id: str) -> str:
    """Return the function name of a node ID, with the parametrize case stripped."""
    return node_id.split("[", 1)[0].rsplit("::", 1)[-1]


def _match(value: str, node_ids: list[str]) -> int:
    """Return the index of the cut test in node_ids.

    A full node ID matches exactly. A bare name with a parametrize case
    (``test_x[a]``) matches that case. A bare name matches by function
    name and cuts after the group's last case; several functions sharing
    the name is an error.
    """
    # A parametrize case may itself contain "::", which does not make the
    # value a full node ID: check only the part before the case.
    if "::" in value.split("[", 1)[0]:
        try:
            return node_ids.index(value)
        except ValueError:
            raise _engine.CliError(
                f"Error: no such test in the collected selection: {value}.", exit_code=2
            ) from None
    if "[" in value:
        # endswith, not rsplit: the case itself may contain "::".
        matches = [i for i, node_id in enumerate(node_ids) if node_id.endswith("::" + value)]
        if not matches:
            raise _engine.CliError(
                f"Error: no such test in the collected selection: {value}.", exit_code=2
            )
        # The same case in several modules is as ambiguous as the same
        # bare name: the cut must not silently pick the first module.
        modules = {node_ids[i].split("[", 1)[0].rsplit("::", 1)[0] for i in matches}
        if len(modules) > 1:
            candidates = ", ".join(node_ids[i] for i in matches)
            raise _engine.CliError(
                f"Error: {value} matches several tests: {candidates}.", exit_code=2
            )
        return matches[0]
    matches = [i for i, node_id in enumerate(node_ids) if _bare_name(node_id) == value]
    if not matches:
        raise _engine.CliError(
            f"Error: no such test in the collected selection: {value}.", exit_code=2
        )
    # Parametrize cases of one function are one match, cutting at the
    # group's last case; the same name in another module is ambiguous.
    modules = {node_ids[i].split("[", 1)[0].rsplit("::", 1)[0] for i in matches}
    if len(modules) > 1:
        candidates = ", ".join(node_ids[i] for i in matches)
        raise _engine.CliError(f"Error: {value} matches several tests: {candidates}.", exit_code=2)
    return matches[-1]


def prefix_ids(value: str, node_ids: list[str]) -> list[str]:
    """Return the collected node IDs up to and including the named test."""
    cut = _match(value, node_ids)
    return node_ids[: cut + 1]


def rewrite_args(pytest_args: list[str], prefix: list[str]) -> list[str]:
    """Replace the built-in positional test target with the sliced node IDs.

    The directory positional must go: pytest unions a directory with listed
    node IDs, which would run the cut tail anyway. The sliced IDs come only
    from the collect pass; pytest silently drops a listed ID that collects
    nothing, so a recomputed or user-supplied ID would risk a silent empty
    run.
    """
    rewritten = list(pytest_args)
    for i, arg in enumerate(rewritten):
        if not arg.startswith("-"):
            rewritten[i : i + 1] = prefix
            break
    return rewritten


def collected_names(node_ids: list[str]) -> set[str]:
    """Return the scanner keys of the collected node IDs.

    A scanner key is the node ID with the parametrize case stripped. The
    collect pass pins the rootdir to the charm root, so the paths in the
    listing match the scanner's keys.
    """
    return {node_id.split("[", 1)[0] for node_id in node_ids}
