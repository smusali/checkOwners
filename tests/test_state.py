"""Tests for checkowners.state module."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import (
    UTC,
    datetime,
)
from pathlib import Path

import pytest

from checkowners.config import (
    Config,
    ScoringConfig,
)
from checkowners.models import (
    AnalysisGap,
    BusFactor,
    OwnerEntry,
    OwnershipMap,
    PathOwnership,
    TeamCluster,
)
from checkowners.state import (
    BlameLines,
    HistoryBaseline,
    _history_payload,
    _parse_blame_map,
    _parse_count_map,
    _parse_history,
    _parse_moves,
    _parse_path_lists,
    _parse_string_set,
    load_hysteresis,
    load_ownership,
    read_handle_cache,
    read_history_baseline,
    read_state,
    reusable_ownership,
    write_state,
)
from checkowners.storage import (
    cache_directory,
    config_hash,
    repository_identity,
)
from tests.conftest import (
    NOW,
    git_commit,
    init_git_repo,
    readable_state,
    stored_ownership,
    write_raw_state,
)


def _json_map(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    return {key: item for key, item in value.items() if isinstance(key, str)}


def test_read_state_missing_returns_none(repo: Path) -> None:
    assert read_state(repo) is None


def test_read_state_invalid_json_returns_none(repo: Path) -> None:
    write_raw_state(repo, "not json")
    assert read_state(repo) is None


def test_read_state_from_another_version_returns_none(repo: Path) -> None:
    write_raw_state(repo, {"package_version": "0.0.0", "repo": str(repo.resolve())})
    assert read_state(repo) is None
    write_raw_state(repo, {"repo": str(repo.resolve())})
    assert read_state(repo) is None


def test_read_state_non_dict_returns_none(repo: Path) -> None:
    write_raw_state(repo, ["not", "a", "dict"])
    assert read_state(repo) is None


def test_read_state_repo_mismatch_returns_none(repo: Path) -> None:
    """State whose repo_id does not match this checkout is rejected."""
    write_raw_state(
        repo,
        readable_state(
            {
                "repo": str(repo.resolve()),
                "repo_id": "origin:example.com/other",
            }
        ),
    )
    assert read_state(repo) is None
    write_raw_state(
        repo,
        readable_state(
            {
                "repo": "/somewhere/else",
                "repo_id": repository_identity(repo),
                "inferred": {},
                "last_analyzed": NOW.isoformat(),
            }
        ),
    )
    loaded = read_state(repo)
    assert loaded is not None
    assert loaded["repo"] == "/somewhere/else"


def test_write_and_read_roundtrip(repo: Path) -> None:
    ownership = stored_ownership()
    topology = (
        TeamCluster(
            name="backend",
            members=("@alice", "@bob"),
            primary_paths=("src/api/",),
            declared=True,
        ),
    )
    bus_factor = (
        BusFactor(
            path="src/auth.py",
            qualified_owner_count=1,
            contributors_above_threshold=("@alice",),
            recommended_backups=("@bob",),
        ),
    )
    target = write_state(
        repo,
        ownership,
        topology=topology,
        bus_factor_summary=bus_factor,
        drift_detected=True,
    )
    assert target.exists()
    data = read_state(repo)
    assert data is not None
    assert data["repo"] == str(repo.resolve())
    assert data["drift_detected"] is True
    clusters = _json_map(data["topology"])["clusters"]
    assert isinstance(clusters, list)
    assert _json_map(clusters[0])["name"] == "backend"
    summary = _json_map(data["bus_factor_summary"])
    assert summary["critical_paths"] == ["src/auth.py"]
    distribution = _json_map(summary["distribution"])
    assert distribution["critical_path_risk"] == 1.0
    assert distribution["criticality_incomplete"] is True
    assert summary["qualified_owner_count_cap"] == 3
    assert data["analysis_ref"] == "deadbeef"
    assert data["reviews_sampled"] == 0
    assert data["reviews_window_days"] == 0
    assert data["analysis_completeness"] == {
        "ignore_revs_applied": False,
        "ignore_revs_file": "",
        "mailmap_applied": False,
        "mailmap_file": "",
        "excluded_gitattributes": 0,
        "excluded_static": 0,
        "merge_strategy": "rebase",
        "co_author_count": 0,
        "score": None,
        "gaps": [],
    }
    assert data["drift_reported_severity"] is None
    assert data["drift_pending_severity"] is None
    assert data["drift_pending_streak"] == 0
    inferred = _json_map(data["inferred"])
    assert "src/auth.py" in inferred
    path = _json_map(inferred["src/auth.py"])
    assert path["qualified_owner_count"] == 1
    assert path["qualified_owner_count_cap"] == 3


def test_load_ownership_keeps_a_numeric_score_and_known_gaps(repo: Path) -> None:
    write_state(repo, stored_ownership())
    data = read_state(repo)
    assert data is not None
    completeness = data["analysis_completeness"]
    assert isinstance(completeness, dict)
    completeness["score"] = 1
    completeness["gaps"] = [
        "skip",
        {"code": 1, "reason": "nope"},
        {"code": "missing_mailmap", "reason": 2},
        {"code": "not-a-gap", "reason": "nope"},
        {"code": "missing_mailmap", "reason": "Missing .mailmap."},
    ]
    write_raw_state(repo, data)
    loaded = load_ownership(repo)
    assert loaded is not None
    assert loaded.analysis_completeness.score == 1.0
    assert loaded.analysis_completeness.gaps == (
        AnalysisGap("missing_mailmap", "Missing .mailmap."),
    )

    completeness["score"] = 0.25
    completeness["gaps"] = "nope"
    write_raw_state(repo, data)
    reloaded = load_ownership(repo)
    assert reloaded is not None
    assert reloaded.analysis_completeness.score == 0.25
    assert reloaded.analysis_completeness.gaps == ()

    completeness["score"] = True
    write_raw_state(repo, data)
    flagged = load_ownership(repo)
    assert flagged is not None
    assert flagged.analysis_completeness.score is None

    completeness["score"] = "nope"
    write_raw_state(repo, data)
    dropped = load_ownership(repo)
    assert dropped is not None
    assert dropped.analysis_completeness.score is None

    completeness["merge_strategy"] = "fast-forward"
    completeness["co_author_count"] = True
    write_raw_state(repo, data)
    invalid_history = load_ownership(repo)
    assert invalid_history is not None
    assert invalid_history.analysis_completeness.merge_strategy == "rebase"
    assert invalid_history.analysis_completeness.co_author_count == 0

    completeness["merge_strategy"] = 1
    completeness["co_author_count"] = -3
    write_raw_state(repo, data)
    negative_count = load_ownership(repo)
    assert negative_count is not None
    assert negative_count.analysis_completeness.merge_strategy == "rebase"
    assert negative_count.analysis_completeness.co_author_count == 0

    completeness["merge_strategy"] = "squash"
    completeness["co_author_count"] = "4"
    write_raw_state(repo, data)
    text_count = load_ownership(repo)
    assert text_count is not None
    assert text_count.analysis_completeness.merge_strategy == "squash"
    assert text_count.analysis_completeness.co_author_count == 0

    completeness["co_author_count"] = 4
    write_raw_state(repo, data)
    counted = load_ownership(repo)
    assert counted is not None
    assert counted.analysis_completeness.co_author_count == 4


def test_load_ownership_roundtrip(repo: Path) -> None:
    original = stored_ownership()
    write_state(repo, original)
    loaded = load_ownership(repo)
    assert loaded is not None
    assert set(loaded.paths) == set(original.paths)
    loaded_owner = loaded.paths["src/auth.py"].owners[0]
    assert loaded_owner.handle == "@alice"
    assert loaded_owner.ownership_score == pytest.approx(0.85)
    assert loaded_owner.confidence == pytest.approx(0.85)
    assert loaded_owner.evidence_quality == pytest.approx(1.0)
    assert loaded_owner.commits == 12
    assert loaded_owner.last_commit == NOW
    assert loaded_owner.score_breakdown is not None
    assert loaded_owner.score_breakdown.recency.score == pytest.approx(0.9)
    assert loaded_owner.score_breakdown.recency.available is True
    assert loaded_owner.freshness is not None
    assert loaded_owner.freshness.status == "stable"
    assert loaded_owner.freshness.active_expertise == pytest.approx(0.9)
    assert loaded_owner.freshness.half_life_days == pytest.approx(400.0)
    candidates = loaded.paths["src/auth.py"].candidates
    assert [entry.handle for entry in candidates] == ["@alice", "@carol"]
    assert candidates[1].ownership_score == pytest.approx(0.2)
    decay = loaded.paths["src/auth.py"].decay_warnings[0]
    assert decay.handle == "@bob"
    assert decay.days_since_last_commit == 200
    assert decay.status == "inactive"
    assert loaded.analysis_ref == "deadbeef"
    assert loaded.analysis_completeness.ignore_revs_applied is False
    assert loaded.analysis_completeness.ignore_revs_file == ""
    assert loaded.analysis_completeness.mailmap_applied is False
    assert loaded.analysis_completeness.mailmap_file == ""
    assert loaded.analysis_completeness.excluded_gitattributes == 0
    assert loaded.analysis_completeness.excluded_static == 0
    assert loaded.analysis_completeness.merge_strategy == "rebase"
    assert loaded.analysis_completeness.co_author_count == 0


def test_load_ownership_missing_returns_none(repo: Path) -> None:
    assert load_ownership(repo) is None


def test_load_ownership_invalid_returns_none(repo: Path) -> None:
    write_raw_state(
        repo,
        readable_state(
            {
                "repo": str(repo.resolve()),
                "inferred": "not a dict",
            }
        ),
    )
    assert load_ownership(repo) is None


def test_write_state_owner_without_breakdown(repo: Path) -> None:
    owner = OwnerEntry(handle="@x", ownership_score=0.2, last_commit=None, commits=1)
    write_state(
        repo,
        OwnershipMap(
            paths={"a.py": PathOwnership(owners=(owner,), qualified_owner_count=1)},
            last_analyzed=NOW,
        ),
    )
    loaded = load_ownership(repo)
    assert loaded is not None
    entry = loaded.paths["a.py"].owners[0]
    assert entry.last_commit is None
    assert entry.score_breakdown is None
    raw = read_state(repo)
    assert raw is not None
    owners = _json_map(_json_map(raw["inferred"])["a.py"])["owners"]
    assert isinstance(owners, list)
    serialized = _json_map(owners[0])
    assert serialized["last_commit"] is None
    assert serialized["ownership_score"] == 0.2
    assert "signals" not in serialized


def test_path_activity_roundtrip_rejects_bools(repo: Path) -> None:
    owner = OwnerEntry(handle="@x", ownership_score=0.4, last_commit=NOW, commits=2)
    write_state(
        repo,
        OwnershipMap(
            paths={
                "a.py": PathOwnership(
                    owners=(owner,),
                    qualified_owner_count=1,
                    change_events=4,
                    cadence_days=2.5,
                    cochange_degree=0.25,
                )
            },
            last_analyzed=NOW,
        ),
    )
    loaded = load_ownership(repo)
    assert loaded is not None
    stored = loaded.paths["a.py"]
    assert stored.change_events == 4
    assert stored.cadence_days == pytest.approx(2.5)
    assert stored.cochange_degree == pytest.approx(0.25)
    raw = read_state(repo)
    assert raw is not None
    path = _json_map(_json_map(raw["inferred"])["a.py"])
    path["change_events"] = True
    path["cadence_days"] = True
    inferred = _json_map(raw["inferred"])
    inferred["a.py"] = path
    raw["inferred"] = inferred
    write_raw_state(repo, raw)
    reloaded = load_ownership(repo)
    assert reloaded is not None
    assert reloaded.paths["a.py"].change_events is None
    assert reloaded.paths["a.py"].cadence_days is None


def test_write_state_creates_parent_dirs(
    tmp_path: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nested = tmp_path / "nested" / "dir"
    monkeypatch.setenv("CHECKOWNERS_STATE_DIR", str(nested))
    target = write_state(repo, stored_ownership())
    assert target.exists()
    assert target.is_relative_to(nested)
    monkeypatch.delenv("CHECKOWNERS_STATE_DIR")
    assert cache_directory() == Path.home() / ".checkowners"
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CHECKOWNERS_STATE_DIR", "~/checkowners-state")
    assert cache_directory() == home / "checkowners-state"


def test_bus_factor_summary_empty(repo: Path) -> None:
    ownership = stored_ownership()
    target = write_state(repo, ownership)
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["bus_factor_summary"]["critical_paths"] == []
    assert data["bus_factor_summary"]["distribution"]["knowledge_at_risk"] == 0.0
    assert data["bus_factor_summary"]["distribution"]["criticality_incomplete"] is True


def _stored(**overrides: object) -> dict[str, object]:
    """Return a well-formed stored state, with `overrides` merged into one path."""
    owner: dict[str, object] = {
        "handle": "@alice",
        "ownership_score": 1,
        "evidence_quality": 1,
        "commits": 2,
        "last_commit": NOW.isoformat(),
        "signals": {
            "recency": {"available": True, "score": 1.0},
            "frequency": {"available": True},
            "blame": {"available": False},
            "review": {"available": False},
        },
    }
    path: dict[str, object] = {
        "owners": [owner],
        "qualified_owner_count": 1,
        "decay_warnings": [],
    }
    path.update(overrides)
    return {
        "repo": "/repo",
        "inferred": {"p.py": path},
        "last_analyzed": NOW.isoformat(),
        "analysis_ref": "a" * 40,
    }


def test_load_ownership_skips_invalid_owner_fields(repo: Path) -> None:
    owners = [
        {"handle": "@bool-score", "ownership_score": True, "commits": 1},
        {"handle": "@bad-score", "ownership_score": "high", "commits": 1},
        {"handle": "@bool-quality", "ownership_score": 0.4, "evidence_quality": True, "commits": 1},
        {"handle": "@bad-quality", "ownership_score": 0.4, "evidence_quality": "low", "commits": 1},
        {"handle": "@bad-commits", "ownership_score": 0.4, "commits": 1.5},
        {"handle": 12, "ownership_score": 0.4, "commits": 1},
        "not-an-object",
        {
            "handle": "@ok",
            "ownership_score": 0.4,
            "commits": 2,
            "last_commit": None,
        },
    ]
    write_raw_state(
        repo,
        readable_state(
            {
                "repo": str(repo.resolve()),
                "inferred": {
                    "p.py": {
                        "owners": owners,
                        "qualified_owner_count": 1,
                        "decay_warnings": [],
                    }
                },
                "last_analyzed": NOW.isoformat(),
            }
        ),
    )
    loaded = load_ownership(repo)
    assert loaded is not None
    assert [o.handle for o in loaded.paths["p.py"].owners] == ["@ok"]
    assert loaded.paths["p.py"].owners[0].last_commit is None
    assert loaded.paths["p.py"].scored_owners == loaded.paths["p.py"].owners
    write_raw_state(
        repo,
        readable_state(
            {
                "repo": str(repo.resolve()),
                "inferred": {
                    "p.py": {
                        "owners": owners,
                        "scored_owners": "nope",
                        "qualified_owner_count": 1,
                        "decay_warnings": [],
                    }
                },
                "last_analyzed": NOW.isoformat(),
            }
        ),
    )
    reloaded = load_ownership(repo)
    assert reloaded is not None
    assert reloaded.paths["p.py"].scored_owners == ()


def test_load_ownership_skips_malformed_path(repo: Path) -> None:
    payload = {
        "repo": str(repo.resolve()),
        "inferred": {
            "src/good.py": {
                "owners": [
                    {
                        "handle": "@alice",
                        "confidence": 0.5,
                        "last_commit": NOW.isoformat(),
                        "commits": 3,
                    }
                ],
                "qualified_owner_count": 1,
                "qualified_owner_count_cap": 3,
                "decay_warnings": [],
            },
            "src/bad.py": "garbage",
        },
        "last_analyzed": NOW.isoformat(),
        "drift_detected": False,
    }
    write_raw_state(repo, readable_state(payload))
    loaded = load_ownership(repo)
    assert loaded is not None
    assert set(loaded.paths) == {"src/good.py"}


def _owner_with(**overrides: object) -> dict[str, object]:
    stored = _stored()
    inferred = stored["inferred"]
    assert isinstance(inferred, dict)
    path = inferred["p.py"]
    assert isinstance(path, dict)
    owners = path["owners"]
    assert isinstance(owners, list)
    first = owners[0]
    assert isinstance(first, dict)
    first.update(overrides)
    return stored


def test_a_well_formed_state_loads_every_field(repo: Path) -> None:
    write_raw_state(repo, readable_state(_stored()))
    loaded = load_ownership(repo)
    assert loaded is not None
    entry = loaded.paths["p.py"].owners[0]
    assert entry.ownership_score == pytest.approx(1.0)
    assert entry.score_breakdown is not None
    assert entry.score_breakdown.frequency.available is True
    assert entry.score_breakdown.frequency.score == 0.0
    assert "score" not in entry.score_breakdown.review.as_payload()


@pytest.mark.parametrize(
    "signals",
    [{"blame": "nope"}, {"frequency": {"available": "yes"}}],
    ids=["non-mapping-signal", "non-boolean-availability"],
)
def test_a_malformed_signal_block_drops_the_breakdown(
    repo: Path,
    signals: dict[str, object],
) -> None:
    write_raw_state(repo, readable_state(_owner_with(signals=signals)))
    loaded = load_ownership(repo)
    assert loaded is not None
    assert loaded.paths["p.py"].owners[0].score_breakdown is None


@pytest.mark.parametrize("stamp", ["not-a-date", 123], ids=["unparseable", "non-string"])
def test_a_malformed_owner_timestamp_is_dropped(repo: Path, stamp: object) -> None:
    write_raw_state(repo, readable_state(_owner_with(last_commit=stamp)))
    loaded = load_ownership(repo)
    assert loaded is not None
    assert loaded.paths["p.py"].owners[0].last_commit is None


@pytest.mark.parametrize(
    ("overrides", "expected_paths"),
    [
        ({"owners": "not-a-list"}, set()),
        ({"decay_warnings": "not-a-list"}, {"p.py"}),
    ],
    ids=["non-list-owners", "non-list-warnings"],
)
def test_a_malformed_path_entry_is_skipped_or_emptied(
    repo: Path,
    overrides: dict[str, object],
    expected_paths: set[str],
) -> None:
    write_raw_state(repo, readable_state(_stored(**overrides)))
    loaded = load_ownership(repo)
    assert loaded is not None
    assert set(loaded.paths) == expected_paths
    for path in loaded.paths.values():
        assert path.decay_warnings == ()


def test_a_boolean_owner_count_falls_back_to_zero(repo: Path) -> None:
    write_raw_state(repo, readable_state(_stored(qualified_owner_count=True)))
    loaded = load_ownership(repo)
    assert loaded is not None
    assert loaded.paths["p.py"].qualified_owner_count == 0


def test_a_malformed_decay_warning_is_skipped(repo: Path) -> None:
    warnings = [
        "not-a-dict",
        {
            "handle": "@alice",
            "path": "p.py",
            "last_commit": "not-a-date",
            "days_since_last_commit": 10,
            "historical_confidence": 0.4,
        },
        {
            "handle": "@alice",
            "path": "p.py",
            "last_commit": NOW.isoformat(),
            "days_since_last_commit": 10,
            "historical_confidence": 1,
            "status": "superseded",
        },
    ]
    write_raw_state(repo, readable_state(_stored(decay_warnings=warnings)))
    loaded = load_ownership(repo)
    assert loaded is not None
    kept = loaded.paths["p.py"].decay_warnings
    assert len(kept) == 1
    assert kept[0].status == "superseded"
    assert kept[0].historical_confidence == pytest.approx(1.0)


def test_a_non_string_analysis_ref_becomes_empty(repo: Path) -> None:
    stored = _stored()
    stored["analysis_ref"] = 12
    write_raw_state(repo, readable_state(stored))
    loaded = load_ownership(repo)
    assert loaded is not None
    assert loaded.analysis_ref == ""
    assert loaded.reviews_sampled == 0
    assert loaded.reviews_window_days == 0


def test_an_unparseable_analysis_instant_rejects_the_whole_file(repo: Path) -> None:
    stored = _stored()
    stored["last_analyzed"] = "not-a-date"
    write_raw_state(repo, readable_state(stored))
    assert load_ownership(repo) is None


@pytest.mark.parametrize(
    ("freshness", "kept"),
    [
        (
            {
                "active_expertise": 1,
                "historical_expertise": 1,
                "maintenance_recency": 1,
                "status": "departed",
                "half_life_days": 30,
            },
            True,
        ),
        ({"active_expertise": True, "status": "stable"}, False),
        (
            {
                "active_expertise": 0.2,
                "historical_expertise": 0.2,
                "maintenance_recency": 0.2,
                "status": "retired",
                "half_life_days": 10,
            },
            False,
        ),
    ],
    ids=["integer-floats", "non-numeric", "unknown-status"],
)
def test_freshness_loads_only_when_every_field_parses(
    repo: Path,
    freshness: dict[str, object],
    kept: bool,
) -> None:
    write_raw_state(repo, readable_state(_owner_with(freshness=freshness)))
    loaded = load_ownership(repo)
    assert loaded is not None
    entry = loaded.paths["p.py"].owners[0]
    if not kept:
        assert entry.freshness is None
        return
    assert entry.freshness is not None
    assert entry.freshness.status == "departed"
    assert entry.freshness.half_life_days == pytest.approx(30.0)


def test_reusable_ownership_refuses_advanced_head(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    first = git_commit(
        repo, "first", author="Alice", email="alice@example.com", date="2024-01-01T00:00:00Z"
    )
    write_state(
        repo,
        OwnershipMap(paths={}, last_analyzed=NOW, analysis_ref=first),
        config=Config(),
    )
    assert reusable_ownership(repo, Config(), head=first) is not None
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    second = git_commit(
        repo, "second", author="Alice", email="alice@example.com", date="2024-01-02T00:00:00Z"
    )
    assert reusable_ownership(repo, Config(), head=second) is None
    reused = reusable_ownership(repo, Config(), head=second, allow_stale=True)
    assert reused is not None
    assert reused.analysis_ref == first
    assert reusable_ownership(repo, Config(), head=first, max_age=0) is None


def test_reusable_ownership_rejects_config_hash_mismatch(repo: Path) -> None:
    write_state(repo, stored_ownership(), config=Config())
    changed = replace(Config(), scoring=replace(ScoringConfig(), recency_weight=0.5))
    assert reusable_ownership(repo, changed, head="deadbeef") is None
    assert reusable_ownership(repo, Config(), head="deadbeef") is not None


def test_reusable_ownership_rejects_incomplete_payload(repo: Path) -> None:
    target = write_state(repo, stored_ownership(), config=Config())
    stored = json.loads(target.read_text(encoding="utf-8"))
    stored["inferred"] = []
    target.write_text(json.dumps(stored), encoding="utf-8")
    assert read_state(repo) is not None
    assert reusable_ownership(repo, Config(), head="deadbeef") is None


def test_reusable_ownership_honors_positive_max_age(repo: Path) -> None:
    old = datetime(2020, 1, 1, tzinfo=UTC)
    target = write_state(
        repo,
        OwnershipMap(paths={}, last_analyzed=old, analysis_ref="deadbeef"),
        config=Config(),
    )
    assert reusable_ownership(repo, Config(), head="deadbeef", max_age=60) is None
    fresh = reusable_ownership(repo, Config(), head="deadbeef", max_age=10**12)
    assert fresh is not None
    assert fresh.analysis_ref == "deadbeef"

    stored = json.loads(target.read_text(encoding="utf-8"))
    stored["last_analyzed"] = "2020-01-01T00:00:00"
    target.write_text(json.dumps(stored), encoding="utf-8")
    assert reusable_ownership(repo, Config(), head="deadbeef", max_age=60) is None
    assert read_handle_cache(repo) == {}


def test_hysteresis_roundtrip_and_preserve(repo: Path) -> None:
    write_state(
        repo,
        stored_ownership(),
        drift_reported_severity="low",
        drift_pending_severity="medium",
        drift_pending_streak=2,
    )
    assert load_hysteresis(repo) == ("low", "medium", 2)
    write_state(repo, stored_ownership())
    assert load_hysteresis(repo) == ("low", "medium", 2)


def test_load_hysteresis_missing_and_invalid_fields(repo: Path) -> None:
    assert load_hysteresis(repo) == (None, None, 0)
    write_state(
        repo,
        stored_ownership(),
        drift_reported_severity="high",
        drift_pending_severity="critical",
        drift_pending_streak=1,
    )
    assert load_hysteresis(repo) == ("high", "critical", 1)
    data = read_state(repo)
    assert data is not None
    data["drift_reported_severity"] = 1
    data["drift_pending_severity"] = True
    data["drift_pending_streak"] = True
    write_raw_state(repo, data)
    write_state(repo, stored_ownership())
    assert load_hysteresis(repo) == (None, None, 0)
    data = read_state(repo)
    assert data is not None
    data["drift_pending_streak"] = "nope"
    write_raw_state(repo, data)
    assert load_hysteresis(repo) == (None, None, 0)


def test_history_baseline_round_trips_without_emails(repo: Path) -> None:
    baseline = HistoryBaseline(
        analysis_ref="a" * 40,
        files={("c" * 40): ("src/app.py",)},
        modified={("c" * 40): 1},
        renames=frozenset({"c" * 40}),
        blame={"src/app.py": BlameLines(blob_sha="b" * 40, lines={("c" * 40): 3})},
        blame_inputs="inputs",
        rename_detection="true",
        truncated=False,
    )
    target = write_state(repo, stored_ownership(), config=Config(), history=baseline)
    loaded, reason = read_history_baseline(repo, Config())
    assert reason == ""
    assert loaded == baseline
    history = json.loads(target.read_text(encoding="utf-8"))["history"]
    assert "@" not in json.dumps(history)
    write_state(repo, stored_ownership(), config=Config())
    kept, kept_reason = read_history_baseline(repo, Config())
    assert kept_reason == ""
    assert kept == baseline
    stored = json.loads(target.read_text(encoding="utf-8"))
    package_version = stored["package_version"]
    stored["config_hash"] = "0" * 64
    target.write_text(json.dumps(stored), encoding="utf-8")
    rejected, why = read_history_baseline(repo, Config())
    assert rejected is None
    assert why == "scoring configuration changed"
    stored["config_hash"] = config_hash(Config())
    stored["package_version"] = "0.0.0"
    target.write_text(json.dumps(stored), encoding="utf-8")
    versioned, version_reason = read_history_baseline(repo, Config())
    assert versioned is None
    assert version_reason == "package version changed"
    stored["package_version"] = package_version
    stored["history"] = {"analysis_ref": "x"}
    target.write_text(json.dumps(stored), encoding="utf-8")
    corrupt, corrupt_reason = read_history_baseline(repo, Config())
    assert corrupt is None
    assert corrupt_reason == "incremental baseline is corrupt"


def test_history_baseline_rejects_bad_fields(repo: Path) -> None:
    sha = "c" * 40
    baseline = HistoryBaseline(
        analysis_ref="a" * 40,
        files={sha: ("src/app.py",)},
        modified={sha: 1},
        renames=frozenset({sha}),
        blame={"src/app.py": BlameLines(blob_sha="b" * 40, lines={sha: 3})},
        blame_inputs="inputs",
        rename_detection="true",
        truncated=False,
    )
    target = write_state(repo, stored_ownership(), config=Config(), history=baseline)
    original = json.loads(target.read_text(encoding="utf-8"))

    def reason_after(mutate: Callable[[dict[str, object]], None]) -> str:
        payload = json.loads(json.dumps(original))
        mutate(payload)
        target.write_text(json.dumps(payload), encoding="utf-8")
        _loaded, reason = read_history_baseline(repo, Config())
        return reason

    assert reason_after(lambda payload: payload.__setitem__("repo_id", "origin:nope")) == (
        "repository identity changed"
    )
    valid = {
        "analysis_ref": "a" * 40,
        "files": {sha: ["src/app.py"]},
        "modified": {sha: 1},
        "renames": [sha],
        "blame": {"src/app.py": {"blob_sha": "b" * 40, "lines": {sha: 3}}},
        "blame_inputs": "inputs",
        "rename_detection": "true",
        "truncated": False,
    }
    legacy = _parse_history(valid)
    assert legacy is not None
    assert legacy.rename_similarity == -1
    rejected = (
        {"follow_renames": "yes", "rename_similarity": 50, "moves": {}},
        {"follow_renames": True, "rename_similarity": True, "moves": {}},
        {"follow_renames": True, "rename_similarity": 0, "moves": {}},
        {"follow_renames": True, "rename_similarity": 101, "moves": {}},
        {"follow_renames": True, "rename_similarity": 50, "moves": []},
    )
    for extra in rejected:
        assert _parse_history({**valid, **extra}) is None
    kept = _parse_history(
        {**valid, "follow_renames": False, "rename_similarity": 80, "moves": {}},
    )
    assert kept is not None
    assert kept.follow_renames is False
    assert kept.rename_similarity == 80
    assert _parse_moves([]) is None
    assert _parse_moves({1: []}) is None
    assert _parse_moves({"abc": "nope"}) is None
    assert _parse_moves({"abc": ["nope"]}) is None
    assert _parse_moves({"abc": [{"kind": "X", "score": 1, "source": "a", "dest": "b"}]}) is None
    assert _parse_moves({"abc": [{"kind": "R", "score": True, "source": "a", "dest": "b"}]}) is None
    assert _parse_moves({"abc": [{"kind": "R", "score": 1, "source": 1, "dest": "b"}]}) is None
    assert _parse_moves({"abc": [{"kind": "R", "score": 101, "source": "a", "dest": "b"}]}) is None
    parsed_moves = _parse_moves({"abc": [{"kind": "C", "score": 80, "source": "a", "dest": "b"}]})
    assert parsed_moves is not None
    assert parsed_moves["abc"][0].dest == "b"
    assert _parse_history([]) is None
    assert _parse_history({**valid, "analysis_ref": 1}) is None
    assert _parse_history({**valid, "files": []}) is None
    assert _parse_history({**valid, "modified": []}) is None
    assert _parse_history({**valid, "renames": {}}) is None
    assert _parse_history({**valid, "blame": []}) is None
    assert _parse_history({**valid, "blame_inputs": 1}) is None
    assert _parse_history({**valid, "rename_detection": 1}) is None
    assert _parse_history({**valid, "truncated": "no"}) is None
    assert _parse_path_lists({1: ["src/app.py"]}) is None
    assert _parse_path_lists({sha: "src/app.py"}) is None
    assert _parse_path_lists({sha: [1]}) is None
    assert _parse_count_map({sha: True}) is None
    assert _parse_count_map({sha: -1}) is None
    assert _parse_string_set("nope") is None
    assert _parse_string_set([1]) is None
    assert _parse_blame_map({"src/app.py": []}) is None
    assert _parse_blame_map({"src/app.py": {"blob_sha": "", "lines": {}}}) is None
    assert _parse_blame_map({"src/app.py": {"blob_sha": "abc", "lines": {sha: -1}}}) is None
    assert _history_payload(None, None) is None
    assert _history_payload(None, {"history": "nope"}) is None
