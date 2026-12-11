#!/usr/bin/env bash
# Did today's episode actually reach listeners? For every edition, checks that the
# LIVE feed (GitHub Pages) lists the episode and that its audio URL works.
#
# Used two ways (see .github/workflows/check-published.yml and verify-episode.yml):
#  - right after each episode build: DEPLOY_WAIT_SECONDS > 0 waits for the Pages
#    deploy of the new commit, and stops waiting early if GitHub reports that
#    deploy as failed;
#  - once a day on a timer, as the safety net for "nothing arrived at all".
#
# An edition that's missing live but present in the repo's feed means the build
# worked and the Pages deploy didn't: the script requests a new Pages build and
# waits for the episode. Missing from the repo too, or listed with audio that
# doesn't play: no waiting can fix that, so it fails straight away. Any failure
# exits non-zero, so the workflow fails and GitHub emails the owner.
#
# Usage: scripts/check_published.sh [YYYY-MM-DD]   (default: today, UTC)
# Env:   PODCAST_BASE_URL     required
#        EDITIONS             space-separated ids to check (default: all)
#        DEPLOY_WAIT_SECONDS  wait for the current deploy first (default 0)
#        WAIT_SECONDS         wait after requesting a rebuild (default 1200)
#        POLL_SECONDS         how often to re-check while waiting (default 30)
#        GITHUB_REPOSITORY + GH_TOKEN  enable reading/requesting Pages builds
set -uo pipefail

DATE="${1:-$(date -u +%F)}"
BASE="${PODCAST_BASE_URL:?PODCAST_BASE_URL not set}"
BASE="${BASE%/}"
WAIT_SECONDS="${WAIT_SECONDS:-1200}"
DEPLOY_WAIT_SECONDS="${DEPLOY_WAIT_SECONDS:-0}"
POLL_SECONDS="${POLL_SECONDS:-30}"
ONLY="${EDITIONS:-}"
REPO="${GITHUB_REPOSITORY:-}"
cd "$(dirname "$0")/.."
HEAD_SHA=$(git rev-parse HEAD 2>/dev/null || echo "")

# "id|url-prefix" per edition: en keeps the flat paths, others live under <id>/.
editions() {
  for d in editions/*/; do
    id=$(basename "$d")
    if [ -n "$ONLY" ] && [[ " $ONLY " != *" $id "* ]]; then continue; fi
    if [ "$id" = en ]; then echo "en|"; else echo "$id|$id/"; fi
  done
}

# Prints the enclosure URL of DATE's item in the feed on stdin, if any.
enclosure_for_date() {
  grep -o "<enclosure url=\"[^\"]*/episodes/$DATE\.mp3\"" | head -1 | sed 's/.*url="//; s/"$//'
}

in_repo() {
  [ -f "docs/${1}feed.xml" ] && [ -n "$(enclosure_for_date < "docs/${1}feed.xml")" ]
}

# 0 = live and playable; 1 = not in the live feed; 2 = listed but the audio
# doesn't play (a bucket problem, which a Pages rebuild can't fix).
# Reason on stdout.
check_live() {
  local prefix=$1 feed url code
  feed=$(curl -fsS --retry 3 --retry-all-errors --max-time 30 \
    "$BASE/${prefix}feed.xml?nocache=$(date +%s)") || { echo "live feed unreachable"; return 1; }
  url=$(enclosure_for_date <<<"$feed")
  [ -n "$url" ] || { echo "no $DATE item in live feed"; return 1; }
  code=$(curl -sS -o /dev/null -w '%{http_code}' --retry 3 --retry-all-errors \
    --max-time 30 -I "$url") || code=000
  [ "$code" = 200 ] || { echo "audio $url returned HTTP $code"; return 2; }
  return 0
}

# Status of the latest Pages build if it is for the commit we checked out
# ("built", "building", "errored", ...); empty when unknown or for another commit.
pages_status_for_head() {
  [ -n "$REPO" ] && [ -n "$HEAD_SHA" ] || return 0
  gh api "repos/$REPO/pages/builds/latest" --jq '.status + " " + .commit' 2>/dev/null \
    | awk -v sha="$HEAD_SHA" '$2 == sha { print $1 }'
}

if [ "$DEPLOY_WAIT_SECONDS" -gt 0 ] && [ -n "$REPO" ]; then
  echo "Pages build for ${HEAD_SHA:0:7}: $(pages_status_for_head || true) (empty = not started yet / newer commit)"
fi

failed=false
pending=()   # in the repo, not live yet: a deploy can still fix these

# Re-checks every pending edition; drops the ones that went live (or whose
# audio turned out broken, which is reported and counted as a failure).
recheck_pending() {
  local still=() e rc reason
  for e in "${pending[@]+"${pending[@]}"}"; do
    reason=$(check_live "${e#*|}"); rc=$?
    if [ $rc -eq 0 ]; then
      echo "[${e%%|*}] OK: $DATE is live"
    elif [ $rc -eq 2 ]; then
      echo "::error::[${e%%|*}] $DATE is in the live feed but its $reason: check the audio bucket"
      failed=true
    else
      still+=("$e")
    fi
  done
  pending=("${still[@]+"${still[@]}"}")
}

# 1. First look.
for e in $(editions); do
  id=${e%%|*}; prefix=${e#*|}
  reason=$(check_live "$prefix"); rc=$?
  if [ $rc -eq 0 ]; then
    echo "[$id] OK: $DATE is live"
  elif [ $rc -eq 2 ]; then
    echo "::error::[$id] $DATE is in the live feed but its $reason: check the audio bucket"
    failed=true
  elif in_repo "$prefix"; then
    echo "[$id] not live yet ($reason), but the repo feed has it"
    pending+=("$e")
  else
    echo "::error::[$id] no $DATE episode in the repo either: check the daily email, the Apps Script bridge and the 'Build podcast episode' run"
    failed=true
  fi
done

# 2. Right after a build: give the normal Pages deploy time to finish.
if [ ${#pending[@]} -gt 0 ] && [ "$DEPLOY_WAIT_SECONDS" -gt 0 ]; then
  echo "Waiting up to ${DEPLOY_WAIT_SECONDS}s for the Pages deploy of ${HEAD_SHA:0:7}..."
  waited=0
  while [ ${#pending[@]} -gt 0 ] && [ "$waited" -lt "$DEPLOY_WAIT_SECONDS" ]; do
    sleep "$POLL_SECONDS"; waited=$((waited + POLL_SECONDS))
    if [ "$(pages_status_for_head)" = errored ]; then
      recheck_pending
      [ ${#pending[@]} -gt 0 ] && echo "The Pages deploy of ${HEAD_SHA:0:7} failed (after ${waited}s)."
      break
    fi
    recheck_pending
  done
fi

# 3. Still missing although the repo has it: the deploy is what failed.
if [ ${#pending[@]} -gt 0 ] && [ -n "$REPO" ]; then
  echo "Requesting a new GitHub Pages build..."
  gh api -X POST "repos/$REPO/pages/builds" --silent \
    || echo "::warning::could not request a Pages build"
  waited=0
  while [ ${#pending[@]} -gt 0 ] && [ "$waited" -lt "$WAIT_SECONDS" ]; do
    sleep "$POLL_SECONDS"; waited=$((waited + POLL_SECONDS))
    recheck_pending
  done
  [ ${#pending[@]} -eq 0 ] && echo "Pending editions are live after the rebuild (${waited}s)."
fi

for e in "${pending[@]+"${pending[@]}"}"; do
  echo "::error::[${e%%|*}] $DATE is still not live at $BASE/${e#*|}feed.xml"
  failed=true
done
$failed && exit 1
exit 0
