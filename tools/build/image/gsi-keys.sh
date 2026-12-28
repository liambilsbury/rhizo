#!/bin/bash
# GSI signing key generator and sign_target_files_apks key argument printer
set -uo pipefail

# print a [gsi-keys] line to stderr
log() { echo "[gsi-keys] $*" >&2; }
# print the usage text
usage() {
  cat <<'EOF'
gsi-keys.sh <target-files.zip> <keys dir>
EOF
}

DEFAULT_KEYS=(releasekey platform shared media networkstack sdk_sandbox)
SECURITY_DIR=build/make/target/product/security

# create keys/name.pk8 and keys/name.x509.pem if absent
make_cert_key() {
  local keys="$1" name="$2"
  [[ -f "$keys/$name.pk8" && -f "$keys/$name.x509.pem" ]] && return 0
  ( cd "$keys" && "$MAKE_KEY" "$name" "/O=Rhizo/CN=$name" </dev/null >/dev/null 2>&1 )
  [[ -s "$keys/$name.pk8" && -s "$keys/$name.x509.pem" ]] || { log "failed to create key $name"; return 1; }
  chmod 0600 "$keys/$name.pk8"
  log "created key $name"
}

# create an RSA keys/name.pem for an apex payload or an AVB footer if absent
make_payload_key() {
  local keys="$1" name="$2" bits="${3:-${PAYLOAD_KEY_BITS:-4096}}"
  [[ -f "$keys/$name.pem" ]] && return 0
  openssl genrsa -out "$keys/$name.pem" "$bits" >/dev/null 2>&1 \
    || { log "failed to create payload key $name"; return 1; }
  chmod 0600 "$keys/$name.pem"
  log "created payload key $name"
}

# create the keys of META apkcerts.txt and apexkeys.txt and print the sign_target_files_apks key arguments
make_keys() {
  local meta="$1" keys="$2" k cert base apex
  for k in "${DEFAULT_KEYS[@]}"; do make_cert_key "$keys" "$k" || return 1; done
  for k in system vbmeta; do
    make_payload_key "$keys" "avb_$k" 4096 || return 1
    printf '%s\n' "--avb_${k}_key" "$keys/avb_$k.pem" "--avb_${k}_algorithm" SHA256_RSA4096
  done
  while read -r cert; do
    [[ -z "$cert" || "$cert" == PRESIGNED ]] && continue
    cert="${cert%.x509.pem}"; base="${cert##*/}"
    [[ "$cert" == "$SECURITY_DIR/$base" && " ${DEFAULT_KEYS[*]} testkey devkey " == *" $base "* ]] && continue
    make_cert_key "$keys" "$base" || return 1
    printf '%s\n' -k "$cert=$keys/$base"
  done < <(sed -n 's/.*certificate="\([^"]*\)".*/\1/p' "$meta/apkcerts.txt" | sort -u)
  while read -r apex cert; do
    [[ -z "$cert" || "$cert" == PRESIGNED ]] && continue
    base="${apex%.apex}"
    make_cert_key "$keys" "$base" && make_payload_key "$keys" "$base" || return 1
    printf '%s\n' --extra_apks "$apex=$keys/$base" --extra_apex_payload_key "$apex=$keys/$base.pem"
  done < <(sed -n 's/^name="\([^"]*\)".*container_certificate="\([^"]*\)".*/\1 \2/p' "$meta/apexkeys.txt")
}

[[ $# -eq 2 ]] || { usage >&2; exit 2; }
TF="$1" KEYS="$2"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
MAKE_KEY="${MAKE_KEY:-$(readlink -f "${RHIZO_AOSP_DIR:-$ROOT/aosp-android16-qpr2}")/development/tools/make_key}"
[[ -x "$MAKE_KEY" ]] || { log "no $MAKE_KEY"; exit 1; }
mkdir -p "$KEYS" && chmod 0700 "$KEYS"
[[ -n "$(ls -A "$KEYS")" ]] || log "$KEYS is empty"
META=$(mktemp -d)
trap 'rm -rf "$META"' EXIT
unzip -q -o "$TF" META/apkcerts.txt META/apexkeys.txt -d "$META" || { log "failed to extract META/apkcerts.txt and META/apexkeys.txt from $TF"; exit 1; }
make_keys "$META/META" "$KEYS"
