"""Tests for historical failure episode mining and matching."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from checkowners.config import Config, HistoricalFailuresConfig, load_config
from checkowners.failures import recommend_historical_reviewers
from checkowners.failures.mine import fingerprint_edit, invert_fingerprint
from checkowners.git import head_commit_sha
from checkowners.storage import config_hash, failures_index_path
from tests.clirunner import Cli
from tests.conftest import ALICE, BOB, GitRepo
from tests.json_contract import validate_instance

CAROL = "3+carol@users.noreply.github.com"
AS_OF = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


def _enabled() -> Config:
    return Config(historical_failures=HistoricalFailuresConfig(enabled=True))


def _guarded(name: str) -> str:
    return (
        f"def charge({name}):\n"
        f"    if {name} is None:\n"
        f"        raise ValueError({name!r})\n"
        f"    return {name}.balance\n"
    )


def _unguarded(name: str) -> str:
    return f"def charge({name}):\n    return {name}.balance\n"


def _seed_cross_file(repo: GitRepo) -> str:
    repo.commit_files(
        {
            "src/billing.py": _unguarded("account"),
            "src/refund.py": _guarded("refund"),
        },
        "add billing and refund",
        author="Bob",
        email=BOB,
        date="2026-05-01T12:00:00+00:00",
    )
    fix = repo.commit_files(
        {
            "src/billing.py": _guarded("account"),
            "tests/test_billing.py": (
                "from src.billing import charge\n\n"
                "def test_charge_rejects_missing_account():\n"
                "    try:\n"
                "        charge(None)\n"
                "    except ValueError:\n"
                "        return\n"
                "    raise AssertionError('missing guard')\n"
            ),
        },
        "restore the missing account guard",
        author="Alice",
        email=ALICE,
        date="2026-05-10T12:00:00+00:00",
    )
    repo.commit_files(
        {"src/refund.py": _unguarded("refund")},
        "drop the refund guard",
        author="Carol",
        email=CAROL,
        date="2026-05-20T12:00:00+00:00",
    )
    return fix


def test_cross_file_regression_finds_prior_fixer(git_repo: GitRepo) -> None:
    fix = _seed_cross_file(git_repo)
    report = recommend_historical_reviewers(
        git_repo.path,
        _enabled(),
        ("src/refund.py",),
        base=f"{fix}",
        head="HEAD",
        cutoff=fix,
        as_of=AS_OF,
        existing=("@carol",),
        write_index=True,
    )
    assert report.status == "ok"
    assert report.matches
    assert report.matches[0].episode_sha == fix
    assert "tests/test_billing.py" in report.matches[0].tests
    assert report.additional_reviewers
    assert report.additional_reviewers[0].handle == "@alice"
    assert report.additional_reviewers[0].role == "fix_author"


def test_removed_guard_is_not_a_same_direction_match(git_repo: GitRepo) -> None:
    git_repo.commit_files(
        {"src/billing.py": _unguarded("account")},
        "add billing",
        author="Bob",
        email=BOB,
        date="2026-05-01T12:00:00+00:00",
    )
    fix = git_repo.commit_files(
        {
            "src/billing.py": _guarded("account"),
            "tests/test_billing.py": "def test_guard():\n    assert True\n",
        },
        "restore the missing account guard",
        author="Alice",
        email=ALICE,
        date="2026-05-10T12:00:00+00:00",
    )
    git_repo.commit_files(
        {"src/refund.py": _guarded("refund")},
        "add a refund guard",
        author="Carol",
        email=CAROL,
        date="2026-05-20T12:00:00+00:00",
    )
    report = recommend_historical_reviewers(
        git_repo.path,
        _enabled(),
        ("src/refund.py",),
        base=fix,
        head="HEAD",
        cutoff=fix,
        as_of=AS_OF,
        write_index=False,
    )
    assert report.status == "no_matches"
    assert report.additional_reviewers == ()


def test_misleading_fix_prefix_does_not_create_an_episode(git_repo: GitRepo) -> None:
    git_repo.commit_files(
        {"src/billing.py": "VALUE = 1\n"},
        "add billing",
        author="Bob",
        email=BOB,
        date="2026-05-01T12:00:00+00:00",
    )
    cutoff = git_repo.commit_files(
        {"src/billing.py": "VALUE = 2\n"},
        "fix: rename a constant",
        author="Alice",
        email=ALICE,
        date="2026-05-10T12:00:00+00:00",
    )
    git_repo.commit_files(
        {"src/refund.py": "VALUE = 3\n"},
        "change refund",
        author="Carol",
        email=CAROL,
        date="2026-05-20T12:00:00+00:00",
    )
    report = recommend_historical_reviewers(
        git_repo.path,
        _enabled(),
        ("src/refund.py",),
        base=cutoff,
        head="HEAD",
        cutoff=cutoff,
        as_of=AS_OF,
        write_index=False,
    )
    assert report.status == "no_matches"


def test_refactor_without_corrective_evidence_abstains(git_repo: GitRepo) -> None:
    git_repo.commit_files(
        {"src/billing.py": "def total(items):\n    return sum(items)\n"},
        "add billing",
        author="Bob",
        email=BOB,
        date="2026-05-01T12:00:00+00:00",
    )
    cutoff = git_repo.commit_files(
        {"src/billing.py": "def total(values):\n    return sum(values)\n"},
        "rename items to values",
        author="Alice",
        email=ALICE,
        date="2026-05-10T12:00:00+00:00",
    )
    git_repo.commit_files(
        {"src/refund.py": "def total(rows):\n    return sum(rows)\n"},
        "rename refund rows",
        author="Carol",
        email=CAROL,
        date="2026-05-20T12:00:00+00:00",
    )
    report = recommend_historical_reviewers(
        git_repo.path,
        _enabled(),
        ("src/refund.py",),
        base=cutoff,
        head="HEAD",
        cutoff=cutoff,
        as_of=AS_OF,
        write_index=False,
    )
    assert report.status == "no_matches"


def test_cutoff_hides_later_fixes(git_repo: GitRepo) -> None:
    git_repo.commit_files(
        {"src/billing.py": _unguarded("account"), "src/refund.py": _guarded("refund")},
        "seed",
        author="Bob",
        email=BOB,
        date="2026-05-01T12:00:00+00:00",
    )
    cutoff = git_repo.head_sha()
    git_repo.commit_files(
        {
            "src/billing.py": _guarded("account"),
            "tests/test_billing.py": "def test_guard():\n    assert True\n",
        },
        "later fix",
        author="Alice",
        email=ALICE,
        date="2026-05-25T12:00:00+00:00",
    )
    git_repo.commit_files(
        {"src/refund.py": _unguarded("refund")},
        "drop the refund guard",
        author="Carol",
        email=CAROL,
        date="2026-05-26T12:00:00+00:00",
    )
    report = recommend_historical_reviewers(
        git_repo.path,
        _enabled(),
        ("src/refund.py",),
        base=cutoff,
        head="HEAD",
        cutoff=cutoff,
        as_of=datetime(2026, 5, 2, 12, 0, tzinfo=UTC),
        write_index=False,
    )
    assert report.status == "no_matches"
    assert all(match.episode_sha != git_repo.head_sha() for match in report.matches)


def test_test_only_author_is_not_preferred(git_repo: GitRepo) -> None:
    git_repo.commit_files(
        {"src/billing.py": _unguarded("account"), "src/refund.py": _guarded("refund")},
        "seed",
        author="Bob",
        email=BOB,
        date="2026-05-01T12:00:00+00:00",
    )
    git_repo.commit_files(
        {"src/billing.py": _guarded("account")},
        "restore the account guard after a regression",
        author="Alice",
        email=ALICE,
        date="2026-05-10T12:00:00+00:00",
    )
    git_repo.commit_files(
        {"tests/test_billing.py": "def test_guard():\n    assert True\n"},
        "add a regression test",
        author="Dana",
        email="4+dana@users.noreply.github.com",
        date="2026-05-11T12:00:00+00:00",
    )
    cutoff = git_repo.head_sha()
    git_repo.commit_files(
        {"src/refund.py": _unguarded("refund")},
        "drop the refund guard",
        author="Carol",
        email=CAROL,
        date="2026-05-20T12:00:00+00:00",
    )
    report = recommend_historical_reviewers(
        git_repo.path,
        _enabled(),
        ("src/refund.py",),
        base=cutoff,
        head="HEAD",
        cutoff=cutoff,
        as_of=AS_OF,
        write_index=False,
    )
    handles = {row.handle for row in report.additional_reviewers}
    assert "@dana" not in handles
    if report.additional_reviewers:
        assert report.additional_reviewers[0].handle == "@alice"


def test_coauthor_alias_bot_and_departed_are_filtered(git_repo: GitRepo) -> None:
    git_repo.write_mailmap("Alice <1+alice@users.noreply.github.com> <alias@example.com>\n")
    git_repo.commit_files(
        {"src/billing.py": _unguarded("account"), "src/refund.py": _guarded("refund")},
        "seed",
        author="Bob",
        email=BOB,
        date="2026-05-01T12:00:00+00:00",
    )
    git_repo.write("src/billing.py", _guarded("account"))
    git_repo.write("tests/test_billing.py", "def test_guard():\n    assert True\n")
    cutoff = git_repo.coauthored_commit(
        "restore the account guard",
        author="Alice",
        email="alias@example.com",
        date="2026-05-10T12:00:00+00:00",
        coauthor="Bob",
        coemail=BOB,
    )
    git_repo.commit_files(
        {"src/refund.py": _unguarded("refund")},
        "drop the refund guard",
        author="Carol",
        email=CAROL,
        date="2026-05-20T12:00:00+00:00",
    )
    config = Config(
        historical_failures=HistoricalFailuresConfig(enabled=True),
        contributor_roster=(("@alice", "former"),),
    )
    report = recommend_historical_reviewers(
        git_repo.path,
        config,
        ("src/refund.py",),
        base=cutoff,
        head="HEAD",
        cutoff=cutoff,
        as_of=AS_OF,
        write_index=False,
    )
    assert all(row.handle != "@alice" for row in report.additional_reviewers)


def test_pr_author_and_existing_reviewers_are_excluded(git_repo: GitRepo) -> None:
    fix = _seed_cross_file(git_repo)
    report = recommend_historical_reviewers(
        git_repo.path,
        _enabled(),
        ("src/refund.py",),
        base=fix,
        head="HEAD",
        cutoff=fix,
        as_of=AS_OF,
        existing=("@alice",),
        pr_author="alice",
        write_index=False,
    )
    assert all(row.handle != "@alice" for row in report.additional_reviewers)


def test_bot_author_is_not_recommended(git_repo: GitRepo) -> None:
    git_repo.commit_files(
        {"src/billing.py": _unguarded("account"), "src/refund.py": _guarded("refund")},
        "seed",
        author="Bob",
        email=BOB,
        date="2026-05-01T12:00:00+00:00",
    )
    cutoff = git_repo.commit_files(
        {
            "src/billing.py": _guarded("account"),
            "tests/test_billing.py": "def test_guard():\n    assert True\n",
        },
        "restore the missing account guard",
        author="dependabot[bot]",
        email="dependabot[bot]@users.noreply.github.com",
        date="2026-05-10T12:00:00+00:00",
    )
    git_repo.commit_files(
        {"src/refund.py": _unguarded("refund")},
        "drop the refund guard",
        author="Carol",
        email=CAROL,
        date="2026-05-20T12:00:00+00:00",
    )
    report = recommend_historical_reviewers(
        git_repo.path,
        _enabled(),
        ("src/refund.py",),
        base=cutoff,
        head="HEAD",
        cutoff=cutoff,
        as_of=AS_OF,
        write_index=False,
    )
    assert all("bot" not in row.handle for row in report.additional_reviewers)


def test_empty_history_and_unsupported_language(git_repo: GitRepo) -> None:
    empty = recommend_historical_reviewers(
        git_repo.path,
        _enabled(),
        ("missing.py",),
        base="HEAD",
        head="HEAD",
        cutoff="HEAD",
        as_of=AS_OF,
        write_index=False,
    )
    assert empty.status in {"insufficient_history", "no_matches", "index_failed"}
    git_repo.commit_files(
        {"notes.txt": "hello\n"},
        "add notes",
        author="Alice",
        email=ALICE,
        date="2026-05-01T12:00:00+00:00",
    )
    cutoff = git_repo.head_sha()
    git_repo.commit_files(
        {"notes.txt": "hello world\n"},
        "edit notes",
        author="Bob",
        email=BOB,
        date="2026-05-02T12:00:00+00:00",
    )
    report = recommend_historical_reviewers(
        git_repo.path,
        _enabled(),
        ("notes.txt",),
        base=cutoff,
        head="HEAD",
        cutoff=cutoff,
        as_of=AS_OF,
        write_index=False,
    )
    assert report.status in {"no_matches", "unsupported_language"}


def test_index_replays_deterministically(git_repo: GitRepo, tmp_path: Path) -> None:
    fix = _seed_cross_file(git_repo)
    first = recommend_historical_reviewers(
        git_repo.path,
        _enabled(),
        ("src/refund.py",),
        base=fix,
        head="HEAD",
        cutoff=fix,
        as_of=AS_OF,
        write_index=True,
    )
    second = recommend_historical_reviewers(
        git_repo.path,
        _enabled(),
        ("src/refund.py",),
        base=fix,
        head="HEAD",
        cutoff=fix,
        as_of=AS_OF,
        write_index=True,
    )
    assert first == second
    assert failures_index_path(git_repo.path).is_file()
    assert tmp_path.exists()


def test_ownership_config_hash_ignores_historical_failures() -> None:
    baseline = Config()
    enabled = Config(historical_failures=HistoricalFailuresConfig(enabled=True))
    assert config_hash(baseline) == config_hash(enabled)


def test_guard_fingerprint_keeps_direction() -> None:
    added = fingerprint_edit(
        "src/billing.py",
        _unguarded("account"),
        _guarded("account"),
        ("    if account is None:", "        raise ValueError('account')"),
        (),
    )
    removed = fingerprint_edit(
        "src/refund.py",
        _guarded("refund"),
        _unguarded("refund"),
        (),
        ("    if refund is None:", "        raise ValueError('refund')"),
    )
    assert any(cue.startswith("+") and "guard" in cue for cue in added.cues)
    assert any(cue.startswith("-") and "guard" in cue for cue in removed.cues)
    inverted = invert_fingerprint(added)
    assert set(inverted.cues) & set(removed.cues)


def test_load_config_reads_historical_failures(tmp_path: Path) -> None:
    config_dir = tmp_path / ".github"
    config_dir.mkdir()
    (config_dir / "checkowners.yml").write_text(
        "historical_failures:\n  enabled: true\n  lookback_days: 30\n",
        encoding="utf-8",
    )
    loaded = load_config(tmp_path)
    assert loaded.historical_failures.enabled is True
    assert loaded.historical_failures.lookback_days == 30
    assert loaded.historical_failures.matching.strategy == "structural"


def test_cli_historical_flag_requires_diff(cli: Cli) -> None:
    result = cli.run("suggest", "--historical-failures")
    assert result.exit_code != 0


def test_cli_suggest_diff_without_flag_omits_historical(cli: Cli) -> None:
    payload = cli.json("suggest", "--diff", "HEAD~1...HEAD")
    assert "historical_failures" not in payload.data
    validate_instance("change", payload.data)


def test_cli_suggest_historical_emits_section(
    git_repo: GitRepo,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_cross_file(git_repo)
    monkeypatch.chdir(git_repo.path)
    cli = Cli(repo=git_repo, runner=CliRunner())
    payload = cli.json("suggest", "--diff", "HEAD~1...HEAD", "--historical-failures")
    assert "historical_failures" in payload.data
    validate_instance("change", payload.data)
    historical = payload.child("historical_failures")
    assert historical["status"] in {
        "ok",
        "no_matches",
        "insufficient_history",
        "unsupported_language",
        "index_failed",
    }


def test_github_action_historical_section(
    git_repo: GitRepo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fix = _seed_cross_file(git_repo)
    git_repo.write(".github/CODEOWNERS", "* @alice\n")
    git_repo.commit("declare owners", author="Alice", email=ALICE, date="2026-05-21T12:00:00+00:00")
    event = tmp_path / "event.json"
    event.write_text(
        f'{{"pull_request": {{"base": {{"sha": "{fix}"}}, "user": {{"login": "carol"}}}}}}',
        encoding="utf-8",
    )
    output = tmp_path / "reports"
    monkeypatch.chdir(git_repo.path)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("CHECKOWNERS_OUTPUT_DIR", str(output))
    cli = Cli(repo=git_repo, runner=CliRunner())
    result = cli.run(
        "github-action",
        "--no-fail-on-drift",
        "--historical-failures",
        "--output-dir",
        str(output),
    )
    assert result.exit_code in {0, 3}, result.output
    written = output / "historical_failures.json"
    assert written.is_file()
    report = (output / "checkowners-report.md").read_text(encoding="utf-8")
    assert "Historical failure leads" in report
    assert head_commit_sha(git_repo.path)
