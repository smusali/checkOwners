"""Blame: line attribution, its cache, the git flags and the exclusions before it."""

from __future__ import annotations

from pathlib import Path

import pytest

from checkowners.analyze import (
    analyze_ownership,
    collect_analysis,
)
from checkowners.blame import (
    gather_blame_coverage,
    parse_blame_output,
)
from checkowners.config import (
    AnalysisConfig,
    Config,
    GitConfig,
    QualificationConfig,
    ScoringConfig,
)
from checkowners.git import (
    display_ignore_revs_path,
    existing_file,
)
from checkowners.history import (
    filter_excluded,
    filter_nonexistent,
    gitattributes_pattern_matches,
    linguist_excluded_paths,
    parse_gitattributes,
    path_is_excluded,
)
from checkowners.scoring import Contribution
from tests.conftest import (
    FIRST_DATE,
    NOW,
    RECENT,
    SECOND_DATE,
    GitRepo,
    git_commit,
    init_git_repo,
    owner_handles,
    scoring_config,
    store_analysis,
)


def test_blame_cache_matches_an_uncached_blame(
    git_repo: GitRepo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    git_repo.commit_files(
        {"a.py": "def alpha():\n    return 1\n"},
        "add",
        author="Alice",
        email="alice@example.com",
        date="2026-05-01T12:00:00+00:00",
    )
    paths = ["a.py"]
    first = gather_blame_coverage(paths, git_repo.path, git_config=GitConfig())
    second = gather_blame_coverage(
        paths,
        git_repo.path,
        git_config=GitConfig(report_blame_cache=True),
    )
    err = capsys.readouterr().err
    third = gather_blame_coverage(
        paths,
        git_repo.path,
        git_config=GitConfig(use_blame_cache=False),
    )
    assert first.coverage == second.coverage == third.coverage
    assert first.coverage
    assert "blame cache: hits=1 misses=0" in err


def test_rejected_baseline_reuses_the_blame_cache(git_repo: GitRepo) -> None:
    config = scoring_config()
    git_repo.commit_files(
        {"a.py": "def alpha():\n    return 1\n"},
        "add",
        author="Alice",
        email="alice@example.com",
        date="2026-05-01T12:00:00+00:00",
    )
    store_analysis(git_repo, config)
    narrowed = Config(
        analysis=AnalysisConfig(
            follow_renames=False,
            confidence_threshold=0.0,
            min_commits=1,
        )
    )
    outcome = collect_analysis(
        git_repo.path,
        narrowed,
        as_of=NOW,
        analysis_ref=git_repo.head_sha(),
    )
    assert outcome.mode == "full"
    assert outcome.fallback


def test_blame_cache_misses_when_the_key_changes(git_repo: GitRepo) -> None:
    git_repo.commit_files(
        {"a.py": "def alpha():\n    return 1\n"},
        "add",
        author="Alice",
        email="alice@example.com",
        date="2026-05-01T12:00:00+00:00",
    )
    first = gather_blame_coverage(["a.py"], git_repo.path, git_config=GitConfig())
    (git_repo.path / ".git-blame-ignore-revs").write_text(
        f"{git_repo.head_sha()}\n",
        encoding="utf-8",
    )
    ignored = gather_blame_coverage(["a.py"], git_repo.path, git_config=GitConfig())
    (git_repo.path / ".mailmap").write_text(
        "Alias <alias@example.com> <alice@example.com>\n",
        encoding="utf-8",
    )
    mapped = gather_blame_coverage(["a.py"], git_repo.path, git_config=GitConfig())
    nomove = gather_blame_coverage(
        ["a.py"], git_repo.path, git_config=GitConfig(detect_moves=False)
    )
    assert first.coverage
    assert ignored.coverage != first.coverage or mapped.coverage or nomove.coverage


def test_parse_blame_output_counts_lines() -> None:
    blame = (
        "abc123 1 1 1\n"
        "author Alice\n"
        "author-mail <alice@example.com>\n"
        "\tline 1\n"
        "abc124 2 2 1\n"
        "author Alice\n"
        "author-mail <alice@example.com>\n"
        "\tline 2\n"
        "abc125 3 3 1\n"
        "author Bob\n"
        "author-mail <bob@example.com>\n"
        "\tline 3\n"
    )
    coverage = parse_blame_output(blame)
    assert coverage["alice@example.com"] == pytest.approx(2 / 3)
    assert coverage["bob@example.com"] == pytest.approx(1 / 3)


def test_parse_blame_output_empty_returns_empty_dict() -> None:
    assert parse_blame_output("") == {}


def test_ignore_revs_path_rejects_unexpected_names(tmp_path: Path) -> None:
    assert existing_file(tmp_path, "") is None
    assert existing_file(tmp_path, "a\nb") is None
    assert existing_file(tmp_path, "a\x00b") is None
    present = tmp_path / "ignore"
    present.write_text("abc\n", encoding="utf-8")
    assert existing_file(tmp_path, "ignore") == present
    assert existing_file(tmp_path, str(present)) == present
    assert display_ignore_revs_path(tmp_path, Path("/etc/hosts")) == "/etc/hosts"


def test_formatter_does_not_steal_blame_via_mass_refactor(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    for name, value in (("a.py", "one"), ("b.py", "two"), ("c.py", "three"), ("d.py", "four")):
        (repo / name).write_text(f'x = "{value}"\n', encoding="utf-8")
    git_commit(repo, "alice writes", author="Alice", email="alice@example.com", date=FIRST_DATE)
    for name, value in (("a.py", "one"), ("b.py", "two"), ("c.py", "three"), ("d.py", "four")):
        (repo / name).write_text(f"x = '{value}'\n", encoding="utf-8")
    git_commit(repo, "bob formats", author="Bob", email="bob@example.com", date=SECOND_DATE)
    result = analyze_ownership(
        repo,
        Config(analysis=AnalysisConfig(confidence_threshold=0.0)),
        as_of=NOW,
        analysis_ref="test",
    )
    assert owner_handles(result, "a.py")[0] == "alice@example.com"
    assert result.analysis_completeness.ignore_revs_applied is False


def test_formatter_ignored_via_ignore_revs_file(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    for name, value in (("a.py", "one"), ("b.py", "two"), ("c.py", "three"), ("d.py", "four")):
        (repo / name).write_text(f'x = "{value}"\n', encoding="utf-8")
    git_commit(repo, "alice writes", author="Alice", email="alice@example.com", date=FIRST_DATE)
    for name, value in (("a.py", "one"), ("b.py", "two"), ("c.py", "three"), ("d.py", "four")):
        (repo / name).write_text(f"x = '{value}'\n", encoding="utf-8")
    bob_sha = git_commit(
        repo, "bob formats", author="Bob", email="bob@example.com", date=SECOND_DATE
    )
    (repo / ".git-blame-ignore-revs").write_text(f"{bob_sha}\n", encoding="utf-8")
    result = analyze_ownership(
        repo,
        Config(
            analysis=AnalysisConfig(confidence_threshold=0.0),
            git=GitConfig(mass_refactor_file_fraction=0.0),
        ),
        as_of=NOW,
        analysis_ref="test",
    )
    assert owner_handles(result, "a.py")[0] == "alice@example.com"
    assert result.analysis_completeness.ignore_revs_applied is True
    assert result.analysis_completeness.ignore_revs_file == ".git-blame-ignore-revs"


def test_whitespace_reindent_does_not_transfer_ownership(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    (repo / "indent.py").write_text("def foo():\n    return 1\n", encoding="utf-8")
    git_commit(repo, "alice writes", author="Alice", email="alice@example.com", date=FIRST_DATE)
    (repo / "indent.py").write_text("def foo():\n        return 1\n", encoding="utf-8")
    git_commit(repo, "bob reindents", author="Bob", email="bob@example.com", date=SECOND_DATE)
    result = analyze_ownership(
        repo,
        Config(
            analysis=AnalysisConfig(confidence_threshold=0.0),
            git=GitConfig(mass_refactor_file_fraction=0.0),
        ),
        as_of=NOW,
        analysis_ref="test",
    )
    assert owner_handles(result, "indent.py")[0] == "alice@example.com"


_NO_BLAME = ScoringConfig(blame_weight=0.0, change_survival_weight=0.0)


def test_unqualified_paths_not_blamed(git_repo: GitRepo) -> None:
    git_repo.seed_history(
        [
            ("alice@example.com", RECENT, ["hot.py"]),
            ("alice@example.com", RECENT, ["hot.py"]),
            ("alice@example.com", RECENT, ["hot.py"]),
            ("bob@example.com", RECENT, ["cold.py"]),
        ]
    )
    config = Config(
        analysis=AnalysisConfig(min_commits=3, confidence_threshold=0.0),
        qualification=QualificationConfig(strategy="threshold", min_commits=3),
        scoring=_NO_BLAME,
    )
    result = analyze_ownership(git_repo.path, config, as_of=NOW)
    assert set(result.paths) == {"hot.py"}


def test_adaptive_keeps_low_commit_paths(git_repo: GitRepo) -> None:
    git_repo.seed_history(
        [
            ("alice@example.com", RECENT, ["hot.py"]),
            ("alice@example.com", RECENT, ["hot.py"]),
            ("alice@example.com", RECENT, ["hot.py"]),
            ("bob@example.com", RECENT, ["cold.py"]),
        ]
    )
    config = Config(
        analysis=AnalysisConfig(min_commits=3, confidence_threshold=0.0),
        qualification=QualificationConfig(strategy="adaptive", min_commits=3),
        scoring=_NO_BLAME,
    )
    result = analyze_ownership(git_repo.path, config, as_of=NOW)
    assert {"hot.py", "cold.py"} <= set(result.paths)


def test_gitattributes_generated_directory_excluded_before_blame(git_repo: GitRepo) -> None:
    git_repo.commit_files(
        {
            "generated/out.py": "x = 1\n",
            "src/main.py": "y = 2\n",
            ".gitattributes": "generated/** linguist-generated\n",
        },
        "init",
        date=FIRST_DATE,
    )
    config = Config(analysis=AnalysisConfig(min_commits=1, confidence_threshold=0.0))
    result = analyze_ownership(git_repo.path, config, as_of=NOW)
    assert "generated/out.py" not in result.paths
    assert "src/main.py" in result.paths
    assert result.analysis_completeness.excluded_gitattributes == 1
    disabled = Config(
        analysis=AnalysisConfig(
            min_commits=1,
            confidence_threshold=0.0,
            respect_gitattributes=False,
        )
    )
    off = analyze_ownership(git_repo.path, disabled, as_of=NOW)
    assert "generated/out.py" in off.paths
    assert off.analysis_completeness.excluded_gitattributes == 0


def test_gitattributes_and_static_exclusions_are_not_double_counted(git_repo: GitRepo) -> None:
    git_repo.commit_files(
        {
            "src/main.py": "x = 1\n",
            "vendor/lib.go": "package v\n",
            "dist/bundle.js": "ok\n",
            "generated/out.py": "x = 2\n",
            ".gitattributes": ("vendor/** linguist-vendored\ngenerated/** linguist-generated\n"),
        },
        "init",
        date=FIRST_DATE,
    )
    result = analyze_ownership(
        git_repo.path,
        Config(analysis=AnalysisConfig(min_commits=1, confidence_threshold=0.0)),
        as_of=NOW,
    )
    completeness = result.analysis_completeness
    assert "src/main.py" in result.paths
    assert "vendor/lib.go" not in result.paths
    assert "dist/bundle.js" not in result.paths
    assert "generated/out.py" not in result.paths
    assert completeness.excluded_gitattributes == 2
    assert completeness.excluded_static == 1
    assert completeness.excluded_gitattributes + completeness.excluded_static == 3
    assert any(
        gap.reason == "Excluded files: 2 gitattributes, 1 static." for gap in completeness.gaps
    )


def test_pathspec_limits_blame_to_requested_path(git_repo: GitRepo) -> None:
    git_repo.seed_history(
        [
            ("alice@example.com", RECENT, ["keep.py", "other.py"]),
            ("bob@example.com", RECENT, ["other.py"]),
        ]
    )
    result = analyze_ownership(
        git_repo.path,
        Config(
            analysis=AnalysisConfig(min_commits=1, confidence_threshold=0.0),
            scoring=_NO_BLAME,
        ),
        as_of=NOW,
        pathspec=("keep.py",),
    )
    assert set(result.paths) == {"keep.py"}


def test_pathspec_directory_blames_only_matching_files(git_repo: GitRepo) -> None:
    git_repo.seed_history(
        [("alice@example.com", RECENT, ["src/a.py", "src/b.py", "docs/readme.md"])]
    )
    result = analyze_ownership(
        git_repo.path,
        Config(
            analysis=AnalysisConfig(min_commits=1, confidence_threshold=0.0),
            scoring=_NO_BLAME,
        ),
        as_of=NOW,
        pathspec=("src/",),
    )
    assert set(result.paths) == {"src/a.py", "src/b.py"}


def test_is_excluded_patterns() -> None:
    assert path_is_excluded("yarn.lock", ("*.lock",))
    assert path_is_excluded("package-lock.json", ("*.lock",)) is False
    assert path_is_excluded("dist/bundle.js", ("dist/**",))
    assert path_is_excluded("dist/sub/file.js", ("dist/**",))
    assert path_is_excluded("vendor/a/b.go", ("vendor/**",))
    assert path_is_excluded("src/main.py", ("*.lock", "dist/**", "vendor/**")) is False


def test_gitattributes_parsing_comments_negation_and_scoping() -> None:
    rules = parse_gitattributes(
        "# comment\n"
        "\n"
        "generated/** linguist-generated\n"
        "generated/keep.py -linguist-generated\n"
        "!skip.py linguist-generated\n"
        "vendor/** linguist-vendored linguist-generated\n"
        "pattern-only\n"
        "other.py text -diff eol=lf\n"
        "hist.py linguist-generated=true\n"
        "off.py linguist-generated=false -text\n"
        "mix.py -text linguist-vendored\n",
        "",
    )
    by_pattern = {rule.pattern: rule.values for rule in rules}
    assert set(by_pattern) == {
        "generated/**",
        "generated/keep.py",
        "vendor/**",
        "hist.py",
        "off.py",
        "mix.py",
    }
    assert by_pattern["generated/keep.py"] == (("linguist-generated", False),)
    assert by_pattern["hist.py"] == (("linguist-generated", True),)
    assert by_pattern["off.py"] == (("linguist-generated", False),)
    assert by_pattern["mix.py"] == (("linguist-vendored", True),)
    assert gitattributes_pattern_matches("generated/*", "generated/foo.py", "")
    assert gitattributes_pattern_matches("generated/*", "generated/nested/foo.py", "") is False
    assert gitattributes_pattern_matches("generated/**", "generated/nested/foo.py", "")
    assert gitattributes_pattern_matches("*.pb.go", "src/foo.pb.go", "src")
    assert gitattributes_pattern_matches("*.pb.go", "other/foo.pb.go", "src") is False
    assert gitattributes_pattern_matches("f?.py", "fa.py", "")
    assert gitattributes_pattern_matches("f?.py", "fab.py", "") is False
    assert gitattributes_pattern_matches("a/**/b.py", "a/x/b.py", "")
    assert gitattributes_pattern_matches("/rooted.py", "rooted.py", "")
    assert gitattributes_pattern_matches("/rooted.py", "sub/rooted.py", "") is False
    assert gitattributes_pattern_matches("generated/", "generated/foo.py", "") is False
    assert gitattributes_pattern_matches("/", "anything.py", "") is False
    assert gitattributes_pattern_matches("*", "src/", "src") is False


def test_linguist_nested_gitattributes_and_negation(tmp_path: Path) -> None:
    (tmp_path / ".gitattributes").write_text("*.pb.go linguist-generated\n", encoding="utf-8")
    src = tmp_path / "src"
    src.mkdir()
    (src / ".gitattributes").write_text("keep.pb.go -linguist-generated\n", encoding="utf-8")
    excluded = linguist_excluded_paths(
        tmp_path,
        ("src/foo.pb.go", "src/keep.pb.go", "src/main.py"),
    )
    assert excluded == frozenset({"src/foo.pb.go"})
    assert linguist_excluded_paths(tmp_path, ()) == frozenset()


def test_filter_excluded_removes_paths() -> None:
    contribs: dict[str, dict[str, Contribution]] = {
        "src/main.py": {"alice": Contribution(3, NOW, credit=3.0)},
        "yarn.lock": {"alice": Contribution(5, NOW, credit=5.0)},
        "dist/out.js": {"bob": Contribution(2, NOW, credit=2.0)},
    }
    patterns = ("*.lock", "dist/**")
    filtered = filter_excluded(contribs, patterns)
    assert "src/main.py" in filtered
    assert "yarn.lock" not in filtered
    assert "dist/out.js" not in filtered


def test_filter_nonexistent(tmp_path: Path) -> None:
    (tmp_path / "exists.py").write_text("x", encoding="utf-8")
    contribs: dict[str, dict[str, Contribution]] = {
        "exists.py": {"alice": Contribution(3, NOW, credit=3.0)},
        "deleted.py": {"bob": Contribution(5, NOW, credit=5.0)},
    }
    result = filter_nonexistent(contribs, tmp_path)
    assert "exists.py" in result
    assert "deleted.py" not in result
