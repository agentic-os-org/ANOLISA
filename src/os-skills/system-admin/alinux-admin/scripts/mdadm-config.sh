#!/usr/bin/env bash
set -euo pipefail

CONFIG_FILE="${MDADM_CONFIG_FILE:-/etc/mdadm.conf}"
INITRAMFS_CMD="${MDADM_INITRAMFS_CMD:-dracut -f}"
TMP_MERGED=""
TMP_STAGE=""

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
    'Give a file path for --config. Neither it nor a required backup may be a directory.' \
    '' \
    'Requires root privileges: run as root or with sudo, for example:' \
    '  sudo bash scripts/mdadm-config.sh' \
    '' \
    'Back up the existing config to <config>.bak and replace it atomically' \
    'only when adding entries. An unchanged scan still retries dracut.' \
    'Use --dry-run to print the commands without changing anything.'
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

cleanup_temp_files() {
  local status=$?
  if [ -n "$TMP_MERGED" ]; then
    rm -f -- "$TMP_MERGED" || true
    TMP_MERGED=""
  fi
  if [ -n "$TMP_STAGE" ]; then
    run_privileged rm -f -- "$TMP_STAGE" || true
    TMP_STAGE=""
  fi
  return "$status"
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
    printf '%scp -p %s %s.bak\n' "$(cmd_prefix)" "$config_file" "$config_file"
  fi
  printf '%smv -f %s %s\n' "$(cmd_prefix)" "$tmp_file" "$config_file"
  printf '# Rebuild even if the config is unchanged:\n'
  printf '%s%s\n' "$(cmd_prefix)" "$INITRAMFS_CMD"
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

  trap cleanup_temp_files EXIT
  merged=$(mktemp)
  TMP_MERGED="$merged"
  if [ "$config_exists" -eq 1 ]; then
    run_privileged cat "$config_file" > "$merged"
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

  # Retrying a failed dracut must not replace the pre-merge backup
  # with the merged file. main still runs dracut and EXIT cleans up.
  if [ "$added" -eq 0 ]; then
    return 0
  fi

  # cp would put the old config inside a directory, possibly overwriting a
  # saved file there. Only check this destination when we need a backup.
  if [ "$config_exists" -eq 1 ] && run_privileged test -d "$config_file.bak"; then
    printf 'Cannot save mdadm backup: %s.bak is a directory\n' "$config_file" >&2
    return 1
  fi

  run_privileged mkdir -p "$config_dir"
  TMP_STAGE="$tmp_file"
  run_privileged tee "$tmp_file" < "$merged" >/dev/null
  if [ "$config_exists" -eq 1 ]; then
    run_privileged cp -p "$config_file" "$config_file.bak"
  fi
  run_privileged mv -f "$tmp_file" "$config_file"
  TMP_STAGE=""
  rm -f -- "$merged"
  TMP_MERGED=""
}

rebuild_initramfs() {
  local cmd_string="$1"
  if [ -z "$cmd_string" ]; then
    echo "Empty initramfs command" >&2
    return 1
  fi
  local cmd=()
  read -ra cmd <<< "$cmd_string"
  run_privileged "${cmd[@]}"
}

main() {
  local dry_run=0
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --dry-run) dry_run=1 ;;
      -h|--help) usage; return 0 ;;
      --config)
        shift
        if [ "$#" -eq 0 ]; then
          echo "Missing config path" >&2
          return 2
        fi
        CONFIG_FILE="$1"
        ;;
      *) echo "Unknown option: $1" >&2; usage >&2; return 2 ;;
    esac
    shift
  done

  if [[ "$CONFIG_FILE" == -* ]]; then
    CONFIG_FILE="./$CONFIG_FILE"
  fi

  if [ "$dry_run" -eq 1 ]; then
    print_dry_run "$CONFIG_FILE"
    return 0
  fi

  write_config "$CONFIG_FILE"
  rebuild_initramfs "$INITRAMFS_CMD"
}

main "$@"
