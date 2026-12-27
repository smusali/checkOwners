"""Tests for checkowners.drift module (pattern-aware comparison)."""

from __future__ import annotations

import json
from datetime import (
    UTC,
    datetime,
)
from pathlib import Path

import pytest

from checkowners.config import (
    BusFactorConfig,
    Config,
    DriftConfig,
)
from checkowners.drift import (
    _signal_evidence,
    apply_severity_hysteresis,
    compute_severity,
    detect_drift,
    drift_entry_payload,
    evidence_gaps,
    format_fix_plan,
    format_team_line,
    owner_overlap,
    reconciliation_body,
    team_comparison_payload,
    write_github_output,
)
from checkowners.github import (
    TeamDirectory,
    TeamRecord,
    clear_api_evidence,
    note_api_call,
)
from checkowners.models import (
    IDENTITY_COMPARISON_REASON,
    TEAM_MEMBERSHIP_REASON,
    ConfidenceScore,
    DecayWarning,
    DriftEntry,
    DriftResult,
    OwnerEntry,
    OwnershipMap,
    PathOwnership,
    SignalScore,
    TeamComparison,
)
from checkowners.patterns import (
    match_path,
    rules_with_source,
)
from checkowners.payloads import AnalysisGapJson
from tests.conftest import (
    NOW,
    GitRepo,
    analyze_regression_repo,
    declared_ownership,
    drift_config,
    owner_entry,
    ownership_map,
    regression_analysis_config,
    script_regression_repo,
    write_codeowners,
)


def _compare(
    git_repo: GitRepo,
    ownership: OwnershipMap,
    *tracked: str,
    codeowners: str | None = None,
    config: Config | None = None,
) -> DriftResult:
    git_repo.commit_paths(*tracked)
    if codeowners is not None:
        write_codeowners(git_repo.path, codeowners)
    return detect_drift(git_repo.path, ownership, config or drift_config())


def test_no_codeowners_all_inferred_missing(git_repo: GitRepo) -> None:
    ownership = declared_ownership({"src/main.py": (owner_entry("@alice"),)})
    result = _compare(git_repo, ownership, "src/main.py")
    assert [entry.path for entry in result.missing] == ["src/main.py"]
    assert result.missing[0].reason == "path not covered by any CODEOWNERS rule"
    assert result.missing[0].drift_type == "missing_observed_expert"
    assert result.missing[0].confidence_delta == 0.8
    assert result.missing[0].decay is False
    assert result.missing[0].observed_owners == ("@alice",)
    assert result.missing[0].qualified_owner_count == 1
    assert result.notes == ()
    assert result.drift_detected
    assert format_fix_plan(result, ownership) == "No suggested changes.\n"


def test_directory_rule_covers_inferred_files(git_repo: GitRepo) -> None:
    ownership = declared_ownership({"src/main.py": (owner_entry("@alice"),)})
    result = _compare(git_repo, ownership, "src/main.py", codeowners="src/ @alice\n")
    assert result.missing == ()
    assert result.changed == ()
    assert result.stale == ()
    assert not result.drift_detected


def test_glob_rule_covers_inferred_files(git_repo: GitRepo) -> None:
    ownership = declared_ownership({"deep/nested/tool.py": (owner_entry("@alice"),)})
    result = _compare(git_repo, ownership, "deep/nested/tool.py", codeowners="*.py @alice\n")
    assert not result.drift_detected


def test_stale_rule_matches_no_tracked_file(git_repo: GitRepo) -> None:
    ownership = declared_ownership({"src/main.py": (owner_entry("@alice"),)})
    result = _compare(
        git_repo,
        ownership,
        "src/main.py",
        codeowners="/src/ @alice\n/deleted-dir/ @alice\n",
    )
    assert [entry.path for entry in result.stale] == ["/deleted-dir/"]
    assert result.stale[0].confidence_delta == 1.0
    assert result.stale[0].reason == "pattern matches no tracked file (line 2)"
    assert result.stale[0].drift_type == "stale_rule"
    assert result.stale[0].owners == ("@alice",)
    assert result.stale[0].line_number == 2


def test_stale_not_reported_in_commit_mode(git_repo: GitRepo) -> None:
    ownership = declared_ownership({"src/main.py": (owner_entry("@alice"),)})
    result = _compare(
        git_repo,
        ownership,
        "src/main.py",
        codeowners="/deleted-dir/ @alice\n",
        config=drift_config(mode="commit"),
    )
    assert result.stale == ()
    assert [entry.path for entry in result.missing] == ["src/main.py"]


def test_changed_owner_set_reported_per_rule(git_repo: GitRepo) -> None:
    ownership = declared_ownership(
        {
            "src/main.py": (owner_entry("@alice", 0.9),),
            "src/util.py": (owner_entry("@alice", 0.7),),
        }
    )
    result = _compare(git_repo, ownership, "src/main.py", "src/util.py", codeowners="src/ @bob\n")
    assert len(result.changed) == 1
    entry = result.changed[0]
    assert entry.path == "src/"
    assert "2 of 2 covered path(s)" in entry.reason
    assert entry.confidence_delta > 0


def test_owner_comparison_is_case_insensitive(git_repo: GitRepo) -> None:
    ownership = declared_ownership({"src/main.py": (owner_entry("@alice"),)})
    result = _compare(git_repo, ownership, "src/main.py", codeowners="src/ @Alice\n")
    assert result.changed == ()
    assert not result.drift_detected


def test_min_delta_suppresses_small_changes(git_repo: GitRepo) -> None:
    ownership = declared_ownership(
        {"src/main.py": (owner_entry("@alice", 0.9), owner_entry("@carol", 0.1))},
    )
    result = _compare(
        git_repo,
        ownership,
        "src/main.py",
        codeowners="src/ @alice\n",
        config=drift_config(min_delta=0.5),
    )
    assert result.changed == ()


def test_removed_owner_scores_full_delta(git_repo: GitRepo) -> None:
    ownership = declared_ownership({"src/main.py": (owner_entry("@alice", 0.9),)})
    result = _compare(git_repo, ownership, "src/main.py", codeowners="src/ @alice @departed\n")
    assert len(result.changed) == 1
    assert result.changed[0].confidence_delta == 0.3
    assert result.changed[0].line_number == 1
    assert result.changed[0].owners == ("@alice", "@departed")
    assert result.changed[0].qualified_owner_count == 1
    assert result.changed[0].reason == "owners diverge on 1 of 1 covered path(s) (line 1)"
    slipped = owner_entry("@kevin", 0.29)
    held = owner_entry("@alice", 0.50)
    slipped_map = ownership_map(
        {
            "src/main.py": PathOwnership(
                owners=(held,),
                qualified_owner_count=1,
                candidates=(held, slipped),
            )
        }
    )
    slipped_result = _compare(
        git_repo,
        slipped_map,
        "src/main.py",
        codeowners="src/ @alice @kevin\n",
        config=drift_config(min_delta=0.2),
    )
    assert slipped_result.changed == ()


def test_ownerless_rule_exempts_paths(git_repo: GitRepo) -> None:
    ownership = declared_ownership({"internal/tool.py": (owner_entry("@bob"),)})
    result = _compare(
        git_repo,
        ownership,
        "internal/tool.py",
        codeowners="* @alice\ninternal/\n",
        config=drift_config(mode="commit"),
    )
    assert result.missing == ()
    assert result.changed == ()


def test_identity_incomparable_emails_vs_handles(git_repo: GitRepo) -> None:
    ownership = declared_ownership({"src/main.py": (owner_entry("alice@example.com"),)})
    result = _compare(git_repo, ownership, "src/main.py", codeowners="src/ @alice\n")
    assert result.changed == ()
    assert result.drift_detected is False
    assert result.notes == (
        (
            "inferred owners are commit emails but CODEOWNERS uses @handles; "
            "owner comparison skipped. Set GITHUB_TOKEN (github.resolve_handles) "
            "to compare owner sets."
        ),
    )
    gaps = evidence_gaps(result)
    assert len(gaps) == 1
    assert gaps[0].code == "ambiguous_identity"
    assert gaps[0].reason == IDENTITY_COMPARISON_REASON


def test_repo_mode_compares_rule_owners(git_repo: GitRepo) -> None:
    ownership = declared_ownership({"src/main.py": (owner_entry("@alice", 0.9),)})
    result = _compare(
        git_repo,
        ownership,
        "src/main.py",
        codeowners="src/ @bob\n",
        config=drift_config(mode="repo"),
    )
    assert [entry.path for entry in result.changed] == ["src/"]
    assert result.missing == ()


def test_last_matching_rule_wins(git_repo: GitRepo) -> None:
    ownership = declared_ownership({"src/main.py": (owner_entry("@alice"),)})
    result = _compare(git_repo, ownership, "src/main.py", codeowners="* @bob\nsrc/ @alice\n")
    assert result.changed == ()


def test_missing_carries_bus_factor_and_decay(git_repo: GitRepo) -> None:
    warning = DecayWarning(
        handle="@bob",
        path="src/solo.py",
        last_commit=NOW,
        days_since_last_commit=400,
        historical_confidence=0.9,
    )
    ownership = OwnershipMap(
        paths={
            "docs/readme.md": PathOwnership(
                owners=(owner_entry("@alice"),),
                qualified_owner_count=1,
            ),
            "src/solo.py": PathOwnership(
                owners=(owner_entry("@bob", 0.9),),
                qualified_owner_count=1,
                decay_warnings=(warning,),
            ),
        },
        last_analyzed=NOW,
    )
    result = _compare(
        git_repo,
        ownership,
        "docs/readme.md",
        "src/solo.py",
        codeowners="docs/ @alice\n",
        config=drift_config(mode="commit"),
    )
    assert [entry.path for entry in result.missing] == ["src/solo.py"]
    assert result.missing[0].qualified_owner_count == 1
    assert result.missing[0].confidence_delta == 0.9
    assert result.missing[0].decay is True


def test_missing_sorted_by_delta(git_repo: GitRepo) -> None:
    ownership = declared_ownership(
        {
            "a/low.py": (owner_entry("@a", 0.4),),
            "b/high.py": (owner_entry("@b", 0.9),),
        }
    )
    result = _compare(
        git_repo, ownership, "a/low.py", "b/high.py", config=drift_config(mode="commit")
    )
    assert [entry.path for entry in result.missing] == ["b/high.py", "a/low.py"]


def test_stale_rule_payload_recommends_removal(git_repo: GitRepo) -> None:
    ownership = declared_ownership({"src/main.py": (owner_entry("@alice"),)})
    result = _compare(
        git_repo, ownership, "src/main.py", codeowners="/deleted-dir/ @alice\n/src/ @alice\n"
    )
    payload = drift_entry_payload(result.stale[0], 3)
    assert payload["drift"]["type"] == "stale_rule"
    assert payload["recommendation"]["action"] == "remove_stale_rule"
    assert "suggested_team" not in payload["recommendation"]


def test_partial_overlap_with_decay_is_stale_declared_owner(git_repo: GitRepo) -> None:
    warning = DecayWarning(
        handle="@alice",
        path="src/main.py",
        last_commit=NOW,
        days_since_last_commit=400,
        historical_confidence=0.8,
    )
    ownership = OwnershipMap(
        paths={
            "src/main.py": PathOwnership(
                owners=(owner_entry("@alice"), owner_entry("@carol")),
                qualified_owner_count=2,
                decay_warnings=(warning,),
            )
        },
        last_analyzed=NOW,
    )
    result = _compare(git_repo, ownership, "src/main.py", codeowners="src/ @alice @bob\n")
    entry = result.changed[0]
    assert entry.drift_type == "stale_declared_owner"
    payload = drift_entry_payload(entry, 3)
    assert payload["drift"]["type"] == "stale_declared_owner"
    assert payload["recommendation"]["action"] == "review_codeowners_rule"
    assert payload["decay"] is True


def test_empty_ownership_and_no_codeowners(git_repo: GitRepo) -> None:
    git_repo.commit_files({"README.md": "x\n"}, "seed")
    result = detect_drift(git_repo.path, declared_ownership({}), drift_config())
    assert not result.drift_detected


def _canonical_analysis(ownership: OwnershipMap) -> str:
    payload = {
        path: [
            {
                "commits": owner.commits,
                "handle": owner.handle,
                "score": owner.ownership_score,
            }
            for owner in path_ownership.owners
        ]
        for path, path_ownership in ownership.paths.items()
    }
    return json.dumps(payload, sort_keys=True)


def test_directory_rule_covers_files_from_real_git(git_repo: GitRepo) -> None:
    script_regression_repo(git_repo)
    ownership = analyze_regression_repo(git_repo)
    codeowners = git_repo.path / ".github" / "CODEOWNERS"
    codeowners.parent.mkdir(parents=True)
    codeowners.write_text("src/ @alice\n/gone/ @alice\n", encoding="utf-8")
    result = detect_drift(
        git_repo.path,
        ownership,
        Config(analysis=regression_analysis_config().analysis, drift=DriftConfig(mode="both")),
    )
    assert "src/app.py" in ownership.paths
    assert "src/app.py" not in {entry.path for entry in result.missing}
    assert "/gone/" in {entry.path for entry in result.stale}


def test_scripted_repo_analysis_is_deterministic(tmp_path: Path) -> None:
    first = GitRepo.create(tmp_path / "first")
    second = GitRepo.create(tmp_path / "second")
    script_regression_repo(first)
    script_regression_repo(second)
    assert first.head_sha() == second.head_sha()
    assert _canonical_analysis(analyze_regression_repo(first)) == _canonical_analysis(
        analyze_regression_repo(second)
    )


def test_leading_slash_and_literal_x_still_match_rules(git_repo: GitRepo) -> None:
    ownership = declared_ownership(
        {
            "src/main.py": (owner_entry("@alice"),),
            "Xsrc/main.py": (owner_entry("@bob"),),
        }
    )
    result = _compare(
        git_repo,
        ownership,
        "src/main.py",
        "Xsrc/main.py",
        codeowners="src/* @alice\nXsrc/main.py @bob\n",
    )
    assert result.missing == ()
    assert result.changed == ()


def test_owner_overlap_rounds_the_jaccard_ratio() -> None:
    assert owner_overlap((), ()) == 0.0
    assert owner_overlap(("@A",), ("@a", "@b", "@c")) == 0.3333
    assert owner_overlap(("@a", "@b"), ("@b",)) == 0.5


def test_disjoint_owners_are_a_complete_replacement(git_repo: GitRepo) -> None:
    write_codeowners(git_repo.path, "src/ @alice\n")
    ownership = declared_ownership({"src/main.py": (owner_entry("@bob", 0.4),)})
    git_repo.commit_paths("src/main.py")
    result = detect_drift(git_repo.path, ownership, drift_config())
    assert result.changed[0].drift_type == "complete_ownership_replacement"
    assert result.changed[0].confidence_delta == 0.7


def test_added_owner_keeps_its_confidence_delta(git_repo: GitRepo) -> None:
    write_codeowners(git_repo.path, "src/ @alice\n")
    ownership = declared_ownership(
        {"src/main.py": (owner_entry("@alice", 0.4), owner_entry("@bob", 0.5))}
    )
    git_repo.commit_paths("src/main.py")
    result = detect_drift(git_repo.path, ownership, drift_config(min_delta=0.5))
    assert len(result.changed) == 1
    assert result.changed[0].confidence_delta == 0.5
    assert result.changed[0].drift_type == "owner_mismatch"


def test_two_diverging_files_count_both(git_repo: GitRepo) -> None:
    write_codeowners(git_repo.path, "src/ @alice\n")
    ownership = declared_ownership(
        {
            "src/a.py": (owner_entry("@alice", 0.3), owner_entry("@bob", 0.2)),
            "src/b.py": (owner_entry("@alice", 0.3), owner_entry("@carol", 0.6)),
        }
    )
    git_repo.commit_paths("src/a.py", "src/b.py")
    result = detect_drift(git_repo.path, ownership, drift_config())
    assert result.changed[0].reason == "owners diverge on 2 of 2 covered path(s) (line 1)"
    assert result.changed[0].qualified_owner_count == 2
    assert result.changed[0].observed_owners == ("@alice", "@carol")


def test_a_matching_file_does_not_hide_a_later_mismatch(git_repo: GitRepo) -> None:
    write_codeowners(git_repo.path, "src/ @alice\n")
    ownership = declared_ownership(
        {
            "src/ok.py": (owner_entry("@alice"),),
            "src/bad.py": (owner_entry("@bob", 0.4),),
        }
    )
    git_repo.commit_paths("src/ok.py", "src/bad.py")
    result = detect_drift(git_repo.path, ownership, drift_config())
    assert result.changed[0].observed_owners == ("@bob",)


def test_equal_deltas_keep_the_first_file(git_repo: GitRepo) -> None:
    write_codeowners(git_repo.path, "src/ @alice\n")
    ownership = declared_ownership(
        {
            "src/a.py": (owner_entry("@alice", 0.3), owner_entry("@bob", 0.4)),
            "src/b.py": (owner_entry("@alice", 0.3), owner_entry("@carol", 0.4)),
        }
    )
    git_repo.commit_paths("src/a.py", "src/b.py")
    result = detect_drift(git_repo.path, ownership, drift_config())
    assert result.changed[0].observed_owners == ("@alice", "@bob")


def test_zero_confidence_addition_keeps_the_initial_measurement(git_repo: GitRepo) -> None:
    write_codeowners(git_repo.path, "src/ @alice\n")
    ownership = declared_ownership(
        {"src/main.py": (owner_entry("@alice", 0.5), owner_entry("@zero", 0.0))}
    )
    git_repo.commit_paths("src/main.py")
    result = detect_drift(git_repo.path, ownership, drift_config())
    entry = result.changed[0]
    assert entry.decay is False
    assert entry.observed_owners == ()
    assert entry.qualified_owner_count is None


def test_an_agreeing_rule_does_not_hide_a_later_mismatch(git_repo: GitRepo) -> None:
    write_codeowners(git_repo.path, "docs/ @alice\nsrc/ @bob\n")
    ownership = declared_ownership(
        {
            "docs/a.py": (owner_entry("@alice"),),
            "src/a.py": (owner_entry("@carol"),),
        }
    )
    git_repo.commit_paths("docs/a.py", "src/a.py")
    result = detect_drift(git_repo.path, ownership, drift_config())
    assert [entry.path for entry in result.changed] == ["src/"]
    assert result.changed[0].owners == ("@bob",)


def test_unowned_inference_has_no_confidence_delta(git_repo: GitRepo) -> None:
    ownership = declared_ownership({"src/empty.py": ()})
    git_repo.commit_paths("src/empty.py")
    result = detect_drift(git_repo.path, ownership, drift_config())
    assert result.missing[0].confidence_delta == 0.0
    assert result.notes == ()


def test_email_inference_without_rules_is_not_an_identity_gap(git_repo: GitRepo) -> None:
    ownership = declared_ownership({"src/main.py": (owner_entry("ada@example.com"),)})
    git_repo.commit_paths("src/main.py")
    result = detect_drift(git_repo.path, ownership, drift_config())
    assert result.notes == ()
    assert evidence_gaps(result) == ()


def test_fix_plan_names_a_retained_owner_score() -> None:
    entry = DriftEntry(
        path="src/a.py",
        confidence_delta=0.5,
        owners=("@alice", "@carol"),
        observed_owners=("@alice", "@carol", "@bob"),
    )
    plan = format_fix_plan(
        DriftResult(stale=(), missing=(), changed=(entry,), drift_detected=True),
        declared_ownership({"src/a.py": (owner_entry("@bob", 0.42),)}),
    )
    assert plan == (
        "Consider adding @bob while retaining @alice @carol. "
        "@bob has 0.42 observed expertise and is not currently represented.\n"
    )


def test_drift_entry_payload_uses_stable_keys() -> None:
    entry = DriftEntry(
        path="src/",
        confidence_delta=1 / 3,
        reason="owners diverge",
        qualified_owner_count=2,
        owners=("@alice", "@bob"),
        observed_owners=("@carol",),
        observed_teams=("@acme/web",),
        drift_type="owner_mismatch",
    )
    payload = drift_entry_payload(
        entry,
        3,
        Config(bus_factor=BusFactorConfig(critical_threshold=2)),
    )
    assert payload == {
        "path": "src/",
        "declared": {"owners": ["@alice", "@bob"]},
        "observed": {"owners": ["@carol"], "teams": ["@acme/web"]},
        "drift": {
            "severity": "medium",
            "type": "owner_mismatch",
            "declared_observed_overlap": 0.0,
        },
        "recommendation": {
            "action": "review_codeowners_rule",
            "suggested_team": "@acme/web",
        },
        "confidence_delta": round(1 / 3, 4),
        "reason": "owners diverge",
        "qualified_owner_count": 2,
        "qualified_owner_count_cap": 3,
    }


def test_github_output_writes_the_sorted_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_api_evidence()
    output_file = tmp_path / "gh_output.txt"
    result = DriftResult(
        stale=(
            DriftEntry(
                path="/old/",
                confidence_delta=0.2,
                reason="gone",
                owners=("@alice",),
                qualified_owner_count=2,
                drift_type="stale_rule",
            ),
        ),
        missing=(
            DriftEntry(
                path="src/a.py",
                confidence_delta=0.4,
                reason="absent",
                observed_owners=("@bob",),
                observed_teams=("@acme/backend",),
                qualified_owner_count=2,
                drift_type="missing_observed_expert",
            ),
        ),
        changed=(
            DriftEntry(
                path="src/",
                confidence_delta=0.6,
                reason="diverged",
                owners=("@carol",),
                observed_owners=("@dave",),
                qualified_owner_count=2,
                drift_type="owner_mismatch",
            ),
        ),
        drift_detected=True,
        notes=("watch the emails",),
    )
    config = Config(bus_factor=BusFactorConfig(critical_threshold=2))
    gaps: list[AnalysisGapJson] = [{"code": "team_membership", "reason": "because"}]
    try:
        monkeypatch.setenv("GITHUB_OUTPUT", str(output_file))
        monkeypatch.setenv("GITHUB_REPOSITORY", "acme/widgets")
        monkeypatch.setenv("SOURCE_DATE_EPOCH", "1700000000")
        note_api_call()
        write_github_output(
            result,
            3,
            analysis_ref="abc123",
            analysis_epoch="2020-01-02T00:00:00+00:00",
            config=config,
            analysis_completeness=0.25,
            analysis_gaps=gaps,
        )
        content = output_file.read_text(encoding="utf-8")
        payload = json.loads(content.removeprefix("drift_summary=").strip())
        assert content.startswith("drift_summary=")
        assert content.endswith("\n")
        assert list(payload) == sorted(payload)
        assert payload["drift_detected"] is True
        assert payload["max_confidence_delta"] == 0.6
        assert payload["notes"] == ["watch the emails"]
        assert payload["stale"][0]["path"] == "/old/"
        assert payload["stale"][0]["qualified_owner_count_cap"] == 3
        assert payload["stale"][0]["drift"]["severity"] == "medium"
        assert payload["changed"][0]["qualified_owner_count_cap"] == 3
        assert payload["changed"][0]["drift"]["severity"] == "high"
        assert payload["missing"][0]["path"] == "src/a.py"
        assert payload["missing"][0]["qualified_owner_count_cap"] == 3
        assert payload["missing"][0]["drift"]["severity"] == "medium"
        assert payload["changed"][0]["path"] == "src/"
        assert payload["head_sha"] == "abc123"
        assert payload["generated_at"] == "2020-01-02T00:00:00+00:00"
        assert payload["analysis_completeness"] == 0.25
        assert payload["repository"] == "acme/widgets"
        assert payload["analysis_gaps"] == gaps
        assert payload["repository_head"] == "abc123"
        assert (
            payload["github_evidence_collected_at"]
            == datetime.fromtimestamp(1700000000, tz=UTC).isoformat()
        )
        output_file.unlink()
        write_github_output(result, 3)
        omitted = json.loads(output_file.read_text(encoding="utf-8").removeprefix("drift_summary="))
        assert omitted["head_sha"] == ""
        assert omitted["generated_at"] == ""
    finally:
        clear_api_evidence()


def test_former_owners_appear_in_drift_payload_and_reconciliation() -> None:
    entry = DriftEntry(
        path="src/a.py",
        confidence_delta=0.4,
        reason="owners changed",
        owners=("@alice",),
        observed_owners=("@bob",),
        former_owners=("@carol",),
    )
    payload = drift_entry_payload(entry, 3, Config())
    assert payload["former_owners"] == ["@carol"]
    body = reconciliation_body(
        DriftResult(stale=(), missing=(), changed=(entry,), drift_detected=True),
        OwnershipMap(paths={}, last_analyzed=NOW),
        Config(),
    )
    assert "Former contributors: @carol" in body


def _scored(
    *,
    owners: tuple[str, ...],
    observed: tuple[str, ...],
    delta: float,
    qualified_owner_count: int | None = None,
    decay: bool = False,
) -> DriftResult:
    entry = DriftEntry(
        path="src/a.py",
        confidence_delta=delta,
        owners=owners,
        observed_owners=observed,
        qualified_owner_count=qualified_owner_count,
        decay=decay,
    )
    return DriftResult(stale=(), missing=(), changed=(entry,), drift_detected=True)


def _drift_with(
    *,
    delta: float = 1.0,
    qualified_owner_count: int | None = None,
    decay: bool = False,
    detected: bool = True,
) -> DriftResult:
    if not detected:
        return DriftResult(stale=(), missing=(), changed=(), drift_detected=False)
    entry = DriftEntry(
        path="/src/main.py",
        confidence_delta=delta,
        reason="test",
        qualified_owner_count=qualified_owner_count,
        decay=decay,
    )
    return DriftResult(stale=(entry,), missing=(), changed=(), drift_detected=True)


def test_compute_severity_uses_overlap_not_bus_factor() -> None:
    superset = _scored(
        owners=("@alice", "@bob"),
        observed=("@alice", "@bob", "@carol"),
        delta=0.5,
    )
    disjoint = _scored(owners=("@alice", "@bob"), observed=("@dave", "@erin"), delta=0.5)
    assert compute_severity(superset) == "low"
    assert compute_severity(disjoint) == "medium"
    solo = _scored(owners=("@alice",), observed=("@bob",), delta=0.4, qualified_owner_count=1)
    assert compute_severity(solo) == "high"
    critical = _scored(
        owners=("@alice",),
        observed=("@bob",),
        delta=1.0,
        qualified_owner_count=1,
        decay=True,
    )
    assert compute_severity(critical) == "critical"


def test_compute_severity_no_drift_is_info() -> None:
    assert compute_severity(_drift_with(detected=False)) == "info"


def test_compute_severity_uses_configured_thresholds() -> None:
    loose = Config(drift=DriftConfig(severity_thresholds=(0.5, 0.6, 0.7, 0.8)))
    disjoint = _scored(owners=("@alice", "@bob"), observed=("@dave", "@erin"), delta=0.5)
    assert compute_severity(disjoint) == "medium"
    assert compute_severity(disjoint, loose) == "low"


def test_hysteresis_default_reports_raw() -> None:
    config = Config()
    reported, pending, streak = apply_severity_hysteresis("medium", 0.35, config, (None, None, 0))
    assert (reported, pending, streak) == ("medium", "medium", 1)


def test_hysteresis_holds_until_streak() -> None:
    config = Config(drift=DriftConfig(hysteresis_runs=3))
    first = apply_severity_hysteresis("medium", 0.35, config, ("low", None, 0))
    assert first[0] == "low"
    assert first[1] == "medium"
    assert first[2] == 1
    second = apply_severity_hysteresis("medium", 0.35, config, first)
    assert second[0] == "low"
    assert second[2] == 2
    third = apply_severity_hysteresis("medium", 0.35, config, second)
    assert third[0] == "medium"
    assert third[2] == 3


def test_hysteresis_margin_flips_immediately() -> None:
    config = Config(drift=DriftConfig(hysteresis_runs=3, min_confidence_delta=0.2))
    reported, pending, streak = apply_severity_hysteresis("high", 0.4, config, ("low", None, 0))
    assert (reported, pending, streak) == ("high", "high", 1)
    held = apply_severity_hysteresis(
        "high",
        0.2,
        Config(drift=DriftConfig(hysteresis_runs=2, min_confidence_delta=0.2)),
        ("low", None, 0),
    )
    assert held[0] == "low"
    immediate = apply_severity_hysteresis(
        "high",
        0.1,
        Config(drift=DriftConfig(hysteresis_runs=1, min_confidence_delta=0.2)),
        ("low", "high", 2),
    )
    assert immediate == ("high", "high", 1)


def test_hysteresis_same_as_reported_resets() -> None:
    config = Config(drift=DriftConfig(hysteresis_runs=3))
    reported, pending, streak = apply_severity_hysteresis("low", 0.1, config, ("low", "medium", 2))
    assert (reported, pending, streak) == ("low", "low", 1)


def test_hysteresis_pending_resets_when_severity_changes() -> None:
    config = Config(drift=DriftConfig(hysteresis_runs=3))
    reported, pending, streak = apply_severity_hysteresis(
        "high", 0.35, config, ("low", "medium", 2)
    )
    assert (reported, pending, streak) == ("low", "high", 1)


def test_reconciliation_body_states_evidence_when_owners_agree() -> None:
    body = reconciliation_body(
        DriftResult(stale=(), missing=(), changed=(), drift_detected=False),
        declared_ownership({}),
        Config(),
    )
    assert body == (
        "<!-- checkowners-reconcile -->\n"
        "\n"
        "Inferred ownership is evidence, not accountability.\n"
        "\n"
        "Severity: info\n"
        "\n"
        "The generated file changed without an owner-set disagreement.\n"
    )


def test_reconciliation_body_includes_scores_severity_and_direction() -> None:
    without_breakdown = OwnerEntry(
        handle="@ghost",
        ownership_score=0.8,
        last_commit=NOW,
        commits=5,
    )
    assert _signal_evidence(without_breakdown) == ""
    partial = ConfidenceScore(
        total=0.0,
        recency=SignalScore(available=False),
        frequency=SignalScore(available=True, score=0.7),
        blame=SignalScore(available=False),
        review=SignalScore(available=True, score=0.2),
    )
    assert (
        _signal_evidence(
            OwnerEntry(
                handle="@ghost",
                ownership_score=0.0,
                last_commit=None,
                commits=0,
                score_breakdown=partial,
            )
        )
        == "frequency 0.70, review 0.20"
    )
    breakdown = ConfidenceScore(
        total=0.9,
        recency=SignalScore(available=True, score=0.8),
        frequency=SignalScore(available=True, score=0.7),
        blame=SignalScore(available=True, score=0.1),
        review=SignalScore(available=True, score=0.2),
    )
    ownership = declared_ownership(
        {
            "src/a.py": (
                owner_entry("@bob", 0.5),
                owner_entry("@alice", 0.4),
                OwnerEntry(
                    handle="@alice",
                    ownership_score=0.9,
                    last_commit=NOW,
                    commits=8,
                    evidence_quality=0.95,
                    score_breakdown=breakdown,
                ),
                OwnerEntry(
                    handle="@alice",
                    ownership_score=0.9,
                    last_commit=NOW,
                    commits=1,
                    evidence_quality=0.1,
                ),
                owner_entry("@alice", 0.2),
            )
        }
    )
    result = DriftResult(
        stale=(
            DriftEntry(
                path="/old/",
                confidence_delta=0.1,
                reason="matches nothing",
                qualified_owner_count=2,
                drift_type="stale_rule",
            ),
        ),
        missing=(
            DriftEntry(
                path="src/a.py",
                confidence_delta=0.9,
                reason="no declared owner",
                observed_owners=("@ghost", "@alice"),
                drift_type="missing_observed_expert",
            ),
        ),
        changed=(
            DriftEntry(
                path="/src/",
                confidence_delta=0.5,
                reason="owners diverge",
                owners=("@old", "@older"),
                observed_owners=("@alice",),
                drift_type="organizational_mismatch",
            ),
        ),
        drift_detected=True,
    )
    body = reconciliation_body(
        result,
        ownership,
        Config(bus_factor=BusFactorConfig(critical_threshold=5)),
    )
    observed = (
        "Observed: @alice ownership score 0.90, evidence quality 0.95, "
        "commits 8, last commit 2026-05-28T12:00:00+00:00\n"
        "Evidence: recency 0.80, frequency 0.70, blame 0.10, review 0.20"
    )
    assert body == (
        "<!-- checkowners-reconcile -->\n"
        "\n"
        "Inferred ownership is evidence, not accountability.\n"
        "\n"
        "Severity: high\n"
        "\n"
        "## /old/\n"
        "\n"
        "Direction: stale rule\n"
        "Severity: info\n"
        "Why: matches nothing\n"
        "\n"
        "## src/a.py\n"
        "\n"
        "Direction: missing observed expert\n"
        "Severity: high\n"
        "Why: no declared owner\n"
        "Observed: @ghost\n"
        f"{observed}\n"
        "\n"
        "## /src/\n"
        "\n"
        "Direction: organizational mismatch\n"
        "Severity: medium\n"
        "Why: owners diverge\n"
        "Declared: @old @older\n"
        f"{observed}\n"
    )


def _directory(*records: TeamRecord, org: str = "org") -> TeamDirectory:
    return TeamDirectory(org=org, fetched_at="2026-01-01T00:00:00+00:00", teams=records)


def test_aligned_team_is_not_drift(git_repo: GitRepo) -> None:
    write_codeowners(git_repo.path, "/payments/ @org/payments\n")
    ownership = declared_ownership({"payments/a.py": (owner_entry("@alice"), owner_entry("@bob"))})
    directory = _directory(
        TeamRecord(
            slug="payments",
            members=frozenset({"alice", "bob", "carol"}),
            parent="",
            children=(),
            visible=True,
        )
    )
    git_repo.commit_paths("payments/a.py")
    result = detect_drift(git_repo.path, ownership, drift_config(), teams=directory)
    assert result.changed == ()
    assert result.drift_detected is False
    row = result.teams[0]
    assert row.status == "aligned"
    assert row.team_coverage == 1.0
    assert row.inactive_members == ("@carol",)
    assert row.observed_outside_team == ()
    assert row.team_snapshot == "2026-01-01T00:00:00+00:00"
    assert evidence_gaps(result) == ()


def test_partial_team_drift_names_outsiders(git_repo: GitRepo) -> None:
    write_codeowners(git_repo.path, "/payments/ @org/payments\n")
    ownership = declared_ownership({"payments/a.py": (owner_entry("@alice"), owner_entry("@dave"))})
    directory = _directory(
        TeamRecord(
            slug="payments",
            members=frozenset({"alice", "bob", "carol"}),
            parent="",
            children=(),
            visible=True,
        )
    )
    git_repo.commit_paths("payments/a.py")
    result = detect_drift(git_repo.path, ownership, drift_config(), teams=directory)
    assert result.drift_detected is True
    assert result.changed[0].drift_type == "organizational_mismatch"
    row = result.teams[0]
    assert row.status == "partial-drift"
    assert row.team_coverage == 0.5
    assert row.observed_outside_team == ("@dave",)
    payload = drift_entry_payload(result.changed[0], 3)
    assert payload["team_coverage"] == 0.5
    assert payload["observed_outside_team"] == ["@dave"]
    assert payload["inactive_members"] == ["@bob", "@carol"]


def test_invisible_empty_and_nested_teams_are_distinct(git_repo: GitRepo) -> None:
    write_codeowners(
        git_repo.path,
        "/secret/ @org/secret\n/empty/ @org/empty\n/parent/ @org/parent\n",
    )
    ownership = declared_ownership(
        {
            "secret/a.py": (owner_entry("@alice"),),
            "empty/a.py": (owner_entry("@alice"),),
            "parent/a.py": (owner_entry("@dave"),),
        }
    )
    directory = _directory(
        TeamRecord(
            slug="secret",
            members=frozenset(),
            parent="",
            children=(),
            visible=False,
        ),
        TeamRecord(
            slug="empty",
            members=frozenset(),
            parent="",
            children=(),
            visible=True,
        ),
        TeamRecord(
            slug="parent",
            members=frozenset({"alice"}),
            parent="",
            children=("child",),
            visible=True,
        ),
        TeamRecord(
            slug="child",
            members=frozenset({"dave"}),
            parent="parent",
            children=(),
            visible=True,
        ),
    )
    git_repo.commit_paths("secret/a.py", "empty/a.py", "parent/a.py")
    result = detect_drift(git_repo.path, ownership, drift_config(), teams=directory)
    statuses = {row.team: row.status for row in result.teams}
    assert statuses == {
        "@org/secret": "invisible",
        "@org/empty": "empty",
        "@org/parent": "nested",
    }
    nested = result.teams[2]
    assert nested.team_coverage == 1.0
    assert nested.observed_outside_team == ()
    assert result.changed == ()
    assert result.drift_detected is False


def test_individual_rules_ignore_the_team_directory(git_repo: GitRepo) -> None:
    write_codeowners(git_repo.path, "src/ @alice\n")
    ownership = declared_ownership({"src/main.py": (owner_entry("@bob", 0.4),)})
    directory = _directory(
        TeamRecord(
            slug="payments",
            members=frozenset({"alice", "bob"}),
            parent="",
            children=(),
            visible=True,
        )
    )
    git_repo.commit_paths("src/main.py")
    result = detect_drift(git_repo.path, ownership, drift_config(), teams=directory)
    assert result.teams == ()
    assert result.changed[0].drift_type == "complete_ownership_replacement"
    assert result.changed[0].owners == ("@alice",)


def test_team_rules_record_the_membership_gap(git_repo: GitRepo) -> None:
    write_codeowners(git_repo.path, "src/ @acme/backend\nlib/ @bob\n")
    ownership = declared_ownership(
        {
            "src/main.py": (owner_entry("@alice"),),
            "lib/a.py": (owner_entry("@alice"),),
        }
    )
    git_repo.commit_paths("src/main.py", "lib/a.py")
    result = detect_drift(git_repo.path, ownership, drift_config())
    assert [entry.path for entry in result.changed] == ["lib/"]
    assert result.changed[0].owners == ("@bob",)
    assert result.notes == ()
    assert result.teams[0].status == "unverifiable"
    assert result.teams[0].team == "@acme/backend"
    gaps = evidence_gaps(result)
    assert len(gaps) == 1
    assert gaps[0].code == "team_membership"
    assert gaps[0].reason == TEAM_MEMBERSHIP_REASON


def test_team_rules_are_unverifiable_without_a_directory(git_repo: GitRepo) -> None:
    write_codeowners(git_repo.path, "src/ @org/backend-team\n")
    ownership = declared_ownership({"src/main.py": (owner_entry("@alice"),)})
    git_repo.commit_paths("src/main.py")
    result = detect_drift(git_repo.path, ownership, drift_config())
    assert result.changed == ()
    assert result.drift_detected is False
    assert result.teams[0].status == "unverifiable"
    assert result.teams[0].reason == "team_membership_requires_github_api"
    assert any(gap.code == "team_membership" for gap in evidence_gaps(result))


def test_drift_entry_suggests_resolved_team() -> None:
    entry = DriftEntry(
        path="src/",
        confidence_delta=0.4,
        reason="owners diverge",
        owners=("@alice",),
        observed_owners=("@bob",),
        observed_teams=("@org/backend", "@org/other"),
        drift_type="owner_mismatch",
        qualified_owner_count=1,
    )
    payload = drift_entry_payload(entry, 3)
    assert payload["recommendation"]["suggested_team"] == "@org/backend"
    assert payload["qualified_owner_count"] == 1


def test_manual_team_edges_and_severity_weights(git_repo: GitRepo) -> None:
    write_codeowners(
        git_repo.path,
        "# checkowners:manual:start\n"
        "/pay/ @org/pay @alice\n"
        "/at/ @org/at\n"
        "# checkowners:manual:end\n",
    )
    former = OwnerEntry(
        handle="@alice",
        ownership_score=0.4,
        last_commit=NOW,
        commits=1,
        contributor_status="former",
    )
    ownership = OwnershipMap(
        paths={
            "pay/a.py": PathOwnership(owners=(owner_entry("@dave"),), qualified_owner_count=1),
            "at/a.py": PathOwnership(owners=(former,), qualified_owner_count=2),
            "at/b.py": PathOwnership(owners=(owner_entry("@alice", 0.9),), qualified_owner_count=1),
            "at/c.py": PathOwnership(owners=(owner_entry("@alice", 0.2),), qualified_owner_count=1),
        },
        last_analyzed=NOW,
    )
    directory = _directory(
        TeamRecord(slug="pay", members=frozenset({"bob"}), parent="", children=(), visible=True),
        TeamRecord(slug="at", members=frozenset({"@alice"}), parent="", children=(), visible=True),
    )
    git_repo.commit_paths("pay/a.py", "at/a.py", "at/b.py", "at/c.py")
    result = detect_drift(git_repo.path, ownership, drift_config(), teams=directory)
    assert result.changed == ()
    at = next(entry for entry in result.reviews if entry.path == "/at/")
    assert at.confidence_delta == 0.0
    assert at.former_owners == ("@alice",)
    pay = next(row for row in result.teams if row.team == "@org/pay")
    assert pay.observed_outside_team == ("@dave",)
    assert (
        format_team_line(
            TeamComparison(team="@org/empty", pattern="*", line_number=1, status="empty")
        )
        == "@org/empty empty"
    )
    assert "outside @dave" in format_team_line(pay)
    assert "team_membership_requires_github_api" in format_team_line(
        TeamComparison(
            team="@org/x",
            pattern="*",
            line_number=2,
            status="unverifiable",
            reason="team_membership_requires_github_api",
        )
    )
    assert team_comparison_payload(pay)["status"] == "partial-drift"
    scored = compute_severity(
        DriftResult(
            stale=(),
            missing=(),
            changed=(
                DriftEntry(path="quiet", confidence_delta=0.2),
                DriftEntry(
                    path="src/a.py",
                    confidence_delta=0.2,
                    owners=("@a",),
                    observed_owners=("@b",),
                    team_coverage=0.0,
                ),
            ),
            drift_detected=True,
        ),
        Config(criticality=(("src/", 2.0), ("docs/", 0.2))),
    )
    assert scored == "high"


def test_manual_rule_shadow_is_a_review_note(git_repo: GitRepo) -> None:
    content = (
        "# checkowners:generated:start\n"
        "/payments/** @payments\n"
        "# checkowners:generated:end\n"
        "\n"
        "# checkowners:manual:start\n"
        "/payments/** @security-team\n"
        "# checkowners:manual:end\n"
    )
    write_codeowners(git_repo.path, content)
    ownership = declared_ownership({"payments/pay.py": (owner_entry("@payments", 0.91),)})
    git_repo.commit_paths("payments/pay.py")
    result = detect_drift(git_repo.path, ownership, drift_config())
    rules = rules_with_source(content)
    winner = match_path(rules, "payments/pay.py")
    assert winner is not None
    assert winner.source == "manual"
    assert winner.owners == ("@security-team",)
    assert result.changed == ()
    assert result.drift_detected is False
    note = (
        "declared ownership without observed expertise: "
        "/payments/** @security-team wins over /payments/** @payments (line 6). "
        "Review this manual rule."
    )
    assert result.notes == (note,)
    plan = format_fix_plan(result, ownership)
    assert plan == f"{note}\n"
    assert "-/payments/**" not in plan
    edged = format_fix_plan(
        DriftResult(
            stale=(),
            missing=(),
            changed=(
                DriftEntry(
                    path="*",
                    confidence_delta=1.0,
                    owners=("@old", "@older"),
                    observed_owners=("@ghost", "@spirit"),
                ),
                DriftEntry(
                    path="/src/**",
                    confidence_delta=0.5,
                    owners=("@platform",),
                    observed_owners=("@platform", "@ghost"),
                ),
                DriftEntry(
                    path="docs/",
                    confidence_delta=1.0,
                    owners=(),
                    observed_owners=("@ghost",),
                ),
            ),
            drift_detected=True,
        ),
        ownership,
    )
    assert edged == (
        "-* @old @older\n"
        "+* @ghost @spirit\n"
        "\n"
        "Consider adding @ghost while retaining @platform. "
        "@ghost has 0.00 observed expertise and is not currently represented.\n"
        "\n"
        "-docs/\n"
        "+docs/ @ghost\n"
    )


def test_manual_rule_without_generated_shadow_is_still_a_review(git_repo: GitRepo) -> None:
    write_codeowners(
        git_repo.path,
        "# checkowners:manual:start\n/src/** @alice @bob\n# checkowners:manual:end\n",
    )
    warning = DecayWarning(
        handle="@alice",
        path="src/main.py",
        last_commit=NOW,
        days_since_last_commit=400,
        historical_confidence=0.8,
    )
    ownership = OwnershipMap(
        paths={
            "src/main.py": PathOwnership(
                owners=(owner_entry("@alice", 0.4), owner_entry("@carol", 0.4)),
                qualified_owner_count=2,
                decay_warnings=(warning,),
            )
        },
        last_analyzed=NOW,
    )
    git_repo.commit_paths("src/main.py")
    result = detect_drift(git_repo.path, ownership, drift_config())
    assert result.changed == ()
    review = result.reviews[0]
    assert review.path == "/src/**"
    assert review.owners == ("@alice", "@bob")
    assert review.observed_owners == ("@alice", "@carol")
    assert review.decay is True
    assert review.line_number == 2
    assert review.qualified_owner_count == 2
    assert review.drift_type == "stale_declared_owner"
    assert result.notes == (
        (
            "declared ownership without observed expertise: "
            "/src/** @alice @bob (line 2). Review this manual rule."
        ),
    )


def test_a_manual_rule_does_not_hide_a_later_generated_mismatch(git_repo: GitRepo) -> None:
    write_codeowners(
        git_repo.path,
        "# checkowners:generated:start\n"
        "lib/ @bob\n"
        "# checkowners:generated:end\n"
        "# checkowners:manual:start\n"
        "docs/ @security\n"
        "# checkowners:manual:end\n",
    )
    ownership = declared_ownership(
        {
            "docs/a.py": (owner_entry("@alice"),),
            "lib/a.py": (owner_entry("@alice"),),
        }
    )
    git_repo.commit_paths("docs/a.py", "lib/a.py")
    result = detect_drift(git_repo.path, ownership, drift_config())
    assert [entry.path for entry in result.changed] == ["lib/"]
    assert result.reviews[0].path == "docs/"
