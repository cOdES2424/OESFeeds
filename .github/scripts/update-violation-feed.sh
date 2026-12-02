#!/usr/bin/env bash
set -euo pipefail

collection=${1:?Provide the path to the collected search results}
candidate=$(git rev-parse HEAD)
git config user.name 'github-actions[bot]'
git config user.email '41898282+github-actions[bot]@users.noreply.github.com'

for attempt in 1 2 3; do
  git fetch origin refs/heads/main:refs/remotes/origin/main
  base=$(git rev-parse origin/main)
  if ! git diff --quiet "$candidate" "$base" -- ViolationSearch.py \
      .github/workflows/RunViolationSearch.yml .github/scripts/update-violation-feed.sh; then
    echo 'NOV code changed since checkout. A fresh run is required.'
    exit 1
  fi
  git checkout --detach "$base"
  python ViolationSearch.py --apply "$collection"
  git add -- violation_search_feed.xml
  if git diff --cached --quiet; then
    echo 'No RSS changes to commit.'
    exit 0
  fi
  git commit -m 'Update violation search RSS feed'
  if git push origin HEAD:refs/heads/main; then
    exit 0
  fi
  if [[ $(git ls-remote origin refs/heads/main | cut -f1) == "$base" ]]; then
    echo 'Push failed without a branch update. Check repository permissions and protection.'
    exit 1
  fi
  echo "Main advanced during attempt $attempt. Rebuilding from the newest feed."
done

echo 'Main continued to advance. No overwrite attempted.'
exit 1
