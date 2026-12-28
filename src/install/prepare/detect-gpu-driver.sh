#!/bin/bash
# GPU render node and build variant chooser
set -uo pipefail
log() { echo "[$(date '+%H:%M:%S')] $*" >&2; }

SYS_CLASS_DRM="${RHIZO_SYS_CLASS_DRM:-/sys/class/drm}"
ENV_FILE=""

# print a render node's kernel driver
driver_for_node() {
  local node="$1"
  local ue="$node/device/uevent" drv=""
  [[ -r "$ue" ]] || return 1
  drv=$(sed -n 's/^DRIVER=//p' "$ue")
  if [[ "$drv" == "virtio-pci" ]]; then
    local sub
    for sub in "$node"/device/virtio*; do
      [[ -r "$sub/uevent" ]] || continue
      drv=$(sed -n 's/^DRIVER=//p' "$sub/uevent")
      break
    done
  fi
  [[ -n "$drv" ]] && echo "$drv"
}

# return whether rhizo builds a variant for driver $1
supported_driver() {
  case "$1" in
    i915|amdgpu|virtio_gpu) return 0 ;;
    *) return 1 ;;
  esac
}

# map a GPU driver to a variant name
variant_for_driver() {
  case "$1" in
    i915) echo intel ;;
    amdgpu) echo amd ;;
    virtio_gpu) echo virgl ;;
    *) echo virgl ;;
  esac
}

# print a render node's video memory in bytes
vram_of() {
  local v
  v=$(cat "$1/device/mem_info_vram_total" 2>/dev/null) && [[ "$v" =~ ^[0-9]+$ ]] && echo "$v"
}

# print the sysfs render node for an override
override_node() {
  local dir="$1" want="$2" name r
  name=${want##*/}
  [[ "$name" =~ ^(renderD|card)[0-9]+$ || ! -L "$want" ]] || name=$(readlink -- "$want")
  name=${name##*/}
  case "$name" in
    renderD[0-9]*) [[ -e "$dir/$name" ]] && { echo "$dir/$name"; return 0; } ;;
    card[0-9]*)
      for r in "$dir"/renderD[0-9]*; do
        [[ -e "$r/device/drm/$name" ]] && { echo "$r"; return 0; }
      done ;;
  esac
  return 1
}

# print an env file's last value for a key
env_file_value() {
  local v
  v=$(sed -n "s/^[[:space:]]*$2=//p" "$1" 2>/dev/null | tail -1)
  v="${v#"${v%%[![:space:]]*}"}"
  v="${v%"${v##*[![:space:]]}"}"
  if [[ "$v" =~ ^\"(.*)\"$ || "$v" =~ ^\'(.*)\'$ ]]; then v="${BASH_REMATCH[1]}"; fi
  printf '%s' "$v"
}

# print the chosen render node
choose_node() {
  local dir="$1" want="${RHIZO_RENDER_NODE:-}" node drv vram best="" best_vram=-1 first="" supported=""
  [[ -z "$want" && -n "$ENV_FILE" ]] && want=$(env_file_value "$ENV_FILE" RHIZO_RENDER_NODE)
  if [[ -n "$want" ]]; then
    node=$(override_node "$dir" "$want") \
      || { log "RHIZO_RENDER_NODE=$want matches no render node under $dir"; return 1; }
    log "chose ${node##*/} for RHIZO_RENDER_NODE=$want"
    echo "$node"
    return 0
  fi
  local nodes=("$dir"/renderD*)
  [[ -e "${nodes[0]:-}" ]] || { log "no render node under $dir"; return 1; }
  for node in "${nodes[@]}"; do
    drv=$(driver_for_node "$node") || continue
    [[ -n "$drv" ]] || continue
    vram=$(vram_of "$node")
    log "candidate ${node##*/} driver $drv vram ${vram:-unknown}"
    [[ -n "$first" ]] || first=$node
    supported_driver "$drv" || continue
    [[ -n "$supported" ]] || supported=$node
    if [[ -n "$vram" ]] && (( vram > best_vram )); then best=$node best_vram=$vram; fi
  done
  [[ -n "$first" ]] || { log "no render node under $dir has a readable driver"; return 1; }
  if [[ -n "$best" ]]; then
    log "chose ${best##*/} with the most vram of the supported drivers"; echo "$best"
  elif [[ -n "$supported" ]]; then
    log "chose ${supported##*/}, the first node with a supported driver"; echo "$supported"
  else
    log "chose ${first##*/}, the first node, with no supported driver"; echo "$first"
  fi
}

# print the chosen node's variant
detect() {
  local dir="${1:-$SYS_CLASS_DRM}" node drv variant card="-" c dev="${RHIZO_DEV_DRI:-/dev/dri}"
  node=$(choose_node "$dir") || return 1
  drv=$(driver_for_node "$node") || { log "$node has no readable driver"; return 1; }
  variant=$(variant_for_driver "$drv")
  log "$node -> DRIVER=$drv -> $variant"
  if [[ "${2:-}" == --node ]]; then
    for c in "$node"/device/drm/card[0-9]*; do
      [[ "${c##*/}" =~ ^card[0-9]+$ ]] && { card="$dev/${c##*/}"; break; }
    done
    echo "$dev/${node##*/} $card $variant"
  else
    echo "$variant"
  fi
}

# make a fixture render node
fixture_node() {
  local root="$1" name="$2" drv="$3" vram="${4:-}" card="${5:-}"
  mkdir -p "$root/$name/device/drm"
  printf 'DRIVER=%s\n' "$drv" > "$root/$name/device/uevent"
  [[ -n "$vram" ]] && echo "$vram" > "$root/$name/device/mem_info_vram_total"
  [[ -n "$card" ]] && mkdir -p "$root/$name/device/drm/$card"
  return 0
}

PRINT=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --sys-class-drm) SYS_CLASS_DRM="$2"; shift 2 ;;
    --node) PRINT=--node; shift ;;
    --env-file) ENV_FILE="$2"; shift 2 ;;
    *) log "unknown argument $1"; exit 2 ;;
  esac
done
detect "$SYS_CLASS_DRM" $PRINT
