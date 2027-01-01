#!/usr/bin/env bash
#
# Container startup wrapper for agent-sec-core.
#
# Validates every runtime and data path before creating directories or
# changing permissions. Unsafe pre-existing paths are rejected without touching
# their targets, so the daemon never inherits permissions changed by startup.
set -euo pipefail

readonly DEFAULT_SOCKET="/run/agent-sec-core/daemon.sock"
readonly DEFAULT_DATA_DIR="/var/lib/agent-sec"
readonly DAEMON_BIN="${AGENT_SEC_DAEMON_BIN:-/usr/bin/agent-sec-daemon}"
readonly CURRENT_UID="$(id -u)"

export AGENT_SEC_DAEMON_SOCKET="${AGENT_SEC_DAEMON_SOCKET:-$DEFAULT_SOCKET}"
export AGENT_SEC_DATA_DIR="${AGENT_SEC_DATA_DIR:-$DEFAULT_DATA_DIR}"

STAT_STYLE=""
RUNTIME_DIR_MISSING=0
DATA_DIR_MISSING=0
POLICY_CHMOD_COUNT=0
POLICY_CHMOD_PATHS=()

die() {
  printf 'agent-sec-core wrapper: %s\n' "$*" >&2
  exit 1
}

detect_stat_style() {
  if stat -c '%u' / >/dev/null 2>&1; then
    STAT_STYLE="gnu"
  else
    STAT_STYLE="bsd"
  fi
}

read_stat() {
  local path="$1"
  local fields
  local raw_mode
  if [[ "$STAT_STYLE" == "gnu" ]]; then
    fields="$(stat -c '%u %a %h' "$path")"
  else
    fields="$(stat -f '%u %p %l' "$path")"
  fi
  read -r STAT_OWNER raw_mode STAT_LINKS <<< "$fields"
  STAT_MODE="$(printf '%o' $(( (8#$raw_mode) & 07777 )))"
}

normalize_absolute_path() {
  local input="$1"
  [[ -n "$input" ]] || die "path must not be empty"
  [[ "$input" == /* ]] || die "path must be absolute: $input"

  local -a parts=()
  IFS='/' read -r -a parts <<< "$input"
  local component
  local normalized=""
  for component in "${parts[@]}"; do
    case "$component" in
      ""|".") continue ;;
      "..") die "path must not contain '..': $input" ;;
    esac
    normalized="${normalized}/${component}"
  done
  NORMALIZED_PATH="${normalized:-/}"
}

check_ancestor_dir() {
  local path="$1"
  local label="$2"

  if [[ -L "$path" ]]; then
    die "$label refuses symbolic link component: $path"
  fi
  if [[ ! -e "$path" ]]; then
    return 0
  fi
  if [[ ! -d "$path" ]]; then
    die "$label ancestor is not a directory: $path"
  fi

  read_stat "$path"
  if (( STAT_OWNER != 0 && STAT_OWNER != CURRENT_UID )); then
    die "$label ancestor must be owned by root or uid $CURRENT_UID: $path"
  fi
  local mode_value=$((8#$STAT_MODE))
  if (( (mode_value & 0022) != 0 )); then
    if (( STAT_OWNER != 0 || (mode_value & 01000) == 0 )); then
      die "$label ancestor must not be group/world writable: $path"
    fi
  fi
}

validate_directory_path() {
  local original="$1"
  local label="$2"
  local kind="$3"

  normalize_absolute_path "$original"
  local normalized="$NORMALIZED_PATH"
  [[ "$normalized" != "/" ]] || die "$label must not be the filesystem root: $original"

  local -a components=()
  IFS='/' read -r -a components <<< "${normalized#/}"
  local last_index=$(( ${#components[@]} - 1 ))
  local prefix=""
  local index
  for (( index = 0; index < last_index; index++ )); do
    prefix="${prefix}/${components[$index]}"
    check_ancestor_dir "$prefix" "$label"
  done

  local leaf="${prefix}/${components[$last_index]}"
  if [[ -L "$leaf" ]]; then
    die "$label refuses symbolic link: $leaf"
  fi

  if [[ "$kind" == "runtime" ]]; then
    validate_runtime_leaf "$leaf" "$label"
  else
    validate_data_leaf "$leaf" "$label"
  fi
}

validate_runtime_leaf() {
  local leaf="$1"
  local label="$2"

  if [[ ! -e "$leaf" ]]; then
    STATE_PATH_MISSING=1
    VALIDATED_PATH="$leaf"
    return 0
  fi
  [[ -d "$leaf" ]] || die "$label is not a directory: $leaf"

  read_stat "$leaf"
  if (( STAT_OWNER != CURRENT_UID )); then
    die "$label must be owned by uid $CURRENT_UID: $leaf"
  fi
  local mode_value=$((8#$STAT_MODE))
  if (( mode_value != 0700 )); then
    die "$label has unsafe permissions ($STAT_MODE): $leaf"
  fi
  STATE_PATH_MISSING=0
  VALIDATED_PATH="$leaf"
}

validate_data_leaf() {
  local leaf="$1"
  local label="$2"

  if [[ ! -e "$leaf" ]]; then
    STATE_PATH_MISSING=1
    VALIDATED_PATH="$leaf"
    return 0
  fi
  [[ -d "$leaf" ]] || die "$label is not a directory: $leaf"

  read_stat "$leaf"
  if (( STAT_OWNER != CURRENT_UID )); then
    die "$label must be owned by uid $CURRENT_UID: $leaf"
  fi
  local mode_value=$((8#$STAT_MODE))
  if (( (mode_value & 0022) != 0 )); then
    die "$label refuses group/world writable directory ($STAT_MODE): $leaf"
  fi
  if (( mode_value != 0700 )); then
    die "$label has unsafe permissions ($STAT_MODE): $leaf"
  fi
  STATE_PATH_MISSING=0
  VALIDATED_PATH="$leaf"
}

validate_policy_files() {
  local data_dir="$1"
  local policy_dir="$data_dir"
  local name
  local path
  for name in policy-state.db policy-state.lock policy-state.db-wal policy-state.db-shm policy-state.db-journal; do
    path="${policy_dir}/${name}"
    if [[ -L "$path" ]]; then
      die "policy state refuses symbolic link: $path"
    fi
    if [[ ! -e "$path" ]]; then
      continue
    fi
    [[ -f "$path" ]] || die "policy state is not a regular file: $path"
    read_stat "$path"
    if (( STAT_OWNER != CURRENT_UID )); then
      die "policy state must be owned by uid $CURRENT_UID: $path"
    fi
    if (( STAT_LINKS != 1 )); then
      die "policy state refuses hard-linked file (nlink=$STAT_LINKS): $path"
    fi
    local mode_value=$((8#$STAT_MODE))
    if (( mode_value != 0600 )); then
      POLICY_CHMOD_PATHS[$POLICY_CHMOD_COUNT]="$path"
      POLICY_CHMOD_COUNT=$((POLICY_CHMOD_COUNT + 1))
    fi
  done
}

apply_path_permissions() {
  if (( RUNTIME_DIR_MISSING )); then
    install -d -m 0700 "$RUNTIME_DIR"
  fi
  if (( DATA_DIR_MISSING )); then
    install -d -m 0700 "$DATA_DIR"
  fi
  if (( POLICY_CHMOD_COUNT > 0 )); then
    local index
    local path
    for (( index = 0; index < POLICY_CHMOD_COUNT; index++ )); do
      path="${POLICY_CHMOD_PATHS[$index]}"
      chmod 0600 "$path"
    done
  fi
}

detect_stat_style

normalize_absolute_path "$AGENT_SEC_DAEMON_SOCKET"
SOCKET_PATH="$NORMALIZED_PATH"
[[ "$SOCKET_PATH" != "/" ]] || die "AGENT_SEC_DAEMON_SOCKET must name a socket file"
SOCKET_NAME="${SOCKET_PATH##*/}"
[[ "$SOCKET_NAME" != "daemon.lock" ]] || die "AGENT_SEC_DAEMON_SOCKET must not be daemon.lock"
if [[ "$SOCKET_PATH" == */* ]]; then
  RUNTIME_DIR="${SOCKET_PATH%/*}"
else
  RUNTIME_DIR="/"
fi
[[ -n "$RUNTIME_DIR" ]] || RUNTIME_DIR="/"

validate_directory_path "$RUNTIME_DIR" "AGENT_SEC_DAEMON_SOCKET runtime directory" "runtime"
RUNTIME_DIR="$VALIDATED_PATH"
RUNTIME_DIR_MISSING="$STATE_PATH_MISSING"

validate_directory_path "$AGENT_SEC_DATA_DIR" "AGENT_SEC_DATA_DIR" "data"
DATA_DIR="$VALIDATED_PATH"
DATA_DIR_MISSING="$STATE_PATH_MISSING"

validate_policy_files "$DATA_DIR"

apply_path_permissions

export AGENT_SEC_DAEMON_SOCKET="$SOCKET_PATH"
export AGENT_SEC_DATA_DIR="$DATA_DIR"

if (( $# == 0 )); then
  exec "$DAEMON_BIN" serve
fi
exec "$DAEMON_BIN" "$@"
