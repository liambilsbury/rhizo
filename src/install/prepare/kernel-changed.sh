#!/bin/bash

# print the kernel in the current tree manifest
tree_kernel() {
  python3 - "$1" 2>/dev/null <<'PY'
import json, os, sys
root = sys.argv[1]
try:
    key = os.path.basename(os.readlink(os.path.join(root, "current")))
    with open(os.path.join(root, key, "manifest.json")) as f:
        print(json.load(f).get("kernel") or "")
except (OSError, ValueError, AttributeError):
    pass
PY
}

# return whether the marker or tree kernel differs from the current kernel
kernel_changed() {
  local marker="$1" current="$2" root="${3:-}" marker_kernel tree
  [[ -s "$marker" ]] || return 1
  marker_kernel=$(sed -n 's/^kernel=//p' "$marker" | tail -1)
  [[ -n "$marker_kernel" ]] || return 1
  [[ "$marker_kernel" != "$current" ]] && return 0
  [[ -n "$root" ]] || return 1
  tree=$(tree_kernel "$root")
  [[ -n "$tree" && "$tree" != "$current" ]]
}

# print the marker version and payload version
payload_changed() {
  local marker_version="" payload_version=""
  [[ -s "$1" ]] && marker_version=$(sed -n 's/^version=//p' "$1" | tail -1)
  [[ -s "$2" ]] && payload_version=$(< "$2")
  [[ -n "$marker_version" && -n "$payload_version" && "$marker_version" != "$payload_version" ]] || return 1
  echo "$marker_version $payload_version"
}

[[ "${BASH_SOURCE[0]}" == "$0" ]] || return 0
set -uo pipefail
MARKER="${RHIZO_PREPARED_MARKER:-/var/lib/rhizo/.prepared}"
PREPARED_ROOT="${RHIZO_PREPARED_ROOT:-/var/lib/rhizo/prepared}"
PAYLOAD_VERSION="${RHIZO_PAYLOAD_VERSION:-/usr/lib/rhizo/VERSION}"

if kernel_changed "$MARKER" "$(uname -r)" "$PREPARED_ROOT" || payload_changed "$MARKER" "$PAYLOAD_VERSION" >/dev/null
then
  exit 0
fi
exit 1
