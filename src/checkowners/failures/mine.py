"""Mine corrective-change episodes and build structural fingerprints."""

from __future__ import annotations

import ast
import io
import re
import tokenize
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from checkowners.config import Config
from checkowners.failures.models import (
    INDEX_VERSION,
    EditFingerprint,
    EpisodeLink,
    EvidenceQuality,
    FailureEpisode,
    Participant,
)
from checkowners.git import mailmap_flag, run_git
from checkowners.history import lookback_start

_COMMIT_MARK = "COMMIT_START"
_BODY_START = "BODY_START"
_BODY_END = "BODY_END"
_REVERT = re.compile(r"(?i)(?:this reverts commit|revert(?:s|ed)?(?: commit)?)\s+([0-9a-f]{7,40})")
_ISSUE = re.compile(r"(?i)\b(?:fix(?:es|ed)?|close[sd]?|resolve[sd]?)\s+#(\d+)\b")
_COAUTHOR = re.compile(r"(?i)^co-authored-by:\s*(.*?)\s*<([^<>\s]+@[^<>\s]+)>\s*$")
_REVIEWED = re.compile(r"(?i)^reviewed-by:\s*(.*?)\s*<([^<>\s]+@[^<>\s]+)>\s*$")
_FIX_PREFIX = re.compile(r"(?i)^fix(?:\([^)]+\))?:")
_TOKEN = re.compile(
    r"==|!=|<=|>=|&&|\|\||[A-Za-z_][A-Za-z0-9_]*|\d+|[{}()[\].,:;]|[+\-*/%<>=!&|^~]"
)
_KEEP = frozenset(
    {
        "if",
        "elif",
        "else",
        "not",
        "and",
        "or",
        "None",
        "True",
        "False",
        "null",
        "nil",
        "undefined",
        "return",
        "raise",
        "try",
        "except",
        "finally",
        "with",
        "async",
        "await",
        "lock",
        "unlock",
        "acquire",
        "release",
        "retry",
        "retries",
        "tenant",
        "transaction",
        "commit",
        "rollback",
        "dedup",
        "unique",
        "==",
        "!=",
        "<=",
        ">=",
        "is",
    }
)
_DISTINCTIVE = frozenset(
    {
        "None",
        "null",
        "nil",
        "lock",
        "unlock",
        "acquire",
        "release",
        "retry",
        "retries",
        "tenant",
        "transaction",
        "rollback",
        "dedup",
        "unique",
        "==",
        "!=",
    }
)
_LANG = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".rb": "ruby",
    ".php": "php",
    ".cs": "csharp",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".hpp": "cpp",
}
MAX_COMMITS = 4000
MAX_BLOB_BYTES = 200_000
MAX_EPISODES = 400
FOLLOW_UP_COMMITS = 8


@dataclass(frozen=True)
class MinedCommit:
    sha: str
    parents: tuple[str, ...]
    author: str
    email: str
    timestamp: datetime
    subject: str
    body: str
    files: tuple[str, ...]


@dataclass(frozen=True)
class FileEdit:
    path: str
    added: tuple[str, ...]
    removed: tuple[str, ...]
    before: str
    after: str


def language_for(path: str) -> str:
    """Return the fingerprint language tag for `path`."""
    return _LANG.get(Path(path).suffix.casefold(), "text")


def is_test_path(path: str) -> bool:
    """Return whether `path` looks like a regression test."""
    posix = path.replace("\\", "/")
    name = Path(posix).name
    lowered = posix.casefold()
    return (
        lowered.startswith("tests/")
        or "/tests/" in lowered
        or "/test/" in lowered
        or name.startswith("test_")
        or name.endswith("_test.py")
        or name.endswith("_test.go")
        or name.endswith("Test.java")
        or name.endswith(".spec.ts")
        or name.endswith(".test.ts")
        or name.endswith(".spec.js")
        or name.endswith(".test.js")
    )


def fingerprint_edit(
    path: str,
    before: str,
    after: str,
    added: Sequence[str],
    removed: Sequence[str],
) -> EditFingerprint:
    """Return a structural fingerprint for one file edit."""
    language = language_for(path)
    added_tokens = _tokens_from_lines(added, language)
    removed_tokens = _tokens_from_lines(removed, language)
    cues, symbols = _cues_and_symbols(language, before, after, added, removed)
    return EditFingerprint(
        language=language,
        added=added_tokens,
        removed=removed_tokens,
        cues=cues,
        symbols=symbols,
    )


def fingerprint_diff(edits: Sequence[FileEdit]) -> EditFingerprint:
    """Return a combined fingerprint for `edits`."""
    if not edits:
        return EditFingerprint("text", (), (), (), ())
    languages = {language_for(edit.path) for edit in edits}
    language = next(iter(languages)) if len(languages) == 1 else "mixed"
    added: list[str] = []
    removed: list[str] = []
    cues: list[str] = []
    symbols: list[str] = []
    for edit in edits:
        finger = fingerprint_edit(edit.path, edit.before, edit.after, edit.added, edit.removed)
        added.extend(finger.added)
        removed.extend(finger.removed)
        cues.extend(finger.cues)
        symbols.extend(finger.symbols)
    return EditFingerprint(
        language=language,
        added=tuple(added),
        removed=tuple(removed),
        cues=tuple(sorted(set(cues))),
        symbols=tuple(sorted(set(symbols))),
    )


def invert_fingerprint(fingerprint: EditFingerprint) -> EditFingerprint:
    """Return `fingerprint` with added and removed sides swapped."""
    flipped = tuple(sorted(_flip_cue(cue) for cue in fingerprint.cues))
    return EditFingerprint(
        language=fingerprint.language,
        added=fingerprint.removed,
        removed=fingerprint.added,
        cues=flipped,
        symbols=fingerprint.symbols,
    )


def parse_unified_diff(diff: str) -> tuple[FileEdit, ...]:
    """Return per-file added and removed lines from a unified `diff`."""
    edits: list[FileEdit] = []
    path = ""
    added: list[str] = []
    removed: list[str] = []

    def flush() -> None:
        if path:
            edits.append(
                FileEdit(
                    path=path,
                    added=tuple(added),
                    removed=tuple(removed),
                    before="",
                    after="",
                )
            )

    for line in diff.splitlines():
        if line.startswith("diff --git "):
            flush()
            path = ""
            added = []
            removed = []
            continue
        if line.startswith("+++ "):
            target = line[4:]
            if target.startswith("b/"):
                target = target[2:]
            if target != "/dev/null":
                path = target
            continue
        if line.startswith("--- "):
            source = line[4:]
            if source.startswith("a/"):
                source = source[2:]
            if not path and source != "/dev/null":
                path = source
            continue
        if line.startswith("+") and not line.startswith("+++"):
            added.append(line[1:])
        elif line.startswith("-") and not line.startswith("---"):
            removed.append(line[1:])
    flush()
    return tuple(edit for edit in edits if edit.path)


def load_file_edits(
    repo_root: Path,
    parent: str,
    commit: str,
    paths: Sequence[str],
) -> tuple[FileEdit, ...]:
    """Return file edits for `paths` between `parent` and `commit`."""
    if not paths:
        return ()
    diff = _git_text(
        repo_root,
        ["git", "diff", "--no-color", "--no-ext-diff", "-U3", parent, commit, "--", *paths],
    )
    parsed = {edit.path: edit for edit in parse_unified_diff(diff)}
    loaded: list[FileEdit] = []
    for path in paths:
        edit = parsed.get(path, FileEdit(path, (), (), "", ""))
        before = _blob(repo_root, parent, path)
        after = _blob(repo_root, commit, path)
        loaded.append(
            FileEdit(
                path=path,
                added=edit.added,
                removed=edit.removed,
                before=before,
                after=after,
            )
        )
    return tuple(loaded)


def current_change_edits(
    repo_root: Path,
    base: str,
    head: str,
    paths: Sequence[str],
) -> tuple[FileEdit, ...]:
    """Return file edits for the current change `base...head`."""
    return load_file_edits(repo_root, base, head, paths)


def list_commits(
    repo_root: Path,
    cutoff: str,
    as_of: datetime,
    lookback_days: int,
    *,
    use_mailmap: bool,
    since_sha: str | None = None,
) -> tuple[MinedCommit, ...]:
    """Return first-parent commits reachable from `cutoff` up to `as_of`."""
    since = lookback_start(lookback_days, as_of)
    argv = [
        "git",
        "log",
        "--first-parent",
        mailmap_flag(use_mailmap),
        f"--format={_COMMIT_MARK}%n%H%n%P%n%aN%n%aE%n%cI%n%s%n{_BODY_START}%n%b%n{_BODY_END}",
        "--name-only",
        f"--until={as_of.isoformat()}",
        f"--max-count={MAX_COMMITS}",
    ]
    if since is not None:
        argv.append(f"--since={since.isoformat()}")
    if since_sha:
        argv.append(f"{since_sha}..{cutoff}")
    else:
        argv.append(cutoff)
    text = _git_text(repo_root, argv)
    return _parse_log(text)


def mine_episodes(
    repo_root: Path,
    config: Config,
    cutoff: str,
    as_of: datetime,
    *,
    existing: Sequence[FailureEpisode] = (),
    since_sha: str | None = None,
) -> tuple[FailureEpisode, ...]:
    """Return corrective episodes reachable from `cutoff`."""
    settings = config.historical_failures
    commits = list_commits(
        repo_root,
        cutoff,
        as_of,
        settings.lookback_days,
        use_mailmap=config.git.use_mailmap,
        since_sha=since_sha,
    )
    chronological = tuple(reversed(commits))
    known = {episode.commits[0]: episode for episode in existing if episode.commits}
    fix_shas = {sha for episode in existing for sha in episode.commits}
    built: list[FailureEpisode] = list(existing)
    pending_tests: list[MinedCommit] = []
    for index, commit in enumerate(chronological):
        if len(commit.parents) != 1:
            continue
        parent = commit.parents[0]
        tests = tuple(path for path in commit.files if is_test_path(path))
        production = tuple(path for path in commit.files if not is_test_path(path))
        message = f"{commit.subject}\n{commit.body}"
        reverted = _reverted_sha(message)
        issues = tuple(_ISSUE.findall(message))
        revert_of_fix = bool(reverted and _sha_known(reverted, fix_shas))
        corrective_revert = bool(
            settings.evidence.reverts and reverted and not revert_of_fix and production
        )
        has_tests = bool(settings.evidence.regression_tests and tests)
        has_issue = bool(settings.evidence.linked_issues and issues)
        follow_up = _is_follow_up(commit, built, index, chronological)
        quality = _quality(
            production=bool(production),
            tests=has_tests,
            revert=corrective_revert,
            issue=has_issue,
            follow_up=follow_up,
            subject=commit.subject,
            corrective_enabled=settings.evidence.corrective_commits,
        )
        if quality is None:
            if tests and not production:
                pending_tests.append(commit)
                _attach_follow_up_tests(built, commit, tests)
            continue
        if not _meets(quality, settings.matching.min_evidence):
            continue
        paths = production or commit.files
        edits = load_file_edits(repo_root, parent, commit.sha, paths)
        fingerprint = fingerprint_diff(edits)
        if not fingerprint.added and not fingerprint.removed and not fingerprint.cues:
            continue
        related_tests = tests + _nearby_tests(pending_tests, production)
        participants = _participants(commit, related_tests, production, config)
        links = _links(reverted, issues, related_tests, corrective_revert, has_issue)
        episode = FailureEpisode(
            commits=(commit.sha,),
            parent=parent,
            paths=tuple(sorted(paths)),
            symbols=fingerprint.symbols,
            fingerprint=fingerprint,
            inverse=invert_fingerprint(fingerprint),
            tests=tuple(sorted(set(related_tests))),
            sources=tuple(sorted({commit.sha, *related_tests, *issues})),
            participants=participants,
            timestamp=commit.timestamp.isoformat(),
            evidence_quality=quality,
            links=links,
            index_version=INDEX_VERSION,
        )
        built.append(episode)
        known[commit.sha] = episode
        fix_shas.add(commit.sha)
        pending_tests = []
        if len(built) >= MAX_EPISODES:
            break
    built.sort(key=lambda episode: (episode.timestamp, episode.commits[0]))
    return tuple(built[-MAX_EPISODES:])


def _quality(
    *,
    production: bool,
    tests: bool,
    revert: bool,
    issue: bool,
    follow_up: bool,
    subject: str,
    corrective_enabled: bool,
) -> EvidenceQuality | None:
    if revert:
        return "strong"
    if not production or not corrective_enabled:
        return None
    signals = sum((tests, issue, follow_up, _bug_words(subject)))
    if tests:
        return "strong"
    if signals >= 2:
        return "medium"
    if signals == 1 and not _FIX_PREFIX.match(subject.strip()):
        return "weak"
    if signals == 1 and _bug_words(subject):
        return "weak"
    return None


def _bug_words(subject: str) -> bool:
    lowered = subject.casefold()
    return "regression" in lowered or "bug" in lowered


def _meets(quality: EvidenceQuality, minimum: str) -> bool:
    order = {"weak": 1, "medium": 2, "strong": 3}
    return order[quality] >= order.get(minimum, 3)


def _reverted_sha(message: str) -> str:
    match = _REVERT.search(message)
    return match.group(1) if match else ""


def _sha_known(prefix: str, known: Iterable[str]) -> bool:
    lowered = prefix.casefold()
    return any(sha.casefold().startswith(lowered) for sha in known)


def _is_follow_up(
    commit: MinedCommit,
    episodes: Sequence[FailureEpisode],
    index: int,
    chronological: Sequence[MinedCommit],
) -> bool:
    if not episodes:
        return False
    recent = chronological[max(0, index - FOLLOW_UP_COMMITS) : index]
    recent_shas = {item.sha for item in recent}
    production = {path for path in commit.files if not is_test_path(path)}
    for episode in episodes:
        if episode.commits[0] not in recent_shas:
            continue
        if production & set(episode.paths):
            return True
    return False


def _nearby_tests(pending: Sequence[MinedCommit], production: Sequence[str]) -> tuple[str, ...]:
    if not pending or not production:
        return ()
    found: list[str] = []
    stems = {Path(path).stem.removeprefix("test_") for path in production}
    for commit in pending:
        for path in commit.files:
            if not is_test_path(path):
                continue
            stem = Path(path).stem.removeprefix("test_").removesuffix("_test")
            if stem in stems or any(stem in Path(item).stem for item in production):
                found.append(path)
    return tuple(found)


def _attach_follow_up_tests(
    episodes: list[FailureEpisode],
    commit: MinedCommit,
    tests: tuple[str, ...],
) -> None:
    if not episodes:
        return
    last = episodes[-1]
    if not (set(tests) & set(last.tests) or _related_test_names(tests, last.paths)):
        return
    participants = list(last.participants)
    identity = commit.email or commit.author
    if identity and all(person.identity != identity for person in participants):
        participants.append(Participant(identity, "test_author"))
    episodes[-1] = FailureEpisode(
        commits=(*last.commits, commit.sha),
        parent=last.parent,
        paths=last.paths,
        symbols=last.symbols,
        fingerprint=last.fingerprint,
        inverse=last.inverse,
        tests=tuple(sorted(set(last.tests) | set(tests))),
        sources=tuple(sorted(set(last.sources) | {commit.sha, *tests})),
        participants=tuple(participants),
        timestamp=last.timestamp,
        evidence_quality=last.evidence_quality,
        links=(*last.links, EpisodeLink("test", "inferred", commit.sha)),
        index_version=last.index_version,
    )


def _related_test_names(tests: Sequence[str], paths: Sequence[str]) -> bool:
    stems = {Path(path).stem for path in paths}
    for test in tests:
        stem = Path(test).stem.removeprefix("test_").removesuffix("_test")
        if stem in stems:
            return True
    return False


def _participants(
    commit: MinedCommit,
    tests: Sequence[str],
    production: Sequence[str],
    config: Config,
) -> tuple[Participant, ...]:
    people: list[Participant] = []
    author = commit.email or commit.author
    if production:
        people.append(Participant(author, "fix_author"))
    if tests:
        people.append(Participant(author, "test_author"))
    if config.git.count_co_authors:
        for line in commit.body.splitlines():
            match = _COAUTHOR.match(line.strip())
            if match:
                people.append(Participant(match.group(2), "coauthor"))
    if config.historical_failures.evidence.review_comments:
        for line in commit.body.splitlines():
            match = _REVIEWED.match(line.strip())
            if match:
                people.append(Participant(match.group(2), "corrective_reviewer"))
    return tuple(people)


def _links(
    reverted: str,
    issues: Sequence[str],
    tests: Sequence[str],
    corrective_revert: bool,
    has_issue: bool,
) -> tuple[EpisodeLink, ...]:
    links: list[EpisodeLink] = []
    if corrective_revert and reverted:
        links.append(EpisodeLink("revert", "explicit", reverted))
    if has_issue:
        links.extend(EpisodeLink("issue", "explicit", issue) for issue in issues)
    links.extend(EpisodeLink("test", "inferred", path) for path in tests)
    return tuple(links)


def _tokens_from_lines(lines: Sequence[str], language: str) -> tuple[str, ...]:
    text = "\n".join(lines)
    if language == "python":
        tokens = _python_tokens(text)
        if tokens:
            return tokens
    return _generic_tokens(text)


def _python_tokens(text: str) -> tuple[str, ...]:
    if not text.strip():
        return ()
    found: list[str] = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type in {
                tokenize.COMMENT,
                tokenize.NL,
                tokenize.NEWLINE,
                tokenize.INDENT,
                tokenize.DEDENT,
                tokenize.ENCODING,
                tokenize.ENDMARKER,
            }:
                continue
            value = token.string.strip()
            if not value:
                continue
            found.append(_normalize_token(value))
    except (tokenize.TokenError, IndentationError):
        return ()
    return tuple(found)


def _generic_tokens(text: str) -> tuple[str, ...]:
    cleaned = re.sub(r"//.*?$|/\*.*?\*/|#.*?$", "", text, flags=re.MULTILINE | re.DOTALL)
    return tuple(_normalize_token(match.group(0)) for match in _TOKEN.finditer(cleaned))


def _normalize_token(value: str) -> str:
    if value in _KEEP or value in _DISTINCTIVE:
        return value
    if value.isidentifier():
        return "ID"
    if value.isdigit():
        return "NUM"
    return value


def _cues_and_symbols(
    language: str,
    before: str,
    after: str,
    added: Sequence[str],
    removed: Sequence[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    cues: set[str] = set()
    symbols: set[str] = set()
    added_text = "\n".join(added)
    removed_text = "\n".join(removed)
    cues.update(_text_cues(added_text, "+"))
    cues.update(_text_cues(removed_text, "-"))
    if language == "python":
        before_info = _python_info(before)
        after_info = _python_info(after)
        symbols.update(before_info[1])
        symbols.update(after_info[1])
        cues.update(_python_delta(before_info[0], after_info[0]))
    return tuple(sorted(cues)), tuple(sorted(symbols))


def _text_cues(text: str, direction: str) -> set[str]:
    lowered = text.casefold()
    cues: set[str] = set()
    if re.search(r"\bis\s+none\b|\bis\s+null\b|==\s*null|!=\s*null|===\s*null", lowered):
        cues.add(f"{direction}guard:null")
    if re.search(r"\bif\s+not\b|\bif\s*!", lowered):
        cues.add(f"{direction}guard:negated")
    if "tenant" in lowered:
        cues.add(f"{direction}pred:tenant")
    if "retry" in lowered or "retries" in lowered:
        cues.add(f"{direction}bound:retry")
    if "lock" in lowered or "acquire" in lowered:
        cues.add(f"{direction}scope:lock")
    if "transaction" in lowered or "atomic" in lowered:
        cues.add(f"{direction}scope:transaction")
    if "dedup" in lowered or "unique" in lowered:
        cues.add(f"{direction}dedup")
    if "==" in text:
        cues.add(f"{direction}cmp:eq")
    if "!=" in text:
        cues.add(f"{direction}cmp:ne")
    return cues


def _python_info(source: str) -> tuple[frozenset[str], frozenset[str]]:
    if not source.strip() or len(source.encode("utf-8", "surrogateescape")) > MAX_BLOB_BYTES:
        return frozenset(), frozenset()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return frozenset(), frozenset()
    cues: set[str] = set()
    symbols: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            symbols.add(node.name)
        if isinstance(node, ast.If):
            cues.update(_if_cues(node.test))
        if isinstance(node, ast.Compare):
            for op in node.ops:
                cues.add(f"cmp:{type(op).__name__}")
        if isinstance(node, ast.With | ast.AsyncWith):
            cues.add("scope:with")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name | ast.Attribute):
            name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr
            lowered = name.casefold()
            if lowered in {"lock", "acquire", "release", "retry"}:
                cues.add(f"call:{lowered}")
    return frozenset(cues), frozenset(symbols)


def _if_cues(test: ast.expr) -> set[str]:
    cues: set[str] = set()
    for node in ast.walk(test):
        if isinstance(node, ast.Compare):
            for comparator in node.comparators:
                if isinstance(comparator, ast.Constant) and comparator.value is None:
                    cues.add("guard:null")
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            cues.add("guard:negated")
        if isinstance(node, ast.Name) and "tenant" in node.id.casefold():
            cues.add("pred:tenant")
    return cues


def _python_delta(before: frozenset[str], after: frozenset[str]) -> set[str]:
    cues: set[str] = set()
    for cue in after - before:
        cues.add(f"+{cue}")
    for cue in before - after:
        cues.add(f"-{cue}")
    return cues


def _flip_cue(cue: str) -> str:
    if cue.startswith("+"):
        return f"-{cue[1:]}"
    if cue.startswith("-"):
        return f"+{cue[1:]}"
    return cue


def _blob(repo_root: Path, rev: str, path: str) -> str:
    if not rev or rev == "0" * 40:
        return ""
    try:
        result = run_git(repo_root, ["git", "show", f"{rev}:{path}"], check=False)
    except OSError:
        return ""
    if result.returncode != 0:
        return ""
    data = result.stdout
    if len(data.encode("utf-8", "surrogateescape")) > MAX_BLOB_BYTES:
        return ""
    return data


def _git_text(repo_root: Path, argv: list[str]) -> str:
    result = run_git(repo_root, argv, check=True, paths=True)
    return result.stdout


def _parse_log(text: str) -> tuple[MinedCommit, ...]:
    commits: list[MinedCommit] = []
    blocks = text.split(_COMMIT_MARK)
    for block in blocks:
        lines = list(block.splitlines())
        if len(lines) < 7:
            continue
        sha = lines[1].strip() if lines[0] == "" else lines[0].strip()
        offset = 1 if lines[0] == "" else 0
        if offset:
            sha = lines[1].strip()
            parents = tuple(part for part in lines[2].split() if part)
            author = lines[3].strip()
            email = lines[4].strip()
            stamp = lines[5].strip()
            subject = lines[6]
            rest = lines[7:]
        else:
            sha = lines[0].strip()
            parents = tuple(part for part in lines[1].split() if part)
            author = lines[2].strip()
            email = lines[3].strip()
            stamp = lines[4].strip()
            subject = lines[5]
            rest = lines[6:]
        if not sha:
            continue
        body_lines: list[str] = []
        files: list[str] = []
        in_body = False
        for line in rest:
            if line == _BODY_START:
                in_body = True
                continue
            if line == _BODY_END:
                in_body = False
                continue
            if in_body:
                body_lines.append(line)
            elif line.strip():
                files.append(line.strip())
        timestamp = _parse_time(stamp)
        if timestamp is None:
            continue
        commits.append(
            MinedCommit(
                sha=sha,
                parents=parents,
                author=author,
                email=email,
                timestamp=timestamp,
                subject=subject,
                body="\n".join(body_lines),
                files=tuple(files),
            )
        )
    return tuple(commits)


def _parse_time(stamp: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return parsed
