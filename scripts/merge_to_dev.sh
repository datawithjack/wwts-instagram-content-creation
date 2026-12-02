#!/usr/bin/env bash
# Merge a branch into main, one session at a time: take the lock, merge --no-ff in the
# main checkout, run the fast pytest suite on the result, push. On a conflict or red
# tests, main goes back to where it was and nothing is pushed.
#
# This repo has no dev branch, so this merges into main. The name matches the other
# repos because /work looks for scripts/merge_to_dev.sh. Copied from jackline.
#
# Usage, from the main checkout or any worktree:
#   bash scripts/merge_to_dev.sh <branch> "<merge message>"
set -euo pipefail

BASE=main
LOCK=${JACKLINE_LOCK_DIR:-$HOME/.jackline-lock} # mkdir is atomic
WAIT=1800

die() { echo "$1" >&2; exit 1; }

# In a function so bash has read it all: the merge can rewrite this file while it runs.
main() {
  local branch=${1:?usage: merge_to_dev.sh <branch> <message>} message=${2:-Merge $1}
  local before said=

  until mkdir "$LOCK" 2>/dev/null; do
    ((SECONDS < WAIT)) || die "Gave up after ${WAIT}s. Lock held by: $(cat "$LOCK/what" 2>/dev/null)"
    [[ -n $said ]] || echo "Waiting for: $(cat "$LOCK/what" 2>/dev/null) (stale? rm -rf $LOCK)" >&2
    said=1; sleep 5
  done
  trap 'rm -rf "$LOCK"' EXIT
  echo "$branch ($(date +%H:%M))" > "$LOCK/what"

  cd "$(git worktree list --porcelain | sed -n '1s/^worktree //p')"
  [[ $(git rev-parse --abbrev-ref HEAD) == "$BASE" ]] || die "Main checkout is not on $BASE"
  [[ -z $(git status --porcelain) ]] || die "Main checkout has uncommitted changes"
  git fetch -q origin
  git merge -q --ff-only "origin/$BASE"
  before=$(git rev-parse HEAD)

  if ! git merge -q --no-ff "$branch" -m "$message"; then
    git merge --abort
    die "Conflict merging $branch. Merge $BASE into the branch, resolve it there, try again."
  fi
  if ! python -m pytest tests/ --ignore=tests/test_renderer.py --ignore=tests/test_site_stats.py -q >/dev/null 2>&1; then
    git reset -q --hard "$before"
    die "Fast tests failed with $branch merged. $BASE is back at $before, nothing pushed."
  fi
  git push -q origin "$BASE"
  echo "Merged $branch into $BASE at $(git rev-parse --short HEAD)"
}

main "$@"
