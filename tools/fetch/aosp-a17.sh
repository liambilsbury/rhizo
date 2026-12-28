#!/bin/bash
# android17-release checkout sync and pin check for the a17 GSI
set -uo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CACHE="${RHIZO_INPUT_CACHE:-$HOME/.cache/rhizo/inputs}"
AOSP_A17_DIR="${RHIZO_AOSP_A17_DIR:-$CACHE/aosp/android17}"
AOSP_MANIFEST_URL=https://android.googlesource.com/platform/manifest
AOSP_A17_MANIFEST_BRANCH=android17-release
AOSP_A17_MANIFEST_COMMIT=29ace668ae756c7b8917c57abb440f6518844b0c
AOSP_A17_BUILD_ID=CP2A.260605.016

# print an [aosp-a17] line to stderr
log() { echo "[aosp-a17] $*" >&2; }

# print the usage text
usage() {
  cat <<'EOF'
aosp-a17.sh [--sync]
EOF
}

# check a checkout's manifest branch, manifest commit and BUILD_ID against the pin
validate() {
  local d="$1" rev commit id
  [[ -d "$d/.repo/manifests" ]] || { log "$d has no .repo/manifests"; return 1; }
  rev=$(sed -n 's/.*<default[^>]*revision="\([^"]*\)".*/\1/p' "$d/.repo/manifests/default.xml" | head -1)
  [[ "$rev" == "$AOSP_A17_MANIFEST_BRANCH" ]] || { log "default revision of $d/.repo/manifests/default.xml is '$rev', expected $AOSP_A17_MANIFEST_BRANCH"; return 1; }
  commit=$(git -C "$d/.repo/manifests" rev-parse HEAD 2>/dev/null)
  [[ "$commit" == "$AOSP_A17_MANIFEST_COMMIT" ]] || { log "manifest commit of $d is '$commit', expected $AOSP_A17_MANIFEST_COMMIT"; return 1; }
  id=$(sed -n 's/^BUILD_ID=//p' "$d/build/make/core/build_id.mk")
  [[ "$id" == "$AOSP_A17_BUILD_ID" ]] || { log "BUILD_ID of $d is '$id', expected $AOSP_A17_BUILD_ID"; return 1; }
}

# repo init and sync the pinned checkout into a directory, resuming a partial one
sync_checkout() {
  local d="$1"
  mkdir -p "$d" && : > "$d/.rhizo-sync-started"
  ( cd "$d" && repo init -q --repo-rev=v2.69 -u "$AOSP_MANIFEST_URL" -b "$AOSP_A17_MANIFEST_COMMIT" --partial-clone --clone-filter=blob:none </dev/null \
      && { repo sync -q -c -j8 </dev/null \
           || { log "repo sync -j8 failed"; repo sync -q -c -j2 </dev/null; }; } ) \
    || { log "repo init or repo sync failed in $d"; return 1; }
  validate "$d" || return 1
  printf '%s\n' "$AOSP_A17_MANIFEST_COMMIT" > "$d/.rhizo-input"
}

# validate or sync the checkout and link aosp-android17 to the checkout
setup() {
  local sync="$1" d="$AOSP_A17_DIR" link="$REPO_ROOT/aosp-android17"
  if [[ -L "$link" ]]; then
    validate "$link" || return 1
    log "ok aosp-android17 -> $(readlink -f "$link")"; return 0
  fi
  [[ -e "$link" ]] && { log "$link exists and is not a symlink"; return 1; }
  if [[ ! -d "$d/.repo" || ( -f "$d/.rhizo-sync-started" && ! -f "$d/.rhizo-input" ) ]]; then
    (( sync )) || {
      log "no complete checkout at $d for $AOSP_A17_MANIFEST_BRANCH manifest commit $AOSP_A17_MANIFEST_COMMIT"
      return 1
    }
    sync_checkout "$d" || return 1
  fi
  validate "$d" || return 1
  ln -s "$d" "$link" || return 1
  log "ok aosp-android17 -> $d"
}

case "${1:-}" in
  --sync) setup 1 ;;
  "") setup 0 ;;
  *) usage >&2; exit 2 ;;
esac
