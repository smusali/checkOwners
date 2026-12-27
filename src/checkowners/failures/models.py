"""Types for historical corrective-change episodes and match reports."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

EvidenceQuality = Literal["strong", "medium", "weak"]
IndexStatus = Literal[
    "ok",
    "no_matches",
    "insufficient_history",
    "unsupported_language",
    "index_failed",
]
ParticipantRole = Literal[
    "fix_author",
    "coauthor",
    "test_author",
    "reporter",
    "corrective_reviewer",
]
LinkKind = Literal["explicit", "inferred"]
MatchStrategy = Literal["structural"]
MinEvidence = Literal["strong", "medium", "weak"]

INDEX_VERSION = 1


@dataclass(frozen=True)
class EditFingerprint:
    language: str
    added: tuple[str, ...]
    removed: tuple[str, ...]
    cues: tuple[str, ...]
    symbols: tuple[str, ...]


@dataclass(frozen=True)
class Participant:
    identity: str
    role: ParticipantRole


@dataclass(frozen=True)
class EpisodeLink:
    kind: str
    relation: LinkKind
    target: str


@dataclass(frozen=True)
class FailureEpisode:
    commits: tuple[str, ...]
    parent: str
    paths: tuple[str, ...]
    symbols: tuple[str, ...]
    fingerprint: EditFingerprint
    inverse: EditFingerprint
    tests: tuple[str, ...]
    sources: tuple[str, ...]
    participants: tuple[Participant, ...]
    timestamp: str
    evidence_quality: EvidenceQuality
    links: tuple[EpisodeLink, ...]
    index_version: int


@dataclass(frozen=True)
class FailureMatch:
    episode_sha: str
    parent: str
    source_paths: tuple[str, ...]
    current_paths: tuple[str, ...]
    tests: tuple[str, ...]
    inverse_score: float
    structural_score: float
    test_score: float
    evidence_quality: EvidenceQuality
    matching_edits: tuple[str, ...]
    participants: tuple[Participant, ...]
    limitations: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class AdditionalReviewer:
    handle: str
    role: ParticipantRole
    reason: str
    episode_sha: str
    evidence_quality: EvidenceQuality


@dataclass(frozen=True)
class HistoricalFailuresReport:
    status: IndexStatus
    matches: tuple[FailureMatch, ...]
    additional_reviewers: tuple[AdditionalReviewer, ...]
    cutoff: str
    limitations: tuple[str, ...] = ()
