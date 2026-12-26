#!/usr/bin/env bash
# Deploy the documentation site. EVENT_NAME selects a release or a dev build.
set -euo pipefail

: "${GH_TOKEN:?GH_TOKEN is required}"
: "${EVENT_NAME:?EVENT_NAME is required}"

git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
git config --global url."https://x-access-token:${GH_TOKEN}@github.com/".insteadOf "https://github.com/"
git fetch origin gh-pages || true

publish_root_schema() {
  local pages_dir
  pages_dir="$(mktemp -d)"
  git fetch origin gh-pages:gh-pages
  git worktree add "${pages_dir}" gh-pages
  mkdir -p "${pages_dir}/schemas"
  cp schemas/commands.schema.json "${pages_dir}/schemas/commands.schema.json"
  git -C "${pages_dir}" add schemas/commands.schema.json
  if git -C "${pages_dir}" diff --cached --quiet; then
    git worktree remove "${pages_dir}"
    return 0
  fi
  git -C "${pages_dir}" commit -m "docs: publish command schema"
  git -C "${pages_dir}" push origin gh-pages
  git worktree remove "${pages_dir}"
}

if [ "${EVENT_NAME}" = "release" ]; then
  mike deploy "${GITHUB_REF_NAME#v}" --push --update-aliases latest
  mike set-default latest --push
  publish_root_schema
  exit 0
fi

mike deploy dev --push
if ! mike list latest; then
  mike alias dev latest --push
  mike set-default latest --push
fi
