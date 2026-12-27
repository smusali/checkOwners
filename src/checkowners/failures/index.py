"""Versioned on-disk index of historical failure episodes."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from checkowners import __version__
from checkowners.config import Config
from checkowners.failures.mine import mine_episodes
from checkowners.failures.models import (
    INDEX_VERSION,
    EditFingerprint,
    EpisodeLink,
    FailureEpisode,
    LinkKind,
    Participant,
    ParticipantRole,
)
from checkowners.git import is_ancestor, is_shallow_repository
from checkowners.storage import (
    failures_index_path,
    read_json_file,
    repository_identity,
    write_json_file,
)

MAX_INDEX_BYTES = 8 * 1024 * 1024


def index_config_hash(config: Config) -> str:
    """Return a hash of the fingerprint and evidence settings."""
    payload = {
        "lookback_days": config.historical_failures.lookback_days,
        "matching": asdict(config.historical_failures.matching),
        "evidence": asdict(config.historical_failures.evidence),
        "follow_renames": config.analysis.follow_renames,
        "rename_similarity": config.analysis.rename_similarity,
        "use_mailmap": config.git.use_mailmap,
        "count_co_authors": config.git.count_co_authors,
        "index_version": INDEX_VERSION,
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


def load_or_build_index(
    repo_root: Path,
    config: Config,
    cutoff: str,
    as_of: datetime,
    *,
    write: bool,
) -> tuple[tuple[FailureEpisode, ...], str]:
    """Return episodes for `cutoff` and an empty error string, or an error status."""
    if is_shallow_repository(repo_root):
        return (), "insufficient_history"
    try:
        stored = _read_valid(repo_root, config, cutoff)
        since_sha = None
        existing: tuple[FailureEpisode, ...] = ()
        if stored is not None:
            stored_cutoff, episodes = stored
            if stored_cutoff == cutoff:
                return episodes, ""
            if is_ancestor(repo_root, stored_cutoff, cutoff):
                since_sha = stored_cutoff
                existing = episodes
        episodes = mine_episodes(
            repo_root,
            config,
            cutoff,
            as_of,
            existing=existing,
            since_sha=since_sha,
        )
        if write:
            _write(repo_root, config, cutoff, episodes)
        return episodes, ""
    except (OSError, ValueError, TypeError, KeyError):
        return (), "index_failed"


def _read_valid(
    repo_root: Path,
    config: Config,
    cutoff: str,
) -> tuple[str, tuple[FailureEpisode, ...]] | None:
    data = read_json_file(failures_index_path(repo_root))
    if data is None:
        return None
    if data.get("repo_id") != repository_identity(repo_root):
        return None
    if data.get("package_version") != __version__:
        return None
    if data.get("index_version") != INDEX_VERSION:
        return None
    if data.get("config_hash") != index_config_hash(config):
        return None
    stored_cutoff = data.get("cutoff")
    if not isinstance(stored_cutoff, str) or not stored_cutoff:
        return None
    if stored_cutoff != cutoff and not is_ancestor(repo_root, stored_cutoff, cutoff):
        return None
    raw_episodes = data.get("episodes")
    if not isinstance(raw_episodes, list):
        return None
    episodes = tuple(
        episode for item in raw_episodes if (episode := _episode_from_json(item)) is not None
    )
    if raw_episodes and not episodes:
        return None
    return stored_cutoff, episodes


def _write(
    repo_root: Path,
    config: Config,
    cutoff: str,
    episodes: tuple[FailureEpisode, ...],
) -> None:
    payload = {
        "repo_id": repository_identity(repo_root),
        "package_version": __version__,
        "index_version": INDEX_VERSION,
        "config_hash": index_config_hash(config),
        "cutoff": cutoff,
        "episodes": [_episode_json(episode) for episode in episodes],
    }
    encoded = json.dumps(payload, indent=2, sort_keys=True)
    if len(encoded.encode()) > MAX_INDEX_BYTES:
        payload["episodes"] = [_episode_json(episode) for episode in episodes[-50:]]
    write_json_file(failures_index_path(repo_root), payload)


def _episode_json(episode: FailureEpisode) -> dict[str, object]:
    return {
        "commits": list(episode.commits),
        "parent": episode.parent,
        "paths": list(episode.paths),
        "symbols": list(episode.symbols),
        "fingerprint": asdict(episode.fingerprint),
        "inverse": asdict(episode.inverse),
        "tests": list(episode.tests),
        "sources": list(episode.sources),
        "participants": [asdict(person) for person in episode.participants],
        "timestamp": episode.timestamp,
        "evidence_quality": episode.evidence_quality,
        "links": [asdict(link) for link in episode.links],
        "index_version": episode.index_version,
    }


def _episode_from_json(raw: object) -> FailureEpisode | None:
    if not isinstance(raw, dict):
        return None
    commits = _str_tuple(raw.get("commits"))
    parent = raw.get("parent")
    timestamp = raw.get("timestamp")
    quality = raw.get("evidence_quality")
    if not commits or not isinstance(parent, str) or not isinstance(timestamp, str):
        return None
    if quality not in {"strong", "medium", "weak"}:
        return None
    fingerprint = _fingerprint(raw.get("fingerprint"))
    inverse = _fingerprint(raw.get("inverse"))
    if fingerprint is None or inverse is None:
        return None
    version = raw.get("index_version")
    if not isinstance(version, int):
        return None
    return FailureEpisode(
        commits=commits,
        parent=parent,
        paths=_str_tuple(raw.get("paths")),
        symbols=_str_tuple(raw.get("symbols")),
        fingerprint=fingerprint,
        inverse=inverse,
        tests=_str_tuple(raw.get("tests")),
        sources=_str_tuple(raw.get("sources")),
        participants=_participants(raw.get("participants")),
        timestamp=timestamp,
        evidence_quality=quality,
        links=_links(raw.get("links")),
        index_version=version,
    )


def _fingerprint(raw: object) -> EditFingerprint | None:
    if not isinstance(raw, dict):
        return None
    language = raw.get("language")
    if not isinstance(language, str):
        return None
    return EditFingerprint(
        language=language,
        added=_str_tuple(raw.get("added")),
        removed=_str_tuple(raw.get("removed")),
        cues=_str_tuple(raw.get("cues")),
        symbols=_str_tuple(raw.get("symbols")),
    )


def _participants(raw: object) -> tuple[Participant, ...]:
    if not isinstance(raw, list):
        return ()
    people: list[Participant] = []
    roles: set[ParticipantRole] = {
        "fix_author",
        "coauthor",
        "test_author",
        "reporter",
        "corrective_reviewer",
    }
    for item in raw:
        if not isinstance(item, dict):
            continue
        identity = item.get("identity")
        role = item.get("role")
        if isinstance(identity, str) and role in roles:
            people.append(Participant(identity, role))
    return tuple(people)


def _links(raw: object) -> tuple[EpisodeLink, ...]:
    if not isinstance(raw, list):
        return ()
    links: list[EpisodeLink] = []
    kinds: set[LinkKind] = {"explicit", "inferred"}
    for item in raw:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        relation = item.get("relation")
        target = item.get("target")
        if isinstance(kind, str) and relation in kinds and isinstance(target, str):
            links.append(EpisodeLink(kind, relation, target))
    return tuple(links)


def _str_tuple(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(item for item in raw if isinstance(item, str))
