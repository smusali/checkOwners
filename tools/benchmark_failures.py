"""Replay labeled historical cases for the failure-matching path."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from checkowners.change import changed_paths, merge_base
from checkowners.config import Config, HistoricalFailuresConfig, load_config
from checkowners.failures import recommend_historical_reviewers
from checkowners.git import resolve_as_of, work_tree_root
from checkowners.storage import failures_index_path, file_size


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Replay labeled historical failure cases against one checkout.",
    )
    parser.add_argument("cases", type=Path, help="JSONL file of labeled cases.")
    parser.add_argument(
        "--repo",
        type=Path,
        default=Path.cwd(),
        help="Repository root. Default is the current directory.",
    )
    args = parser.parse_args()
    repo_root = work_tree_root(args.repo)
    config = load_config(repo_root)
    enabled = Config(
        historical_failures=HistoricalFailuresConfig(
            enabled=True,
            lookback_days=config.historical_failures.lookback_days,
            max_matches_per_change=config.historical_failures.max_matches_per_change,
            matching=config.historical_failures.matching,
            evidence=config.historical_failures.evidence,
            recommendations=config.historical_failures.recommendations,
        )
    )
    rows = _load_cases(args.cases)
    matched = 0
    retrieved_tests = 0
    labeled = 0
    started = time.perf_counter()
    for row in rows:
        spec = row["spec"]
        expected = row.get("expected_handle", "")
        paths = changed_paths(repo_root, spec, exclude=enabled.paths.exclude)
        base = merge_base(repo_root, spec)
        report = recommend_historical_reviewers(
            repo_root,
            enabled,
            paths,
            base=base,
            head="HEAD",
            cutoff=base,
            as_of=resolve_as_of(None, repo_root),
            write_index=True,
        )
        handles = {item.handle for item in report.additional_reviewers}
        if expected:
            labeled += 1
            if expected in handles:
                matched += 1
        if report.matches and report.matches[0].tests:
            retrieved_tests += 1
        print(
            json.dumps(
                {
                    "spec": spec,
                    "status": report.status,
                    "handles": sorted(handles),
                    "expected_handle": expected,
                    "tests": list(report.matches[0].tests) if report.matches else [],
                },
                sort_keys=True,
            )
        )
    elapsed = time.perf_counter() - started
    index = failures_index_path(repo_root)
    summary = {
        "cases": len(rows),
        "labeled": labeled,
        "matched_expected": matched,
        "precision": (matched / labeled) if labeled else None,
        "test_retrieval": retrieved_tests,
        "runtime_seconds": round(elapsed, 4),
        "index_bytes": file_size(index) if index.is_file() else 0,
        "note": "OSS precision is unmeasured until this harness is run on labeled clones.",
    }
    print(json.dumps(summary, sort_keys=True))
    return 0


def _load_cases(path: Path) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        loaded: object = json.loads(line)
        if not isinstance(loaded, dict):
            msg = "each JSONL row must be an object"
            raise ValueError(msg)
        spec = loaded.get("spec")
        if not isinstance(spec, str) or not spec:
            msg = "each case needs a spec"
            raise ValueError(msg)
        expected = loaded.get("expected_handle", "")
        rows.append(
            {
                "spec": spec,
                "expected_handle": expected if isinstance(expected, str) else "",
            }
        )
    return rows


if __name__ == "__main__":
    raise SystemExit(main())
