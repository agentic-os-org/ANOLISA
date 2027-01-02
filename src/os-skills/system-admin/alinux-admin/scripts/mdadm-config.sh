#!/usr/bin/env bash
set -euo pipefail

CONFIG_FILE="${MDADM_CONFIG_FILE:-/etc/mdadm.conf}"
INITRAMFS_CMD="${MDADM_INITRAMFS_CMD:-dracut -f}"
TMP_MERGED=""
TMP_STAGE=""
TMP_BACKUP=""
ACTIVE_PID=""

SUDO_CMD=()
if [ -n "${SUDO+x}" ]; then
  if [ -n "$SUDO" ]; then
    read -ra SUDO_CMD <<< "$SUDO"
  fi
elif [ "$(id -u)" -ne 0 ]; then
  SUDO_CMD=(sudo)
fi

usage() {
  printf '%s\n' \
    'Usage: mdadm-config.sh [--dry-run] [--config <path>]' \
    '' \
    'Merge mdadm --detail --scan output into the Alinux4 mdadm config' \
    '(default /etc/mdadm.conf), preserving existing MAILADDR, PROGRAM, ARRAY' \
    'and comment lines, then rebuild initramfs with dracut -f.' \
    'Give a file path for --config. A required backup must be a regular file' \
    'or absent. A failed copy leaves any previous backup intact.' \
    'Prefix a file named like an option with ./, for example --config ./--dry-run.' \
    '' \
    'Requires root privileges: run as root or with sudo, for example:' \
    '  sudo bash scripts/mdadm-config.sh' \
    '' \
    'Back up the existing config to <config>.bak and replace it atomically' \
    'only when adding entries, cleaning up temp files on exit or HUP/INT/TERM' \
    '(preserving failure or signal statuses 129/130/143). An unchanged scan' \
    'still retries dracut. Use --dry-run to print commands without changes.' \
    'On interruption, send TERM then KILL if the active child persists.' \
    'MDADM_TERM_GRACE_SECONDS sets the grace period (1-60, default 5).'
}

run_privileged() {
  if [ "${#SUDO_CMD[@]}" -gt 0 ]; then
    "${SUDO_CMD[@]}" "$@"
  else
    "$@"
  fi
}

cmd_prefix() {
  if [ "${#SUDO_CMD[@]}" -gt 0 ]; then
    printf '%s ' "${SUDO_CMD[*]}"
  fi
}

signal_active_child() {
  if [ "${#SUDO_CMD[@]}" -gt 0 ]; then
    run_privileged kill "-$1" "$ACTIVE_PID" 2>/dev/null && return 0
  fi
  kill "-$1" "$ACTIVE_PID" 2>/dev/null || true
}

active_child_pending() {
  # Plain jobs -p also includes completed jobs not yet reaped by wait.
  [[ "$(jobs -pr)" == "$ACTIVE_PID" || "$(jobs -ps)" == "$ACTIVE_PID" ]]
}

stop_active_child() {
  [ -n "$ACTIVE_PID" ] || return 0
  local grace="${MDADM_TERM_GRACE_SECONDS:-5}" tick
  # Validate before arithmetic, including when cleaning up after a failure.
  [[ "$grace" =~ ^([1-9]|[1-5][0-9]|60)$ ]] || grace=5

  # The script runs one background job at a time. Check Bash's job table
  # so we can also track a privileged child without polling through sudo.
  signal_active_child TERM
  for ((tick = 0; tick < grace * 10; tick++)); do
    active_child_pending || break
    sleep 0.1 || break
  done
  if active_child_pending; then
    signal_active_child KILL
  fi
  wait "$ACTIVE_PID" 2>/dev/null || true
  ACTIVE_PID=""
}

wait_active_child() {
  local rc=0
  ACTIVE_PID=$!
  wait "$ACTIVE_PID" || rc=$?
  ACTIVE_PID=""
  return "$rc"
}

handle_signal() {
  local rc="$1"
  trap '' HUP INT TERM
  exit "$rc"
}

cleanup_temp_files() {
  local status=$?
  trap - EXIT
  trap '' HUP INT TERM
  set +e
  stop_active_child
  if [ -n "$TMP_BACKUP" ]; then
    run_privileged rm -f -- "$TMP_BACKUP" || true
    TMP_BACKUP=""
  fi
  if [ -n "$TMP_STAGE" ]; then
    run_privileged rm -f -- "$TMP_STAGE" || true
    TMP_STAGE=""
  fi
  if [ -n "$TMP_MERGED" ]; then
    rm -f -- "$TMP_MERGED" || true
    TMP_MERGED=""
  fi
  exit "$status"
}

print_dry_run() {
  local config_file="$1"
  local config_dir tmp_file
  config_dir=$(dirname "$config_file")
  tmp_file="$config_dir/.$(basename "$config_file").tmp.$$"
  printf '%smdadm --detail --scan\n' "$(cmd_prefix)"
  printf '# Only when adding new entries:\n'
  printf '%smkdir -p %s\n' "$(cmd_prefix)" "$config_dir"
  printf '%stee %s < merged config\n' "$(cmd_prefix)" "$tmp_file"
  if [ -f "$config_file" ]; then
    printf "backup_tmp=\$(%smktemp %q/.mdadm.bak.XXXXXXXX)\n" "$(cmd_prefix)" "$config_dir"
    printf "%scp -p %q \"\$backup_tmp\"\n" "$(cmd_prefix)" "$config_file"
    printf "%smv -fT -- \"\$backup_tmp\" %q.bak\n" "$(cmd_prefix)" "$config_file"
  fi
  printf '%smv -f %s %s\n' "$(cmd_prefix)" "$tmp_file" "$config_file"
  printf '# Rebuild even if the config is unchanged:\n'
  printf '%s%s\n' "$(cmd_prefix)" "$INITRAMFS_CMD"
}

check_array_names() {
  # mdadm rejects duplicate device names even when ARRAY options differ.
  # Read words without expanding them. A quoted part can contain spaces.
  LC_ALL=C awk '
    function next_word(    value, part) {
      sub(/^[ \t]+/, "")
      if (/^#/) return ""
      while (match($0, /^([^ \t"\047]+|"[^"]*"|\047[^\047]*\047)/)) {
        part = substr($0, 1, RLENGTH)
        $0 = substr($0, RLENGTH + 1)
        if (part ~ /^["\047]/) part = substr(part, 2, length(part) - 2)
        value = value part
      }
      return value
    }

    # Whitespace continues the preceding directive. ARR and ARRA are valid.
    /^[ \t]*($|#)/ { next }
    /^[^ \t]/ { need_name = (toupper(next_word()) ~ /^ARR(AY?)?$/) }
    need_name {
      while ((name = next_word()) != "") {
        if (name !~ /^\// && index(name, "=")) continue
        need_name = 0
        if (tolower(name) == "<ignore>") break
        if (name in seen) {
          print "Conflicting ARRAY entries for " name ". Check the config and scan before retrying."
          exit 1
        }
        seen[name] = 1
        break
      }
    }
  ' "$1" >&2
}

write_config() {
  local config_file="$1"
  local scan
  scan=$(run_privileged mdadm --detail --scan)
  if [ -z "$scan" ]; then
    echo "No mdadm arrays found" >&2
    return 1
  fi

  local config_dir tmp_file merged line
  local config_exists=0 added=0
  config_dir=$(dirname "$config_file")
  tmp_file="$config_dir/.$(basename "$config_file").tmp.$$"
  if run_privileged test -f "$config_file"; then
    config_exists=1
  elif run_privileged test -d "$config_file"; then
    printf 'Cannot save mdadm config: %s is a directory\n' "$config_file" >&2
    return 1
  fi

  merged=$(mktemp)
  TMP_MERGED="$merged"
  if [ "$config_exists" -eq 1 ]; then
    ${SUDO_CMD[@]+"${SUDO_CMD[@]}"} cat "$config_file" > "$merged" &
    wait_active_child
    if [ -s "$merged" ] && [ "$(tail -c 1 "$merged" | wc -l)" -eq 0 ]; then
      printf '\n' >> "$merged"
    fi
  fi

  while IFS= read -r line; do
    [ -n "$line" ] || continue
    if ! grep -qxF -- "$line" "$merged"; then
      printf '%s\n' "$line" >> "$merged"
      added=1
    fi
  done <<< "$scan"

  check_array_names "$merged"

  # Retrying a failed dracut must not replace the pre-merge backup
  # with the merged file. Clean up the merged temp file before dracut runs.
  if [ "$added" -eq 0 ]; then
    rm -f -- "$merged"
    TMP_MERGED=""
    return 0
  fi

  # Do not replace a link or special file when publishing the backup.
  if [ "$config_exists" -eq 1 ]; then
    if run_privileged test -d "$config_file.bak"; then
      printf 'Cannot save mdadm backup: %s.bak is a directory\n' "$config_file" >&2
      return 1
    fi
    if run_privileged test -L "$config_file.bak" ||
       { run_privileged test -e "$config_file.bak" && ! run_privileged test -f "$config_file.bak"; }; then
      printf 'Cannot save mdadm backup: expected a regular file at %s.bak\n' "$config_file" >&2
      return 1
    fi
  fi

  run_privileged mkdir -p "$config_dir"
  TMP_STAGE="$tmp_file"
  # Run staging and backup asynchronously under wait so HUP/INT/TERM traps
  # fire immediately instead of blocking until the child finishes.
  ${SUDO_CMD[@]+"${SUDO_CMD[@]}"} tee "$tmp_file" < "$merged" >/dev/null &
  wait_active_child
  if [ "$config_exists" -eq 1 ]; then
    # A failed or interrupted cp must leave the previous backup intact.
    TMP_BACKUP=$(run_privileged mktemp "$config_dir/.mdadm.bak.XXXXXXXX")
    ${SUDO_CMD[@]+"${SUDO_CMD[@]}"} cp -p "$config_file" "$TMP_BACKUP" &
    wait_active_child
    run_privileged mv -fT -- "$TMP_BACKUP" "$config_file.bak"
    TMP_BACKUP=""
  fi
  run_privileged mv -f "$tmp_file" "$config_file"
  TMP_STAGE=""
  rm -f -- "$merged"
  TMP_MERGED=""
}

initramfs_token_count() {
  local cmd_string="$1"
  local -a tokens=()
  read -ra tokens <<< "$cmd_string" || true
  printf '%s\n' "${#tokens[@]}"
}

validate_initramfs_command() {
  local cmd_string="$1"
  if [ "$(initramfs_token_count "$cmd_string")" -eq 0 ]; then
    echo "Empty initramfs command" >&2
    return 1
  fi
  return 0
}

rebuild_initramfs() {
  local cmd_string="$1"
  validate_initramfs_command "$cmd_string" || return 1
  local cmd=()
  read -ra cmd <<< "$cmd_string" || true
  ${SUDO_CMD[@]+"${SUDO_CMD[@]}"} "${cmd[@]}" &
  wait_active_child
}

main() {
  local dry_run=0
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --dry-run) dry_run=1 ;;
      -h|--help) usage; return 0 ;;
      --config)
        shift
        # A missing path must not turn --dry-run into a write.
        case "${1-}" in
          ''|--dry-run|--config|-h|--help)
            echo "Missing config path" >&2
            return 2
            ;;
        esac
        CONFIG_FILE="$1"
        ;;
      *) echo "Unknown option: $1" >&2; usage >&2; return 2 ;;
    esac
    shift
  done

  if [[ -n "${HOME:-}" ]]; then
    case "$CONFIG_FILE" in
      "~") CONFIG_FILE="$HOME" ;;
      "~/"*) CONFIG_FILE="$HOME/${CONFIG_FILE:2}" ;;
    esac
  fi

  if [[ "$CONFIG_FILE" == -* ]]; then
    CONFIG_FILE="./$CONFIG_FILE"
  fi

  # An initramfs command that only has whitespace would run nothing at all,
  # so reject it before the config or its backup is touched.
  validate_initramfs_command "$INITRAMFS_CMD" || return 1

  if [ "$dry_run" -eq 1 ]; then
    print_dry_run "$CONFIG_FILE"
    return 0
  fi

  trap cleanup_temp_files EXIT
  trap 'handle_signal 129' HUP
  trap 'handle_signal 130' INT
  trap 'handle_signal 143' TERM
  write_config "$CONFIG_FILE"
  rebuild_initramfs "$INITRAMFS_CMD"
}

main "$@"
