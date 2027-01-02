#!/usr/bin/env bash
# Prints the tag to release for HEAD, or nothing if no release is due.
# The bump comes from the PR titles merged since the latest version tag:
#   "type!:" = major, "feat:" = minor, "docs:", "ci:", "test:" = none, other = patch
set -euo pipefail

latest=$(git tag -l 'v[0-9]*.[0-9]*.[0-9]*' | sort -V | tail -n1)
[ -n "$latest" ] || { echo "No version tag found" >&2; exit 1; }

prefix='^([a-z]+)(\([^)]*\))?(!?):'
bump=0
for commit in $(git rev-list --first-parent "$latest..HEAD"); do
  title=$(git show -s --format=%s "$commit")
  # A merge commit carries the PR title in its body.
  if [[ $title == "Merge pull request "* ]]; then
    title=$(git show -s --format=%b "$commit" | sed -n '/./{p;q;}')
  fi
  level=1
  if [[ $title =~ $prefix ]]; then
    case "${BASH_REMATCH[1]}" in
      feat) level=2 ;;
      docs | ci | test) level=0 ;;
    esac
    if [ -n "${BASH_REMATCH[3]}" ]; then level=3; fi
  fi
  if [ "$level" -gt "$bump" ]; then bump=$level; fi
done

IFS=. read -r major minor patch <<<"${latest#v}"
case $bump in
  1) echo "v$major.$minor.$((patch + 1))" ;;
  2) echo "v$major.$((minor + 1)).0" ;;
  3) echo "v$((major + 1)).0.0" ;;
esac
