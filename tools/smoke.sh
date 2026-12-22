#!/usr/bin/env bash
# Build the wheel, install it the way the Action does, run the CLI, then
# unpack the sdist and run the test suite from it.
set -euo pipefail

uv build
uv run python tools/check_wheel.py
rm -rf .smoke
uv venv --quiet .smoke
export VIRTUAL_ENV=.smoke
uv pip install --quiet --require-hashes -r requirements.lock
uv pip install --quiet --no-deps dist/checkowners-*-py3-none-any.whl
unset VIRTUAL_ENV

smoke=.smoke/bin/python
"${smoke}" -c "import networkx"
"${smoke}" -m checkowners --version
"${smoke}" -m checkowners analyze --json > analyze.json
"${smoke}" -m checkowners drift --json > drift.json
"${smoke}" -m checkowners qualified-owners --all --json > qualified-owners.json
"${smoke}" -m checkowners topology --json > topology.json
"${smoke}" -m checkowners risk --json > risk.json
uv run python tools/check_json_contract.py \
  analyze=analyze.json \
  drift=drift.json \
  qualified-owners=qualified-owners.json \
  topology=topology.json \
  risk=risk.json

# Exercise the sdist the way distribution packagers do.
shopt -s nullglob
sdists=(dist/checkowners-*.tar.gz)
test "${#sdists[@]}" -eq 1
rm -rf .sdist-test
mkdir .sdist-test
tar -xzf "${sdists[0]}" -C .sdist-test
sdist_src=(.sdist-test/checkowners-*)
test "${#sdist_src[@]}" -eq 1
uv venv --quiet .sdist-test/venv
export VIRTUAL_ENV="${PWD}/.sdist-test/venv"
uv pip install --quiet "${sdist_src[0]}[graph]" "pytest>=7" "hypothesis>=6.100,<7" "jsonschema>=4.18"
unset VIRTUAL_ENV
venv="${PWD}/.sdist-test/venv/bin/python"
( cd "${sdist_src[0]}" && "${venv}" -m pytest -q )
