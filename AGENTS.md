# AGENTS.md

checkOwners infers who knows each part of a repository from git history, then compares that with the committed CODEOWNERS file. It is a knowledge-risk tool. Ownership scores rank paths and evidence. They are not people scores.

Longer operator and contributor docs live in [docs/CONTRIBUTING.md](docs/CONTRIBUTING.md) and [docs/METHODOLOGY.md](docs/METHODOLOGY.md). Do not paste those files here.

## Commands

Setup:

```bash
uv sync --frozen --all-extras --group dev
```

Verify:

```bash
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run vulture
```

Local `uv run pytest` always runs the full suite. Pull-request CI runs the full suite too. `make` lists short aliases for the same local commands. `make check` runs the verify block. CI still calls `uv` directly.

Useful extras:

- `uv run pytest tests/test_analyze.py` runs one test file.
- `uv run pytest -k "test_name"` runs tests matching a substring.
- `uv run ruff format .` formats the tree.
- `uv build` writes the sdist and wheel to `dist/`.
- `uv sync --frozen --group docs && uv run mkdocs build` builds the docs site.

## Layout

- `src/checkowners/` is the package. Core analysis, git, config, and GitHub access live here.
- `src/checkowners/cli/` is the Typer command surface. Shared helpers live in `cli/common.py` and `cli/app.py`.
- `src/checkowners/failures/` mines corrective episodes and matches the current diff to historical failure leads.
- `src/checkowners/patterns.py` is the CODEOWNERS matcher used by generate, validate, and drift.
- `tests/` holds the pytest suite. CLI tests live in `tests/cli/`. `conftest.py` registers fixtures. `gitrepo.py`, `builders.py`, `clirunner.py`, `apiseam.py`, `json_contract.py`, and `codeowners_reference.py` are test helpers. They stay in `tests/`.
- `tests/fixtures/compatibility.jsonl` is the GitHub CODEOWNERS compatibility table.
- `tools/` holds CI, packaging, and Action helper scripts. `tools/ci_matrix.py` writes the test matrix.
- `schemas/commands.schema.json` is the JSON contract for command output.
- `action.yml` is the composite GitHub Action.
- `.github/checkowners.yml` is this repository's own config.
- `docs/` is the published documentation. `examples/` holds sample configs.
- `Makefile` wraps the local setup, verify, build, and docs commands.

Config loads from `.github/checkowners.yml`, or from `CHECKOWNERS_CONFIG` when that variable is set. CODEOWNERS is read from `.github/CODEOWNERS`, `CODEOWNERS`, then `docs/CODEOWNERS`.

## Pipeline

`analyze` reads git history once and caches an ownership map. `generate`, `drift`, `risk`, and `suggest` read that map. A command reuses the cache when the commit, config hash, and package version match. Otherwise it analyzes again.

The cache root is `~/.checkowners`, or `CHECKOWNERS_STATE_DIR` when set. `--offline` opens no network connection. A GitHub token is optional and only adds handle search, teams, and review coverage.

Historical failure leads are opt-in on `suggest --diff` and `suggest --pr`. They add review leads. They do not change ownership scores.

## CI

Pull requests run Ubuntu on Python 3.11 to 3.15 plus Windows on 3.15. Pushes and nightly keep that shape and add pinned Git 2.23.0 and 2.39.3 on Ubuntu. The weekly schedule and `workflow_dispatch` run Ubuntu and Windows for every Python, plus the pinned Git versions. macOS stays off CI until those runners provision reliably.

Pull-request CI runs the full pytest suite. Pull requests also run Vulture over `src`, `tests`, and `tools`. Docs builds stay in the docs workflow.

Fork pull requests use `pull_request` and a read-only token. Comment, SARIF upload, and the example label step skip forks.

## Change

Read the ticket, the related code, and the existing pattern before editing. Prefer the smallest change that solves the ticket without a regression. If a simpler shape does the same job, use that shape. If a hunk is unrelated to the ticket, restore that area to `main`. Run the verify commands and fix every lint, format, and type error they report.

## Conventions

- Target Python 3.11 to 3.15 and Git 2.23.0 or newer.
- Keep `mypy --strict` clean over `src`, `tests`, and `tools`.
- Use `pathlib.Path` for filesystem paths.
- Type every signature. Do not introduce `cast()`, `Any`, or inlined type casts. Fix the type at the source.
- Keep a comment only when it encodes a GitHub or CODEOWNERS rule the code cannot say. Delete comments that restate the next line.
- Write a docstring as one imperative summary of behavior, inputs, outputs, and side effects. Do not repeat types that the annotations already state.
- Do not use an em dash or a spaced ` -- ` in comments or definitions.
- Do not put `docs/**/*.md` paths or issue IDs in comments or docstrings.
- Prefer one definition over copy-paste. Do not add a folder that holds one file. Do not split a module into tiny files as cleanup.
- Keep nesting shallow when a flatter shape still works.
- Follow DRY and KISS. Do not add a helper, wrapper, or abstraction the ticket does not need.
- A new command lives in one `cli/` module, takes `--json`, and persists through `state.write_state` when that makes sense.
- CHANGELOG `[Unreleased]` gets user-facing changes only.
- Markdown docs use bullets for multi-entry lists and inline text for a single entry. Keep Mermaid labels short, and do not use `\n` in a Mermaid label. Do not use em dashes.
- Write each Markdown paragraph, list item, and blockquote as continuous text. Do not hard-wrap mid-sentence or split a paragraph into one sentence per line.

## Tests

- Tests run the real CLI against a real temporary git repository built by the `git_repo` fixture, with author and committer dates pinned.
- Public commands are gated by the CLI journeys and the JSON contract. Keep internal tests for inference, CODEOWNERS matching, privacy, and policy.
- Mock GitHub HTTP only at `checkowners.github.request`, through `fake_api`. The comment-on-PR `urlopen` seam is the other allowed mock.
- Tests that touch the cache set `CHECKOWNERS_STATE_DIR`.
- Keep the compatibility table in `tests/fixtures/compatibility.jsonl`. Do not drop category coverage or the 19 rule cases.
- Keep the Hypothesis pattern tests and `test_pattern_matches_reference`.
- Add or update cases in the existing module test file.
- Do not add a new test file unless the change adds a new source file or a shared helper.
- Do not add unit tests for scripts under `tools/`.
- Delete a test that no longer protects behavior.
- Property tests use Hypothesis. `filterwarnings = ["error"]` is on, so a new warning fails the suite.

## Git and pull requests

Draft the commit message and pull-request text. Do not run `git add`, `git commit`, `git push`, or `gh` unless the user asked.

Write the commit subject and the pull-request title in the same form: imperative Conventional Commits, at most 72 characters, no trailing period. Use `feat`, `fix`, `docs`, `chore`, `ci`, or `test`, with a module name or an umbrella area as the scope. A pull-request title starts with `type(`.

Fill [the pull-request template](.github/pull_request_template.md). Explain why the change exists, what behavior changed, and how to exercise it locally with CLI commands. Do not list changed files. Do not describe the unit-test suite as the local test plan.

## Always

- Run the full local suite with `uv run pytest` before considering a change done.
- Keep fork pull-request CI on `pull_request` with read-only tokens.
- Skip write-only Action steps on fork pull requests.
- Keep CLI flags such as `--offline` spelled as flags.
- Update USAGE when command behavior changes, and add a user-facing changelog line when the published behavior changes.

## Ask first

- Dropping a supported Python version, Windows CI, or restoring macOS CI.
- Changing CODEOWNERS match semantics or the JSON schema.
- Adding a network call, a new cache file, or a new Action permission.
- Shrinking the compatibility table further, or deleting a unique policy test.

## Never

- Run `git add`, `git commit`, `git push`, or `gh` unless the user asked.
- Skip git hooks unless the user asked.
- Treat ownership scores as a ranking of people.
- Use `pull_request_target` or send write tokens to fork workflows.
- Delete `compatibility.jsonl` or the Hypothesis pattern tests.
- Add unit tests for scripts under `tools/`.
- Add post-quantum cryptography work to this repository.
- Grant fork workflows write tokens to make labeling or comments succeed.

## Where to read next

- [docs/USAGE.md](docs/USAGE.md) for commands, config keys, exit codes, and the Action.
- [docs/CONTRIBUTING.md](docs/CONTRIBUTING.md) for the local workflow and release rules.
- [docs/METHODOLOGY.md](docs/METHODOLOGY.md) for signals, formulas, and limits.
- [docs/PRIVACY.md](docs/PRIVACY.md) for what is read, stored, and sent.
