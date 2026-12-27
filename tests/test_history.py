"""Git history: log parsing, co-authors, mailmap, renames and change survival."""

from __future__ import annotations

import os
import subprocess
import time
from datetime import timedelta
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from checkowners.analyze import analyze_ownership
from checkowners.blame import gather_blame_coverage
from checkowners.config import (
    AnalysisConfig,
    Config,
    GitConfig,
)
from checkowners.history import (
    RawCommit,
    aggregate_contributions,
    author_index,
    cap_mechanical_authors,
    current_commits,
    follow_path,
    get_commit_history,
    parse_log_output,
)
from checkowners.models import (
    ConfiguredMergeStrategy,
    OwnerEntry,
    OwnershipMap,
)
from checkowners.scoring import Contribution
from tests.conftest import (
    FIRST_DATE,
    NOW,
    OLD,
    RECENT,
    SECOND_DATE,
    THIRD_DATE,
    GitRepo,
    git_commit,
    init_git_repo,
    owner_handles,
    scoring_config,
)


def _owner(ownership: OwnershipMap, path: str, handle: str) -> OwnerEntry:
    return next(owner for owner in ownership.paths[path].owners if owner.handle == handle)


def test_aggregate_contributions_takes_latest_timestamp() -> None:
    commits = [
        RawCommit("alice@example.com", OLD, ("a.py",)),
        RawCommit("alice@example.com", RECENT, ("a.py",)),
        RawCommit("bob@example.com", OLD, ("a.py",)),
    ]
    result = aggregate_contributions(commits)
    assert result["a.py"]["alice@example.com"].commits == 2
    assert result["a.py"]["alice@example.com"].last_commit == RECENT
    assert result["a.py"]["bob@example.com"].commits == 1


def test_get_commit_history_subprocess_error(tmp_path: Path) -> None:
    with pytest.raises(subprocess.CalledProcessError):
        get_commit_history(tmp_path, NOW - timedelta(days=180), NOW)


def test_parse_log_output_empty() -> None:
    assert parse_log_output("") == []
    assert parse_log_output("  \n  ") == []


def test_parse_log_output_skips_missing_timestamp() -> None:
    raw = "COMMIT_START\nalice@example.com\nnot-a-timestamp\nfile.py\n"
    assert parse_log_output(raw) == []
    short = "COMMIT_START\nalice@example.com\n"
    assert parse_log_output(short) == []
    no_files = "COMMIT_START\nalice@example.com\n2026-05-28T12:00:00+00:00\n"
    assert parse_log_output(no_files) == []


def test_rename_keeps_history_on_the_current_path(git_repo: GitRepo) -> None:
    git_repo.commit_files(
        {"src/api/billing.py": "amount = 1\n"},
        "create",
        author="Alice",
        email="alice@example.com",
        date="2026-05-01T12:00:00+00:00",
    )
    git_repo.write("src/api/billing.py", "amount = 2\n")
    git_repo.commit(
        "edit",
        author="Alice",
        email="alice@example.com",
        date="2026-05-02T12:00:00+00:00",
    )
    git_repo.rename("src/api/billing.py", "services/payments/billing.py")
    git_repo.commit(
        "rename",
        author="Bob",
        email="bob@example.com",
        date="2026-05-03T12:00:00+00:00",
    )
    git_repo.write("services/payments/billing.py", "amount = 3\n")
    git_repo.commit(
        "edit again",
        author="Bob",
        email="bob@example.com",
        date="2026-05-04T12:00:00+00:00",
    )
    ownership = analyze_ownership(
        git_repo.path,
        scoring_config(),
        as_of=NOW,
        analysis_ref=git_repo.head_sha(),
    )
    handles = {owner.handle for owner in ownership.paths["services/payments/billing.py"].owners}
    assert "alice@example.com" in handles
    assert "src/api/billing.py" not in ownership.paths


def test_full_rewrite_supersedes_the_original_author(git_repo: GitRepo) -> None:
    git_repo.commit_files(
        {"src/pay.py": "a = 1\nb = 2\n"},
        "create",
        author="Alice",
        email="alice@example.com",
        date="2026-05-01T12:00:00+00:00",
    )
    git_repo.write("src/pay.py", "x = 9\ny = 8\n")
    git_repo.commit(
        "replace",
        author="Bob",
        email="bob@example.com",
        date="2026-05-02T12:00:00+00:00",
    )
    ownership = analyze_ownership(
        git_repo.path,
        Config(
            analysis=AnalysisConfig(confidence_threshold=0.0, min_commits=1),
            git=GitConfig(mass_refactor_file_fraction=0.0),
        ),
        as_of=NOW,
        analysis_ref=git_repo.head_sha(),
    )
    alice = _owner(ownership, "src/pay.py", "alice@example.com")
    breakdown = alice.score_breakdown
    freshness = alice.freshness
    assert breakdown is not None
    assert freshness is not None
    assert breakdown.change_survival.available
    assert breakdown.change_survival.score == pytest.approx(0.0, abs=0.05)
    assert freshness.status == "superseded"


def test_untouched_file_keeps_full_survival(git_repo: GitRepo) -> None:
    git_repo.commit_files(
        {"src/stay.py": "a = 1\n"},
        "create",
        author="Alice",
        email="alice@example.com",
        date="2026-05-01T12:00:00+00:00",
    )
    ownership = analyze_ownership(
        git_repo.path,
        Config(
            analysis=AnalysisConfig(confidence_threshold=0.0, min_commits=1),
            git=GitConfig(mass_refactor_file_fraction=0.0),
        ),
        as_of=NOW,
        analysis_ref=git_repo.head_sha(),
    )
    alice = _owner(ownership, "src/stay.py", "alice@example.com")
    breakdown = alice.score_breakdown
    freshness = alice.freshness
    assert breakdown is not None
    assert freshness is not None
    assert breakdown.change_survival.score == pytest.approx(1.0, abs=0.05)
    assert freshness.status == "stable"


def test_rename_keeps_change_survival(git_repo: GitRepo) -> None:
    git_repo.commit_files(
        {"src/old.py": "a = 1\nb = 2\n"},
        "create",
        author="Alice",
        email="alice@example.com",
        date="2026-05-20T12:00:00+00:00",
    )
    git_repo.rename("src/old.py", "src/new.py")
    git_repo.commit(
        "rename",
        author="Bob",
        email="bob@example.com",
        date="2026-05-21T12:00:00+00:00",
    )
    git_repo.write("src/new.py", "a = 1\nb = 2\nc = 3\n")
    git_repo.commit(
        "append",
        author="Bob",
        email="bob@example.com",
        date="2026-05-22T12:00:00+00:00",
    )
    ownership = analyze_ownership(
        git_repo.path,
        Config(
            analysis=AnalysisConfig(confidence_threshold=0.0, min_commits=1),
            git=GitConfig(mass_refactor_file_fraction=0.0),
        ),
        as_of=NOW,
        analysis_ref=git_repo.head_sha(),
    )
    alice = _owner(ownership, "src/new.py", "alice@example.com")
    breakdown = alice.score_breakdown
    freshness = alice.freshness
    assert breakdown is not None
    assert freshness is not None
    assert breakdown.change_survival.score == pytest.approx(1.0, abs=0.05)
    assert freshness.status == "stable"


def test_directory_rename_keeps_every_file(git_repo: GitRepo) -> None:
    for index in range(300):
        git_repo.write(f"old/file_{index}.py", f"value = {index}\n")
    git_repo.commit(
        "seed directory",
        author="Alice",
        email="alice@example.com",
        date="2026-05-01T12:00:00+00:00",
    )
    git_repo.rename("old", "new")
    git_repo.commit(
        "rename directory",
        author="Bob",
        email="bob@example.com",
        date="2026-05-02T12:00:00+00:00",
    )
    started = time.perf_counter()
    history = get_commit_history(
        git_repo.path,
        None,
        NOW,
        follow_renames=True,
        rename_similarity=50,
    )
    elapsed = time.perf_counter() - started
    assert elapsed < 10
    assert any(move.kind == "D" for moves in history.moves.values() for move in moves)
    contributions = aggregate_contributions(current_commits(history))
    for index in range(300):
        authors = contributions[f"new/file_{index}.py"]
        assert authors["alice@example.com"].commits >= 1


def test_copy_inherits_history_only_when_the_source_changes(git_repo: GitRepo) -> None:
    body = "".join(f"line = {index}\n" for index in range(20))
    git_repo.commit_files(
        {"src.py": body},
        "create",
        author="Alice",
        email="alice@example.com",
        date="2026-05-01T12:00:00+00:00",
    )
    git_repo.write("src.py", body + "line = extra\n")
    git_repo.copy("src.py", "copied.py")
    git_repo.commit(
        "copy and edit source",
        author="Bob",
        email="bob@example.com",
        date="2026-05-02T12:00:00+00:00",
    )
    git_repo.copy("src.py", "plain.py")
    git_repo.commit(
        "copy untouched source",
        author="Bob",
        email="bob@example.com",
        date="2026-05-03T12:00:00+00:00",
    )
    history = get_commit_history(git_repo.path, None, NOW, follow_renames=True)
    contributions = aggregate_contributions(current_commits(history))
    assert contributions["copied.py"]["alice@example.com"].commits >= 1
    assert contributions["src.py"]["alice@example.com"].commits >= 1
    assert "alice@example.com" not in contributions["plain.py"]


def test_follow_renames_false_keeps_literal_paths(git_repo: GitRepo) -> None:
    git_repo.commit_files(
        {"foo.py": "value = 1\n"},
        "create",
        author="Alice",
        email="alice@example.com",
        date="2026-05-01T12:00:00+00:00",
    )
    git_repo.rename("foo.py", "bar.py")
    git_repo.commit(
        "rename",
        author="Bob",
        email="bob@example.com",
        date="2026-05-02T12:00:00+00:00",
    )
    config = Config(
        analysis=AnalysisConfig(follow_renames=False, min_commits=1, confidence_threshold=0.0)
    )
    ownership = analyze_ownership(
        git_repo.path,
        config,
        as_of=NOW,
        analysis_ref=git_repo.head_sha(),
    )
    handles = {owner.handle for owner in ownership.paths["bar.py"].owners}
    assert handles == {"bob@example.com"}


@given(
    st.lists(
        st.text(alphabet="abc", min_size=1, max_size=3),
        min_size=1,
        max_size=6,
        unique=True,
    )
)
def test_lineage_follow_stops(names: list[str]) -> None:
    forward = {names[index]: names[index + 1] for index in range(len(names) - 1)}
    assert follow_path(names[0], forward) == names[-1]
    if len(names) > 1:
        forward[names[-1]] = names[0]
        assert follow_path(names[0], forward) in set(names)


def test_moved_file_keeps_original_author(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    (repo / "a.py").write_text(
        "def compute_total(items):\n    return sum(item.amount for item in items)\n",
        encoding="utf-8",
    )
    git_commit(repo, "alice writes", author="Alice", email="alice@example.com", date=FIRST_DATE)
    (repo / "b.py").write_text(
        "def compute_total(items):\n    return sum(item.amount for item in items)\n",
        encoding="utf-8",
    )
    (repo / "a.py").unlink()
    git_commit(repo, "bob moves", author="Bob", email="bob@example.com", date=SECOND_DATE)
    blame = gather_blame_coverage(["b.py"], repo)
    assert blame.coverage["b.py"].get("alice@example.com", 0.0) > 0.5


def test_mailmap_collapses_three_addresses(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    target = repo / "owned.py"
    target.write_text("v1\n", encoding="utf-8")
    git_commit(repo, "work", author="Alice", email="alice@work.com", date=FIRST_DATE)
    target.write_text("v2\n", encoding="utf-8")
    git_commit(repo, "home", author="Alice", email="alice@home.com", date=SECOND_DATE)
    target.write_text("v3\n", encoding="utf-8")
    git_commit(repo, "old", author="Alice", email="alice@old.com", date=THIRD_DATE)
    (repo / ".mailmap").write_text(
        "Alice Example <alice@example.com> <alice@work.com>\n"
        "Alice Example <alice@example.com> <alice@home.com>\n"
        "Alice Example <alice@example.com> <alice@old.com>\n",
        encoding="utf-8",
    )
    base = Config(
        analysis=AnalysisConfig(confidence_threshold=0.0),
        git=GitConfig(mass_refactor_file_fraction=0.0),
    )
    merged = analyze_ownership(repo, base, as_of=NOW, analysis_ref="test")
    assert owner_handles(merged, "owned.py") == ["alice@example.com"]
    assert merged.paths["owned.py"].qualified_owner_count == 1
    assert merged.analysis_completeness.mailmap_applied is True
    assert merged.analysis_completeness.mailmap_file == ".mailmap"

    raw = analyze_ownership(
        repo,
        Config(
            analysis=AnalysisConfig(confidence_threshold=0.0),
            git=GitConfig(mass_refactor_file_fraction=0.0, use_mailmap=False),
        ),
        as_of=NOW,
        analysis_ref="test",
    )
    assert set(owner_handles(raw, "owned.py")) == {
        "alice@work.com",
        "alice@home.com",
        "alice@old.com",
    }
    assert raw.paths["owned.py"].qualified_owner_count == 3
    assert raw.analysis_completeness.mailmap_applied is False


def _credit_config(
    *,
    count_co_authors: bool = True,
    co_author_weight: float = 1.0,
    merge_strategy: ConfiguredMergeStrategy = "auto",
) -> Config:
    return Config(
        analysis=AnalysisConfig(min_commits=1, confidence_threshold=0.0),
        git=GitConfig(
            mass_refactor_file_fraction=0.0,
            count_co_authors=count_co_authors,
            co_author_weight=co_author_weight,
            merge_strategy=merge_strategy,
        ),
    )


def _git(repo: Path, args: list[str], *, date: str | None = None) -> None:
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "HOME": str(repo),
        "XDG_CONFIG_HOME": str(repo),
    }
    if date is not None:
        env["GIT_AUTHOR_NAME"] = "Merger"
        env["GIT_AUTHOR_EMAIL"] = "merger@example.com"
        env["GIT_AUTHOR_DATE"] = date
        env["GIT_COMMITTER_NAME"] = "Merger"
        env["GIT_COMMITTER_EMAIL"] = "merger@example.com"
        env["GIT_COMMITTER_DATE"] = date
    subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )


def test_coauthor_trailers_credit_authors(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    (repo / "zero.py").write_text("v = 0\n", encoding="utf-8")
    git_commit(repo, "zero trailers", author="Alice", email="alice@example.com", date=FIRST_DATE)
    (repo / "one.py").write_text("v = 1\n", encoding="utf-8")
    git_commit(
        repo,
        "one trailer\n\nCo-authored-by: Bob <bob@example.com>",
        author="Alice",
        email="alice@example.com",
        date=SECOND_DATE,
    )
    (repo / "two.py").write_text("v = 2\n", encoding="utf-8")
    git_commit(
        repo,
        (
            "two trailers\n\n"
            "Co-authored-by: Bob <bob@example.com>\n"
            "Co-authored-by: Carol <carol@example.com>\n"
            "Co-authored-by: Bob <bob@example.com>"
        ),
        author="Alice",
        email="alice@example.com",
        date=THIRD_DATE,
    )
    (repo / "bad.py").write_text("v = 3\n", encoding="utf-8")
    git_commit(
        repo,
        (
            "malformed\n\n"
            "Co-authored-by: not an email\n"
            "Co-authored-by: Dana <dana@example.com>\n"
            "Co-authored-by: <missing-at>"
        ),
        author="Alice",
        email="alice@example.com",
        date="2026-05-04T12:00:00+00:00",
    )
    result = analyze_ownership(repo, _credit_config(), as_of=NOW, analysis_ref="test")
    assert result.analysis_completeness.merge_strategy == "rebase"
    assert result.analysis_completeness.co_author_count == 4
    assert owner_handles(result, "zero.py") == ["alice@example.com"]
    assert set(owner_handles(result, "one.py")) == {"alice@example.com", "bob@example.com"}
    assert set(owner_handles(result, "two.py")) == {
        "alice@example.com",
        "bob@example.com",
        "carol@example.com",
    }
    assert set(owner_handles(result, "bad.py")) == {"alice@example.com", "dana@example.com"}

    full = {owner.handle: owner for owner in result.paths["one.py"].owners}
    weighed = analyze_ownership(
        repo,
        _credit_config(co_author_weight=0.5),
        as_of=NOW,
        analysis_ref="test",
    )
    half = {owner.handle: owner for owner in weighed.paths["one.py"].owners}
    full_bob = full["bob@example.com"].score_breakdown
    half_bob = half["bob@example.com"].score_breakdown
    full_alice = full["alice@example.com"].score_breakdown
    half_alice = half["alice@example.com"].score_breakdown
    assert full_bob is not None
    assert half_bob is not None
    assert full_alice is not None
    assert half_alice is not None
    assert half_bob.frequency.score < full_bob.frequency.score
    assert half_alice.frequency.score == pytest.approx(full_alice.frequency.score)

    author_only = analyze_ownership(
        repo,
        _credit_config(count_co_authors=False),
        as_of=NOW,
        analysis_ref="test",
    )
    assert owner_handles(author_only, "one.py") == ["alice@example.com"]
    assert owner_handles(author_only, "two.py") == ["alice@example.com"]
    assert author_only.analysis_completeness.co_author_count == 0

    mapped = init_git_repo(tmp_path / "mapped")
    (mapped / "pair.py").write_text("v = 1\n", encoding="utf-8")
    git_commit(mapped, "bob writes", author="Bob", email="bob@example.com", date=FIRST_DATE)
    (mapped / "pair.py").write_text("v = 2\n", encoding="utf-8")
    git_commit(
        mapped,
        "alice with bob home\n\nCo-authored-by: Bob Home <bob@home.example>",
        author="Alice",
        email="alice@example.com",
        date=SECOND_DATE,
    )
    (mapped / ".mailmap").write_text(
        "Bob <bob@example.com> <bob@home.example>\n",
        encoding="utf-8",
    )
    git_commit(mapped, "mailmap", author="Alice", email="alice@example.com", date=THIRD_DATE)
    collapsed = analyze_ownership(mapped, _credit_config(), as_of=NOW, analysis_ref="test")
    handles = owner_handles(collapsed, "pair.py")
    assert "bob@example.com" in handles
    assert "bob@home.example" not in handles


def test_squash_and_merge_histories_differ(tmp_path: Path) -> None:
    merged = init_git_repo(tmp_path / "merge")
    (merged / "a.py").write_text("a = 1\n", encoding="utf-8")
    git_commit(merged, "alice adds a", author="Alice", email="alice@example.com", date=FIRST_DATE)
    _git(merged, ["checkout", "-b", "feature"])
    (merged / "b.py").write_text("b = 1\n", encoding="utf-8")
    git_commit(merged, "bob adds b", author="Bob", email="bob@example.com", date=SECOND_DATE)
    _git(merged, ["checkout", "main"])
    _git(
        merged,
        ["merge", "--no-ff", "-m", "Merge branch feature", "feature"],
        date=THIRD_DATE,
    )
    squashed = init_git_repo(tmp_path / "squash")
    (squashed / "a.py").write_text("a = 1\n", encoding="utf-8")
    (squashed / "b.py").write_text("b = 1\n", encoding="utf-8")
    git_commit(
        squashed,
        "Add files (#7)\n\nCo-authored-by: Bob <bob@example.com>",
        author="Alice",
        email="alice@example.com",
        date=FIRST_DATE,
    )
    config = _credit_config()
    merge_result = analyze_ownership(merged, config, as_of=NOW, analysis_ref="test")
    squash_result = analyze_ownership(squashed, config, as_of=NOW, analysis_ref="test")
    assert merge_result.analysis_completeness.merge_strategy == "merge"
    assert merge_result.analysis_completeness.co_author_count == 0
    assert owner_handles(merge_result, "a.py") == ["alice@example.com"]
    assert owner_handles(merge_result, "b.py") == ["bob@example.com"]
    assert squash_result.analysis_completeness.merge_strategy == "squash"
    assert squash_result.analysis_completeness.co_author_count == 1
    assert set(owner_handles(squash_result, "a.py")) == {"alice@example.com", "bob@example.com"}
    assert set(owner_handles(squash_result, "b.py")) == {"alice@example.com", "bob@example.com"}
    squash_owners = {owner.handle: owner for owner in squash_result.paths["a.py"].owners}
    alice = squash_owners["alice@example.com"].score_breakdown
    bob = squash_owners["bob@example.com"].score_breakdown
    assert alice is not None
    assert bob is not None
    assert alice.blame.available is True
    assert alice.blame.score == pytest.approx(1.0)
    assert bob.blame.available is True
    assert bob.blame.score == pytest.approx(0.0)
    forced = analyze_ownership(
        merged,
        _credit_config(merge_strategy="rebase"),
        as_of=NOW,
        analysis_ref="test",
    )
    assert forced.analysis_completeness.merge_strategy == "rebase"


def test_author_index_skips_blank_fields_and_caps_only_mechanical_authors() -> None:
    indexed = author_index(
        [
            RawCommit(author="ada@x.com", timestamp=NOW, files=("a.py",)),
            RawCommit(
                author="ada@x.com",
                timestamp=NOW,
                files=("a.py",),
                sha="abc",
                author_name="Ada",
                subject="bump deps",
            ),
        ]
    )
    assert indexed.shas == {"ada@x.com": "abc"}
    assert indexed.names == {"ada@x.com": ("Ada",)}
    commits = [
        RawCommit(author="bot@x.com", timestamp=NOW, files=("a.py",), subject="bump deps")
        for _ in range(20)
    ]
    commits.append(RawCommit(author="ada@x.com", timestamp=NOW, files=("a.py",), subject="fix"))
    capped = cap_mechanical_authors(
        {
            "a.py": {
                "bot@x.com": Contribution(commits=20, last_commit=NOW, credit=20.0),
                "ada@x.com": Contribution(commits=1, last_commit=NOW, credit=4.0),
            }
        },
        commits,
    )
    assert capped["a.py"]["bot@x.com"].credit == 1.0
    assert capped["a.py"]["ada@x.com"].credit == 4.0
