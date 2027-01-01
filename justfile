set ignore-comments

[private]
default:
  @just --summary --unsorted

format:
  uv run ruff check --fix
  uv run ruff format

lint:
  uv run ruff check
  uv run ruff format --diff
  uv run ty check

unit:
  uv run pytest -vv tests/unit

functional:
  uv run pytest -vv tests/functional

functional-docker:
  JJX_TEST_RUNTIME=docker uv run pytest -vv tests/functional

functional-podman:
  JJX_TEST_RUNTIME=podman uv run pytest -vv tests/functional

golden:
  uv run pytest -vv tests/functional/test_golden_charms.py

golden-docker:
  JJX_TEST_RUNTIME=docker uv run pytest -vv tests/functional/test_golden_charms.py

golden-podman:
  JJX_TEST_RUNTIME=podman uv run pytest -vv tests/functional/test_golden_charms.py

[private]
command-ref:
  #!/bin/bash
  set -euo pipefail
  diff <(uv run --script .scripts/extract_command_ref.py) <(uv run jjx help)
