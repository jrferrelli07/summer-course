#!/usr/bin/env bash
# Publish only generated status files to a reviewable bot branch; never merge.
set -euo pipefail
base="$1"
shift
files=("$@")
for path in "${files[@]}"; do
  case "$path" in CURRENT_STATUS.md|STATUS_MANIFEST.json|REPOSITORY_STATUS_INDEX.md|REPOSITORY_STATUS_INDEX.json) ;; *) exit 2;; esac
done
if git diff --quiet -- "${files[@]}" && [[ -z "$(git ls-files --others --exclude-standard -- "${files[@]}")" ]]; then
  echo "No status changes"
  exit 0
fi
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
for path in "${files[@]}"; do cp -- "$path" "$tmp/$path"; done
# Never execute scripts from an existing automation branch.
existing="$(gh pr list --base "$base" --state open --limit 100 --json headRefName,isCrossRepository --jq '.[] | select(.isCrossRepository == false and (.headRefName | startswith("automation/repository-status-"))) | .headRefName')"
if [[ "$(printf '%s\n' "$existing" | grep -c . || true)" -gt 1 ]]; then
  echo "Multiple status PRs; review required"
  exit 1
fi
git restore --worktree --staged -- "${files[@]}" 2>/dev/null || true
# Generated untracked outputs may remain; remove only these exact generated paths if untracked.
for path in "${files[@]}"; do
  if ! git ls-files --error-unmatch "$path" >/dev/null 2>&1; then rm -f -- "$path"; fi
done
if [[ -n "$existing" ]]; then
  [[ "$existing" =~ ^automation/repository-status-[0-9]+$ ]] || exit 2
  git fetch origin "$existing"
  git switch --detach FETCH_HEAD
  # Existing PR may contain only allowed output changes.
  git diff --name-only "origin/$base...HEAD" | while IFS= read -r path; do
    case "$path" in CURRENT_STATUS.md|STATUS_MANIFEST.json|REPOSITORY_STATUS_INDEX.md|REPOSITORY_STATUS_INDEX.json) ;; *) exit 1;; esac
  done
  target="$existing"
else
  target="automation/repository-status-$GITHUB_RUN_ID"
  git switch -c "$target"
fi
for path in "${files[@]}"; do cp -- "$tmp/$path" "$path"; done
git add -- "${files[@]}"
if git diff --cached --quiet; then exit 0; fi
git -c user.name='github-actions[bot]' -c user.email='41898282+github-actions[bot]@users.noreply.github.com' commit -m 'chore: refresh generated repository status'
git push origin "HEAD:refs/heads/$target"
if [[ -z "$existing" ]]; then
  gh pr create --base "$base" --head "$target" --title 'chore: refresh generated repository status' --body 'Generated declared status only. Review and merge normally; no automatic merge or protection bypass.'
fi
