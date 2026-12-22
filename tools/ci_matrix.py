"""Write the CI test matrix for the current event to GITHUB_OUTPUT.

Reads GITHUB_EVENT_NAME and, for schedule events, GITHUB_EVENT_SCHEDULE.
A pull request gets one cell per Python on Ubuntu plus the newest Python on
macOS and Windows. Nightly and push keep that OS shape and add the two pinned
Git versions. The weekly schedule and a manual run expand to every OS for
every Python plus the pinned Git versions.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

PYTHONS = ("3.11", "3.12", "3.13", "3.14", "3.15")
SYSTEMS = ("ubuntu-latest", "macos-latest", "windows-latest")
PINNED_GIT = ("2.23.0", "2.39.3")
NEWEST = PYTHONS[-1]
NIGHTLY_CRON = "17 7 * * *"
WEEKLY_CRON = "47 8 * * 0"


def _cell(system: str, python: str, git: str = "latest") -> dict[str, str]:
    return {"os": system, "python-version": python, "git-version": git}


def _ubuntu_all() -> list[dict[str, str]]:
    return [_cell("ubuntu-latest", python) for python in PYTHONS]


def _newest_macos_windows() -> list[dict[str, str]]:
    return [_cell(system, NEWEST) for system in SYSTEMS[1:]]


def _pinned_git() -> list[dict[str, str]]:
    return [_cell("ubuntu-latest", NEWEST, git) for git in PINNED_GIT]


def _full_grid() -> list[dict[str, str]]:
    return [
        *(_cell(system, python) for system in SYSTEMS for python in PYTHONS),
        *_pinned_git(),
    ]


def cells(event: str, schedule: str = "") -> list[dict[str, str]]:
    """Return the matrix cells for `event` and optional cron `schedule`."""
    if event == "pull_request":
        return [*_ubuntu_all(), *_newest_macos_windows()]
    if event == "workflow_dispatch" or (event == "schedule" and schedule == WEEKLY_CRON):
        return _full_grid()
    return [*_ubuntu_all(), *_newest_macos_windows(), *_pinned_git()]


def main() -> int:
    """Write `matrix=<json>` to GITHUB_OUTPUT. Return the exit code."""
    output = os.environ.get("GITHUB_OUTPUT")
    if not output:
        print("::error::GITHUB_OUTPUT is required", file=sys.stderr)
        return 1
    payload = json.dumps(
        {
            "include": cells(
                os.environ.get("GITHUB_EVENT_NAME", ""),
                os.environ.get("GITHUB_EVENT_SCHEDULE", ""),
            )
        }
    )
    with Path(output).open("a", encoding="utf-8") as handle:
        handle.write(f"matrix={payload}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
