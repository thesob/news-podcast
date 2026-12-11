#!/usr/bin/env bash
# Did today's episode actually reach listeners? For every edition, checks that the
# LIVE feed (GitHub Pages) lists the episode and that its audio URL works.
#
# If an episode is missing live but present in the repo's feed, the build worked
# and the Pages deploy did not (e.g. a deploy timeout). Then it requests a fresh
# Pages build and waits for the episode to appear. Anything still missing at the
# end fails the script, so the scheduled workflow fails and GitHub emails the
# owner.
#
# Usage: scripts/check_published.sh [YYYY-MM-DD]   (default: today, UTC)
# Env:   PODCAST_BASE_URL (required); GITHUB_REPOSITORY + GH_TOKEN to allow the
#        Pages rebuild; WAIT_SECONDS (default 1200) for how long to wait after it.
set -uo pipefail

DATE="${1:-$(date -u +%F)}"
BASE="${PODCAST_BASE_URL:?PODCAST_BASE_URL not set}"
BASE="${BASE%/}"
WAIT_SECONDS="${WAIT_SECONDS:-1200}"
cd "$(dirname "$0")/.."

# en keeps the flat paths; every other edition lives under its id.
editions() {
  for d in editions/*/; do
    id=$(basename "$d")
    if [ "$id" = en ]; then echo "en|"; else echo "$id|$id/"; fi
  done
}

# Prints the enclosure URL of DATE's item in the feed on stdin, if any.
enclosure_for_date() {
  grep -o "<enclosure url=\"[^\"]*/episodes/$DATE\.mp3\"" | head -1 | sed 's/.*url="//; s/"$//'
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

pending=()
broken_audio=()
for e in $(editions); do
  id=${e%%|*}; prefix=${e#*|}
  reason=$(check_live "$prefix"); rc=$?
  if [ $rc -eq 0 ]; then
    echo "[$id] OK: $DATE is live"
  elif [ $rc -eq 2 ]; then
    echo "::error::[$id] $DATE is in the live feed but its $reason: check the audio bucket"
    broken_audio+=("$e")
  else
    echo "[$id] NOT LIVE: $reason"
    pending+=("$e")
  fi
done
[ ${#pending[@]} -eq 0 ] && [ ${#broken_audio[@]} -eq 0 ] && exit 0
[ ${#pending[@]} -eq 0 ] && exit 1

# Separate "build never happened" from "Pages didn't deploy it".
deploy_problem=false
for e in "${pending[@]}"; do
  id=${e%%|*}; prefix=${e#*|}
  if [ -f "docs/${prefix}feed.xml" ] && [ -n "$(enclosure_for_date < "docs/${prefix}feed.xml")" ]; then
    echo "[$id] the repo feed has $DATE, so the GitHub Pages deploy is what failed"
    deploy_problem=true
  else
    echo "::error::[$id] no $DATE episode in the repo either: check the daily email, the Apps Script bridge and the 'Build podcast episode' run"
  fi
done

if $deploy_problem && [ -n "${GITHUB_REPOSITORY:-}" ]; then
  echo "Requesting a new GitHub Pages build..."
  gh api -X POST "repos/$GITHUB_REPOSITORY/pages/builds" --silent \
    || echo "::warning::could not request a Pages build"
  waited=0
  while [ "$waited" -lt "$WAIT_SECONDS" ]; do
    sleep 60; waited=$((waited + 60))
    still=()
    for e in "${pending[@]}"; do
      check_live "${e#*|}" >/dev/null || still+=("$e")
    done
    pending=("${still[@]+"${still[@]}"}")
    if [ ${#pending[@]} -eq 0 ]; then
      echo "Missing episodes are live after the rebuild (${waited}s)."
      [ ${#broken_audio[@]} -eq 0 ] && exit 0 || exit 1
    fi
  done
fi

for e in "${pending[@]}"; do
  echo "::error::[${e%%|*}] $DATE is still not live at $BASE/${e#*|}feed.xml"
done
exit 1
