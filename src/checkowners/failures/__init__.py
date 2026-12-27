"""Historical failure expertise routing."""

from __future__ import annotations

import subprocess
from datetime import datetime
from pathlib import Path

from checkowners.config import Config
from checkowners.failures.index import load_or_build_index
from checkowners.failures.match import (
    current_language_status,
    historical_payload,
    match_episodes,
    recommend_from_matches,
    render_historical,
)
from checkowners.failures.mine import current_change_edits, fingerprint_diff
from checkowners.failures.models import HistoricalFailuresReport, IndexStatus
from checkowners.models import OwnershipMap

__all__ = [
    "HistoricalFailuresReport",
    "historical_payload",
    "recommend_historical_reviewers",
    "render_historical",
]


def recommend_historical_reviewers(
    repo_root: Path,
    config: Config,
    paths: tuple[str, ...],
    *,
    base: str,
    head: str,
    cutoff: str,
    as_of: datetime,
    existing: tuple[str, ...] = (),
    pr_author: str = "",
    ownership: OwnershipMap | None = None,
    write_index: bool = True,
    review_counts: dict[str, int] | None = None,
) -> HistoricalFailuresReport:
    """Return historical matches and additional reviewers for the current change."""
    try:
        edits = current_change_edits(repo_root, base, head, paths)
        fingerprint = fingerprint_diff(edits)
        language_status = current_language_status(paths, fingerprint)
        episodes, error = load_or_build_index(
            repo_root,
            config,
            cutoff,
            as_of,
            write=write_index,
        )
    except (OSError, ValueError, subprocess.CalledProcessError):
        return HistoricalFailuresReport("index_failed", (), (), cutoff)
    if error == "insufficient_history":
        return HistoricalFailuresReport("insufficient_history", (), (), cutoff)
    if error:
        return HistoricalFailuresReport(
            "index_failed",
            (),
            (),
            cutoff,
            ("history could not be indexed",),
        )
    if not episodes:
        status: IndexStatus = "insufficient_history" if not paths else "no_matches"
        if language_status == "unsupported_language":
            status = "unsupported_language"
        return HistoricalFailuresReport(status, (), (), cutoff)
    if language_status == "unsupported_language":
        return HistoricalFailuresReport("unsupported_language", (), (), cutoff)
    matches = match_episodes(repo_root, base, head, paths, episodes, config)
    if not matches:
        return HistoricalFailuresReport("no_matches", (), (), cutoff)
    reviewers = recommend_from_matches(
        matches,
        config,
        existing=existing,
        pr_author=pr_author,
        ownership=ownership,
        review_counts=review_counts,
    )
    return HistoricalFailuresReport("ok", matches, reviewers, cutoff)
