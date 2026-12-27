# Example configurations

Reference configs for two common shapes. They are sanitized illustrations, not dumps from design partners. Copy a file to `.github/checkowners.yml` and edit it. checkOwners only loads that path (or `CHECKOWNERS_CONFIG`).

| Directory | When to start from it |
|---|---|
| [`solo-maintainer/`](solo-maintainer/) | One or two humans, no org teams, no GitHub API. Matches a personal repo. |
| [`org-with-teams/`](org-with-teams/) | An organization that collapses owners to `@org/team`, with a shorter recency half-life. |

Neither sample `CODEOWNERS` lives at a location GitHub (or checkOwners) auto-detects at the repository root, so they will not be picked up as this project's ownership file.
