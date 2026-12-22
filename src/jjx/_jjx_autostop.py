"""pytest plugin that stops the run after the first passing dialer test.

jjx loads this module with -p when autostop is active. It imports nothing
of jjx: the stop set arrives in JJX_STOP_KEYS as a comma-separated list of
scanner keys (node IDs with the parametrize case stripped), so the module
also loads when jjx is not importable in the charm's integration environment
(tool installs). When the stop lands, the plugin writes the stopped node ID
to the file named by JJX_STOP_SENTINEL, so jjx can tell the user that not
all tests ran.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

_STOP_KEYS = frozenset(name for name in os.environ.get("JJX_STOP_KEYS", "").split(",") if name)
_SENTINEL_PATH = os.environ.get("JJX_STOP_SENTINEL")
_session: Any = None
_stopped = False


def pytest_sessionstart(session: Any) -> None:
    global _session
    _session = session


def pytest_runtest_logreport(report: Any) -> None:
    global _stopped
    if _stopped or _session is None or report.when != "call" or not report.passed:
        return
    # The scanner key: the node ID with the parametrize case stripped. A
    # case may itself contain "::", so strip at the first "[" only.
    key = report.nodeid.split("[", 1)[0]
    if key not in _STOP_KEYS:
        return
    if report.nodeid == _session.items[-1].nodeid:
        # The final collected item: stopping would change nothing beyond
        # pytest's Interrupted banner.
        return
    _session.shouldstop = "a port has been validated"
    _stopped = True
    if _SENTINEL_PATH:
        Path(_SENTINEL_PATH).write_text(report.nodeid, encoding="utf-8")


def pytest_sessionfinish(session: Any, exitstatus: Any) -> None:
    if _stopped:
        # pytest's exit code for a stopped session is 2 (interrupted); a clean
        # stop is a success, and earlier failures stay visible as 1.
        session.exitstatus = 1 if session.testsfailed else 0
