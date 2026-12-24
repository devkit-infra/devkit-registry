#!/usr/bin/env bash
# Publishes this commit: moves main to it and tags every template version that is new, in one
# atomic push, after checking what cannot be taken back. A tag is forever (devkit caches a
# version for good) and registry.json on main is what the next `devkit ngs` and `devkit update`
# of everybody reads. So it refuses unless
#   - the working tree is clean and HEAD contains origin/main (main only moves forward);
#   - a component whose files changed since its tag has a new version (a change under a
#     published version reaches nobody who has that version cached);
#   - scripts/check.py passes;
#   - CI passed on this very commit. `check` runs on every branch: push the commit to one, then
#     run this; while the run is in progress it waits.
# main and the tags go out in one push because between the two nobody could create or update a
# service: registry.json would name a version whose tag is not there yet.
#
#   git push origin HEAD:refs/heads/next     # CI runs on the commit
#   scripts/publish.sh                       # waits for it, then pushes main and the tags
#   scripts/publish.sh --dry-run             # says what it would push, pushes nothing
#
# Needs git and python3, and gh or curl to ask GitHub for the checks of the commit.
set -euo pipefail

cd "$(dirname "$0")/.."
dry=""
case "${1:-}" in
  "") ;;
  --dry-run) dry=1 ;;
  *) echo "usage: scripts/publish.sh [--dry-run]" >&2; exit 2 ;;
esac
fail() { echo "publish: $*" >&2; exit 1; }

[ -z "$(git status --porcelain)" ] || fail "the working tree has changes that are not committed:"$'\n'"$(git status --short)"
git fetch -q origin main || fail "cannot fetch origin/main"
head=$(git rev-parse HEAD)
git merge-base --is-ancestor origin/main HEAD || fail "HEAD does not contain origin/main: rebase onto it, main only moves forward"

# Which versions are new. What is published is what origin says, not the tags of this clone.
# (grep reads a here-string and never `grep -q` on a pipe: with pipefail, a grep that leaves at
# the first match kills the writer, and "found" would read as "not found".)
remote_tags=$(git ls-remote --tags origin) || fail "cannot list the tags of origin"
new=""
while read -r name version; do
  tag="$name/v$version"
  if grep "refs/tags/$tag\$" <<<"$remote_tags" >/dev/null; then
    git fetch -q origin "refs/tags/$tag:refs/tags/$tag" 2>/dev/null || fail "the tag $tag of this clone is not the one on origin: delete it here (git tag -d $tag)"
    git diff --quiet "$tag" HEAD -- "components/$name" ||
      fail "components/$name changed since $tag and its version is still $version: raise it in component.json and registry.json, with a changelog entry (a published version never changes)"
  else
    git rev-parse -q --verify "refs/tags/$tag" >/dev/null &&
      fail "the tag $tag exists in this clone and not on origin: delete it (git tag -d $tag), this script makes the tags it pushes"
    new="$new $tag"
  fi
done < <(python3 -c 'import json; [print(n, c["version"]) for n, c in json.load(open("registry.json"))["components"].items()]')

if [ -z "$new" ] && [ "$head" = "$(git rev-parse origin/main)" ]; then
  echo "publish: nothing to do, origin/main is this commit and every version in registry.json has its tag"
  exit 0
fi

out=$(python3 scripts/check.py 2>&1) || fail "scripts/check.py does not pass:"$'\n'"$out"

# The checks GitHub ran on this commit: all of them, of every run (a branch push, the daily one).
slug=$(git remote get-url origin | sed -E 's#^(git@[^:]+:|ssh://[^/]+/|https?://[^/]+/)##; s#\.git$##')
checks() {
  local json
  if command -v gh >/dev/null 2>&1; then
    json=$(gh api "repos/$slug/commits/$head/check-runs?per_page=100") || return 1
  else
    json=$(curl -fsS -H "Accept: application/vnd.github+json" "https://api.github.com/repos/$slug/commits/$head/check-runs?per_page=100") || return 1
  fi
  printf '%s' "$json" | python3 -c '
import json, sys
runs = json.load(sys.stdin).get("check_runs", [])
red = sorted({"%s (%s)" % (r["name"], r["conclusion"]) for r in runs if r["status"] == "completed" and r["conclusion"] not in ("success", "skipped", "neutral")})
running = sorted({r["name"] for r in runs if r["status"] != "completed"})
if not runs: print("none")
elif red: print("red " + ", ".join(red))
elif running: print("running " + ", ".join(running))
else: print("green " + ", ".join(sorted({r["name"] for r in runs})))'
}
waited=0
poll=${PUBLISH_POLL_SECONDS:-20} # the tests of this script poll faster
while :; do
  state=$(checks) || fail "cannot ask GitHub for the checks of ${head:0:7} ($slug)"
  case "$state" in
    green*) echo "publish: CI passed on ${head:0:7}: ${state#green }"; break ;;
    red*) fail "CI failed on ${head:0:7}: ${state#red }. Nothing was pushed; fix it in a new commit and push that to the branch" ;;
    none)
      # nothing yet: either the commit was never pushed, or GitHub has not started the run
      grep "^$head" <<<"$(git ls-remote origin)" >/dev/null ||
        fail "GitHub has no checks for ${head:0:7} and no branch of origin points at it: push it to a branch first (git push origin HEAD:refs/heads/next)"
      [ "$waited" -lt 180 ] || fail "GitHub started no check for ${head:0:7} in three minutes; look at the Actions page"
      state="running (not started yet)" ;;
  esac
  case "$state" in running*)
    [ "$waited" -lt 2400 ] || fail "CI is still running on ${head:0:7} after 40 minutes: ${state#running }"
    [ $((waited % 60)) -ne 0 ] || echo "publish: waiting for CI on ${head:0:7}: ${state#running }"
    sleep "$poll"; waited=$((waited + poll)) ;;
  esac
done

refs="HEAD:refs/heads/main"
for tag in $new; do refs="$refs refs/tags/$tag"; done
if [ -n "$dry" ]; then
  echo "publish: would run: git push --atomic origin $refs"
  exit 0
fi
for tag in $new; do git tag "$tag" "$head"; done
# shellcheck disable=SC2086
if ! git push --atomic origin $refs; then
  for tag in $new; do git tag -d "$tag" >/dev/null; done
  fail "the push was refused and nothing was published; the tags made for it are gone again"
fi
echo "publish: main is ${head:0:7}${new:+, new:$new}"
[ -z "$new" ] || echo "publish: raw.githubusercontent.com keeps registry.json for up to 300 s; devkit sees the new versions after that"
