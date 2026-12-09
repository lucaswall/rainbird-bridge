#!/usr/bin/env bash
# Never replace local work or deploy code other than the commit that passed the tests.
set -euo pipefail

tree=$1 commit=$2 mode=${3:-check}
git_at() { git -C "$tree" "$@"; }
fail() { printf 'deployment refused for %s: %s\n' "$tree" "$1" >&2; exit 1; }

[[ $commit =~ ^[0-9a-f]{40}$ ]] || fail 'the pin must be a full commit hash'
clean=$(git_at status --porcelain)
[[ -z $clean ]] || fail 'checkout is dirty'
git_at fetch --quiet origin
head=$(git_at rev-parse HEAD)
remote=$(git_at rev-parse refs/remotes/origin/main)
[[ $commit == "$remote" ]] || fail 'the pinned commit is not origin/main'

if [[ $mode == --fast-forward ]]; then
    git_at merge-base --is-ancestor "$head" "$commit" || fail 'checkout has diverged'
    git_at -c merge.autostash=false merge --ff-only --no-overwrite-ignore --quiet "$commit"
    [[ $(git_at rev-parse HEAD) == "$commit" ]] || fail 'checkout did not reach the pinned commit'
else
    [[ $head == "$commit" ]] || fail 'the working tree is not at the pinned commit'
fi
