"""Scan integration tests for dialed port literals and read the JUnit report."""

from __future__ import annotations

import ast
import re
import xml.etree.ElementTree as ET
from pathlib import Path

# A port literal: ":<port>" bounded by a URL start. The host part may be
# empty, which is how the constant parts of an f-string join up
# (f"http://{ip}:8000" joins to "http://:8000").
_PORT_RE = re.compile(r"https?://[^:/\s]*:(\d{2,5})(?!\d)")
# A testcase with any of these children did not pass.
_NOT_PASSED_TAGS = frozenset({"failure", "error", "skipped"})


def scan_test_ports(charm_root: Path, test_dir: Path) -> dict[str, set[int]]:
    """Map each test_* function under test_dir to the port literals it dials.

    A literal is a ``:<port>`` inside a string constant or the constant parts
    of an f-string, bounded by a URL start (``http://`` or ``https://``).
    Only literals inside the test function's own body count: ports computed
    through helpers or runtime values are invisible by design. Keys are the
    node IDs pytest would collect: the path relative to the charm root, the
    class names when the test lives in nested classes, then the function
    name. A file pytest does not collect, such as a helper module, keys
    separately from a same-named collected test.
    """
    ports: dict[str, set[int]] = {}
    if not test_dir.is_dir():
        return ports
    for path in sorted(test_dir.rglob("*.py")):
        rel = path.relative_to(charm_root).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        _collect_ports(ports, rel, tree.body, ())
    return ports


def _collect_ports(
    ports: dict[str, set[int]],
    rel: str,
    body: list[ast.stmt],
    class_path: tuple[str, ...],
) -> None:
    for node in body:
        _collect_stmt_ports(ports, rel, node, class_path)


def _collect_stmt_ports(
    ports: dict[str, set[int]],
    rel: str,
    node: ast.stmt | ast.ExceptHandler | ast.match_case,
    class_path: tuple[str, ...],
) -> None:
    if isinstance(node, ast.ClassDef):
        _collect_ports(ports, rel, node.body, (*class_path, node.name))
    elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        _collect_function_ports(ports, rel, node, class_path)
    else:
        # Any other statement can nest statements: the bodies of If, Try,
        # With, For, and While, plus except handlers and match cases. Pytest
        # collects definitions under a module-level conditional, so the walk
        # descends through every statement looking for them. Functions and
        # classes are handled above, so the walk never enters a function
        # body. The collect gate drops keys pytest would not collect, so the
        # walk may see more than pytest does.
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.stmt | ast.ExceptHandler | ast.match_case):
                _collect_stmt_ports(ports, rel, child, class_path)


def _collect_function_ports(
    ports: dict[str, set[int]],
    rel: str,
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    class_path: tuple[str, ...],
) -> None:
    if not func.name.startswith("test_"):
        return
    found = _function_ports(func)
    if not found:
        return
    prefix = "::".join((rel, *class_path))
    ports.setdefault(f"{prefix}::{func.name}", set()).update(found)


def _function_ports(func: ast.FunctionDef | ast.AsyncFunctionDef) -> set[int]:
    ports: set[int] = set()
    for node in ast.walk(func):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            ports.update(int(port) for port in _PORT_RE.findall(node.value))
        elif isinstance(node, ast.JoinedStr):
            literal = "".join(
                part.value
                for part in node.values
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
            )
            ports.update(int(port) for port in _PORT_RE.findall(literal))
    return ports


def _passing_cases(report_path: Path) -> list[tuple[str, str]]:
    """Return the (classname, name) of passing testcases, in run order."""
    try:
        root = ET.parse(report_path).getroot()
    except (OSError, ET.ParseError):
        return []
    cases = []
    for case in root.iter("testcase"):
        if any(child.tag in _NOT_PASSED_TAGS for child in case):
            continue
        cases.append((case.get("classname", ""), case.get("name", "")))
    return cases


def _node_id_candidates(classname: str, name: str) -> list[str]:
    """Rejoin a JUnit testcase's classname and name into scanner-key candidates.

    The classname is the dotted module path plus any class names, and the
    scanner keys use the file path, so no single rejoin is right for every
    case. Every split of the dotted components between module and classes is
    a candidate, longest module path first.
    """
    parts = classname.split(".") if classname else []
    return [
        "::".join(["/".join(parts[:k]) + ".py", *parts[k:], name])
        for k in range(len(parts), 0, -1)
    ]


def detected_ports(charm_root: Path | None, report_path: Path | None) -> set[int]:
    """Return the ports dialed by the last passing test that dialed any literal.

    An empty set means no passing test dialed a detectable port literal, or an
    input is missing (no report to read, no charm root to scan); the caller
    prints the no-validated-port notice instead of a workload address.
    """
    if charm_root is None or report_path is None:
        return set()
    scanned = scan_test_ports(charm_root, charm_root / "tests" / "integration")
    if not scanned:
        return set()
    winner: set[int] = set()
    for classname, name in _passing_cases(report_path):
        base = name.split("[", 1)[0]
        for key in _node_id_candidates(classname, base):
            if key in scanned:
                winner = scanned[key]
                break
    return winner
