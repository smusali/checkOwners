"""Match current diffs to historical episodes and attribute reviewers."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from checkowners.config import Config
from checkowners.failures.mine import (
    current_change_edits,
    fingerprint_diff,
    is_test_path,
    language_for,
)
from checkowners.failures.models import (
    AdditionalReviewer,
    EditFingerprint,
    FailureEpisode,
    FailureMatch,
    HistoricalFailuresReport,
    IndexStatus,
    Participant,
)
from checkowners.github import resolve_noreply_handle
from checkowners.identity import bot_identities, is_bot_identity, override_handles
from checkowners.models import ContributorStatus, OwnershipMap
from checkowners.privacy import is_excluded
from checkowners.suggest import BalanceReport, analyze_balance

_INVERSE_FLOOR = 0.28
_STRUCTURAL_FLOOR = 0.5
_TOKEN_FLOOR = 0.4
_UNAVAILABLE: frozenset[ContributorStatus] = frozenset({"former", "bot", "inactive"})


def match_episodes(
    repo_root: Path,
    base: str,
    head: str,
    paths: Sequence[str],
    episodes: Sequence[FailureEpisode],
    config: Config,
) -> tuple[FailureMatch, ...]:
    """Return ranked matches between the current change and `episodes`."""
    edits = current_change_edits(repo_root, base, head, paths)
    current = fingerprint_diff(edits)
    current_paths = tuple(edit.path for edit in edits)
    ranked: list[tuple[tuple[float, float, float, str], FailureMatch]] = []
    for episode in episodes:
        if not _language_compatible(current, episode):
            continue
        if not config.historical_failures.matching.cross_file and not (
            set(current_paths) & set(episode.paths)
        ):
            continue
        inverse = _overlap(current.removed, episode.fingerprint.added) + _overlap(
            current.added, episode.fingerprint.removed
        )
        inverse_score = inverse / 2
        structural = _cue_overlap(current.cues, episode.inverse.cues)
        tests = _test_score(current_paths, episode)
        if not _is_match(current, episode, inverse_score, structural):
            continue
        matching = _matching_edits(current, episode)
        ranked.append(
            (
                (-inverse_score, -structural, -tests, episode.commits[0]),
                FailureMatch(
                    episode_sha=episode.commits[0],
                    parent=episode.parent,
                    source_paths=episode.paths,
                    current_paths=current_paths,
                    tests=episode.tests,
                    inverse_score=round(inverse_score, 4),
                    structural_score=round(structural, 4),
                    test_score=round(tests, 4),
                    evidence_quality=episode.evidence_quality,
                    matching_edits=matching,
                    participants=episode.participants,
                    limitations=_limitations(current, episode),
                    reason=_reason(episode, inverse_score, structural, tests),
                ),
            )
        )
    ranked.sort(key=lambda item: item[0])
    limit = config.historical_failures.max_matches_per_change
    return tuple(item[1] for item in ranked[:limit])


def current_language_status(
    paths: Sequence[str],
    fingerprint: EditFingerprint,
) -> IndexStatus | None:
    """Return `unsupported_language` when the change has no usable tokens."""
    if not paths:
        return "no_matches"
    if fingerprint.added or fingerprint.removed or fingerprint.cues:
        return None
    languages = {language_for(path) for path in paths}
    if languages <= {"text"}:
        return "unsupported_language"
    return "no_matches"


def recommend_from_matches(
    matches: Sequence[FailureMatch],
    config: Config,
    *,
    existing: Sequence[str],
    pr_author: str,
    ownership: OwnershipMap | None,
    review_counts: dict[str, int] | None = None,
) -> tuple[AdditionalReviewer, ...]:
    """Return additional reviewers attributed from `matches`."""
    settings = config.historical_failures.recommendations
    taken = {handle.casefold() for handle in existing}
    if settings.exclude_pr_author and pr_author:
        taken.add(_canonical(pr_author, config).casefold())
        taken.add(pr_author.casefold())
        if pr_author.startswith("@"):
            taken.add(pr_author[1:].casefold())
        else:
            taken.add(f"@{pr_author}".casefold())
    loads = _high_load(ownership, config, review_counts) if settings.respect_review_load else set()
    chosen: list[AdditionalReviewer] = []
    seen: set[str] = set()
    for match in matches:
        candidate = _best_participant(
            match,
            config,
            taken,
            loads,
            settings.respect_contributor_status,
        )
        if candidate is None:
            substitute = _substitute(match, ownership, config, taken, loads)
            if substitute is None:
                continue
            candidate = substitute
        key = candidate.handle.casefold()
        if key in seen:
            continue
        seen.add(key)
        chosen.append(candidate)
        if len(chosen) >= settings.max_additional_reviewers:
            break
    return tuple(chosen)


def historical_payload(report: HistoricalFailuresReport) -> dict[str, object]:
    """Return the JSON object for `report`."""
    return {
        "status": report.status,
        "cutoff": report.cutoff,
        "limitations": list(report.limitations),
        "matches": [
            {
                "episode_sha": match.episode_sha,
                "parent": match.parent,
                "source_paths": list(match.source_paths),
                "current_paths": list(match.current_paths),
                "tests": list(match.tests),
                "inverse_score": match.inverse_score,
                "structural_score": match.structural_score,
                "test_score": match.test_score,
                "evidence_quality": match.evidence_quality,
                "matching_edits": list(match.matching_edits),
                "participants": [
                    {"identity": person.identity, "role": person.role}
                    for person in match.participants
                ],
                "limitations": list(match.limitations),
                "reason": match.reason,
            }
            for match in report.matches
        ],
        "additional_reviewers": [
            {
                "handle": row.handle,
                "role": row.role,
                "reason": row.reason,
                "episode_sha": row.episode_sha,
                "evidence_quality": row.evidence_quality,
            }
            for row in report.additional_reviewers
        ],
    }


def render_historical(report: HistoricalFailuresReport) -> str:
    """Return the text block for `report`."""
    lines = ["", "Historical failure leads:"]
    if report.status != "ok":
        lines.append(f"  {report.status.replace('_', ' ')}")
        lines.extend(f"  {item}" for item in report.limitations)
        return "\n".join(lines) + "\n"
    if not report.additional_reviewers:
        lines.append("  none")
    for row in report.additional_reviewers:
        lines.append(f"  {row.handle}  {row.role}  {row.reason}")
    for match in report.matches:
        tests = ", ".join(match.tests) if match.tests else "none"
        source = ", ".join(match.source_paths)
        current = ", ".join(match.current_paths)
        lines.append(f"  {match.episode_sha[:12]} {source} -> {current}; tests: {tests}")
        if match.matching_edits:
            lines.append(f"    edits: {', '.join(match.matching_edits)}")
        lines.append(f"    {match.reason}")
        for limit in match.limitations:
            lines.append(f"    limit: {limit}")
    return "\n".join(lines) + "\n"


def _is_match(
    current: EditFingerprint,
    episode: FailureEpisode,
    inverse_score: float,
    structural: float,
) -> bool:
    directional = _directional_hit(current.cues, episode.inverse.cues)
    distinctive = _distinctive_overlap(current, episode)
    if directional and structural >= _STRUCTURAL_FLOOR:
        return True
    if directional and inverse_score >= _INVERSE_FLOOR:
        return True
    return bool(distinctive and inverse_score >= _TOKEN_FLOOR and structural >= 0.25)


def _directional_hit(current: Sequence[str], inverted: Sequence[str]) -> bool:
    current_set = set(current)
    inverted_set = set(inverted)
    interesting = {
        cue
        for cue in current_set & inverted_set
        if any(
            token in cue
            for token in (
                "guard:",
                "pred:tenant",
                "bound:retry",
                "scope:lock",
                "scope:transaction",
                "dedup",
                "cmp:",
            )
        )
    }
    return bool(interesting)


def _distinctive_overlap(current: EditFingerprint, episode: FailureEpisode) -> bool:
    current_tokens = set(current.added) | set(current.removed)
    episode_tokens = set(episode.fingerprint.added) | set(episode.fingerprint.removed)
    shared = current_tokens & episode_tokens
    return bool(shared & {"None", "null", "lock", "retry", "tenant", "transaction", "==", "!="})


def _language_compatible(current: EditFingerprint, episode: FailureEpisode) -> bool:
    if current.language in {"mixed", "text"} or episode.fingerprint.language in {"mixed", "text"}:
        return current.language == episode.fingerprint.language or "mixed" in {
            current.language,
            episode.fingerprint.language,
        }
    return current.language == episode.fingerprint.language


def _overlap(left: Sequence[str], right: Sequence[str]) -> float:
    if not left or not right:
        return 0.0
    a = set(left)
    b = set(right)
    union = a | b
    if not union:
        return 0.0
    return len(a & b) / len(union)


def _cue_overlap(left: Sequence[str], right: Sequence[str]) -> float:
    if not left or not right:
        return 0.0
    a = set(left)
    b = set(right)
    union = a | b
    if not union:
        return 0.0
    return len(a & b) / len(union)


def _test_score(current_paths: Sequence[str], episode: FailureEpisode) -> float:
    current_tests = {path for path in current_paths if is_test_path(path)}
    if current_tests & set(episode.tests):
        return 1.0
    stems = {Path(path).stem.removeprefix("test_") for path in episode.paths}
    for path in current_tests:
        stem = Path(path).stem.removeprefix("test_").removesuffix("_test")
        if stem in stems:
            return 0.6
    return 0.0


def _matching_edits(current: EditFingerprint, episode: FailureEpisode) -> tuple[str, ...]:
    shared = sorted(set(current.cues) & set(episode.inverse.cues))
    if shared:
        return tuple(shared[:8])
    tokens = sorted(
        (set(current.removed) & set(episode.fingerprint.added))
        | (set(current.added) & set(episode.fingerprint.removed))
    )
    distinctive = [token for token in tokens if token not in {"ID", "NUM", "(", ")", ",", ":"}]
    return tuple(distinctive[:8])


def _limitations(current: EditFingerprint, episode: FailureEpisode) -> tuple[str, ...]:
    limits = [
        "historical match is a review lead, not a defect prediction",
    ]
    if current.language != "python" or episode.fingerprint.language != "python":
        limits.append("token fingerprint only")
    if set(current.cues).isdisjoint(episode.inverse.cues):
        limits.append("no shared directional cue")
    return tuple(limits)


def _reason(
    episode: FailureEpisode,
    inverse_score: float,
    structural: float,
    tests: float,
) -> str:
    return (
        f"inverse {inverse_score:.2f}, structural {structural:.2f}, "
        f"tests {tests:.2f}, evidence {episode.evidence_quality}"
    )


def _best_participant(
    match: FailureMatch,
    config: Config,
    taken: set[str],
    loads: set[str],
    respect_status: bool,
) -> AdditionalReviewer | None:
    ranked: list[tuple[int, str, Participant]] = []
    role_rank = {
        "fix_author": 0,
        "coauthor": 1,
        "corrective_reviewer": 2,
        "test_author": 3,
        "reporter": 4,
    }
    for person in match.participants:
        handle = _canonical(person.identity, config)
        if not handle or handle.casefold() in taken:
            continue
        if is_bot_identity(handle, bot_identities(config)) or is_bot_identity(
            person.identity, bot_identities(config)
        ):
            continue
        if is_excluded(handle, config.contributors_exclude):
            continue
        if respect_status and _status(handle, config) in _UNAVAILABLE:
            continue
        if handle.casefold() in loads:
            continue
        if person.role == "test_author" and not _also_fixed(match, person.identity):
            continue
        ranked.append((role_rank.get(person.role, 9), handle.casefold(), person))
    if not ranked:
        return None
    ranked.sort(key=lambda item: (item[0], item[1]))
    person = ranked[0][2]
    handle = _canonical(person.identity, config)
    return AdditionalReviewer(
        handle=handle,
        role=person.role,
        reason=f"previously resolved a matching failure in {match.episode_sha[:12]}",
        episode_sha=match.episode_sha,
        evidence_quality=match.evidence_quality,
    )


def _also_fixed(match: FailureMatch, identity: str) -> bool:
    folded = identity.casefold()
    return any(
        person.identity.casefold() == folded and person.role in {"fix_author", "coauthor"}
        for person in match.participants
    )


def _substitute(
    match: FailureMatch,
    ownership: OwnershipMap | None,
    config: Config,
    taken: set[str],
    loads: set[str],
) -> AdditionalReviewer | None:
    if ownership is None:
        return None
    threshold = config.analysis.confidence_threshold
    owners: list[tuple[float, str]] = []
    for path in match.current_paths:
        current = ownership.paths.get(path)
        if current is None:
            continue
        for owner in current.owners:
            handle = owner.handle
            if owner.ownership_score < threshold:
                continue
            if handle.casefold() in taken or handle.casefold() in loads:
                continue
            if is_bot_identity(handle, bot_identities(config)):
                continue
            if owner.contributor_status in _UNAVAILABLE:
                continue
            owners.append((-owner.ownership_score, handle))
    if not owners:
        return None
    owners.sort()
    handle = owners[0][1]
    return AdditionalReviewer(
        handle=handle,
        role="fix_author",
        reason=(f"original fixer unavailable; {handle} independently owns the current paths"),
        episode_sha=match.episode_sha,
        evidence_quality=match.evidence_quality,
    )


def _canonical(identity: str, config: Config) -> str:
    mapped = override_handles(config.identity_overrides)
    found = mapped.get(identity.casefold())
    if found:
        return found
    noreply = resolve_noreply_handle(identity)
    if noreply:
        return noreply
    if identity.startswith("@"):
        return identity
    return identity


def _status(handle: str, config: Config) -> ContributorStatus:
    roster = dict(config.contributor_roster)
    for key, status in roster.items():
        if key.casefold() == handle.casefold():
            return status
        if key.startswith("@") and handle.casefold() == key.casefold():
            return status
    if is_bot_identity(handle, bot_identities(config)):
        return "bot"
    return "unknown"


def _high_load(
    ownership: OwnershipMap | None,
    config: Config,
    review_counts: dict[str, int] | None,
) -> set[str]:
    if ownership is None:
        return set()
    balance: BalanceReport = analyze_balance(
        ownership,
        config,
        review_counts=review_counts,
    )
    return {load.handle.casefold() for load in balance.loads if load.load_band == "high"}
