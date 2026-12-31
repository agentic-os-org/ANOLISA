#!/usr/bin/env bash
set -euo pipefail

CLAWHUB_BIN="${CLAWHUB_BIN:-clawhub}"
CLAWHUB_DIR="${CLAWHUB_DIR:-}"
CLAWHUB_REGISTRY="${CLAWHUB_REGISTRY:-https://cn.clawhub-mirror.com}"

usage() {
  printf '%s\n' \
    'Usage: clawhub.sh [global-options...] <command> [args...]' \
    '' \
    'Run clawhub with --dir and --registry added to skill operations.'
}

needs_flags() {
  case "$1" in
    ""|login|logout|whoami|help) return 1 ;;
    *) return 0 ;;
  esac
}

missing_value() {
  echo "missing value for $1" >&2
  return 2
}

has_control_chars() {
  local value="${1:-}"
  local LC_ALL=C
  local i=0 len=${#value} byte need=0 lo=0 hi=0 code

  if [[ "$value" == *[$'\x01'-$'\x1f'$'\x7f']* ]]; then
    return 0
  fi
  if [[ "$value" == *$'\xc2'[$'\x80'-$'\x9f']* ]]; then
    return 0
  fi
  while [ "$i" -lt "$len" ]; do
    byte="${value:i:1}"
    if [ "$need" -gt 0 ]; then
      case "$byte" in
        [$'\x80'-$'\xbf']) ;;
        *) return 0 ;;
      esac
      if [ "$lo" -gt 0 ] || [ "$hi" -gt 0 ]; then
        code=$(printf '%d' "'$byte")
        if [ "$code" -lt "$lo" ] || [ "$code" -gt "$hi" ]; then
          return 0
        fi
        lo=0
        hi=0
      fi
      need=$((need - 1))
    else
      case "$byte" in
        [$'\x20'-$'\x7e']) ;;
        [$'\x80'-$'\xbf']) return 0 ;;
        [$'\xc2'-$'\xdf']) need=1 ;;
        $'\xe0') need=2; lo=160; hi=191 ;;
        [$'\xe1'-$'\xec'$'\xee'-$'\xef']) need=2 ;;
        $'\xed') need=2; lo=128; hi=159 ;;
        $'\xf0') need=3; lo=144; hi=191 ;;
        [$'\xf1'-$'\xf3']) need=3 ;;
        $'\xf4') need=3; lo=128; hi=143 ;;
        *) return 0 ;;
      esac
    fi
    i=$((i + 1))
  done
  if [ "$need" -eq 0 ]; then
    return 1
  fi
  return 0
}

is_blank() {
  local LC_ALL=C
  case "$1" in
    *[![:space:]]*) return 1 ;;
  esac
  return 0
}

check_value() {
  local option="$1"
  local value="$2"
  case "$value" in
    ""|-*) missing_value "$option"; return 2 ;;
  esac
  if has_control_chars "$value"; then
    echo "$option must not contain control characters" >&2
    return 2
  fi
  if is_blank "$value"; then
    missing_value "$option"
    return 2
  fi
  return 0
}

validate_bin() {
  local bin="$1"
  if is_blank "$bin"; then
    echo "clawhub.sh: CLAWHUB_BIN must not be blank" >&2
    return 2
  fi
  if has_control_chars "$bin"; then
    echo "CLAWHUB_BIN must not contain control characters" >&2
    return 2
  fi
  return 0
}

main() {
  if [ "$#" -eq 0 ]; then
    usage >&2
    return 2
  fi

  local cmd=""
  local has_dir=0
  local has_registry=0
  local skip_flags=0
  local expect_value=""
  local after_dd=0
  local before_args=()
  local dd_args=()
  local arg option value

  for arg in "$@"; do
    if [ "$after_dd" -eq 1 ]; then
      dd_args+=("$arg")
      continue
    fi
    if [ -n "$expect_value" ]; then
      if ! check_value "$expect_value" "$arg"; then
        return 2
      fi
      before_args+=("$arg")
      expect_value=""
      continue
    fi

    case "$arg" in
      --)
        after_dd=1
        dd_args+=("$arg")
        continue
        ;;
      --dir) has_dir=1; expect_value="--dir" ;;
      --registry) has_registry=1; expect_value="--registry" ;;
      --workdir|--site) expect_value="$arg" ;;
      --dir=*|--registry=*|--workdir=*|--site=*)
        option=${arg%%=*}
        value=${arg#*=}
        if ! check_value "$option" "$value"; then
          return 2
        fi
        case "$option" in
          --dir) has_dir=1 ;;
          --registry) has_registry=1 ;;
        esac
        ;;
      -h|--help) skip_flags=1 ;;
      -V|--version|--cli-version)
        if [ -z "$cmd" ]; then
          skip_flags=1
        fi
        ;;
      -*) ;;
      *)
        if [ -z "$cmd" ]; then
          if is_blank "$arg"; then
            usage >&2
            return 2
          fi
          cmd="$arg"
        fi
        ;;
    esac
    before_args+=("$arg")
  done

  if [ -n "$expect_value" ]; then
    missing_value "$expect_value"
    return 2
  fi

  if [ "$skip_flags" -eq 0 ] && needs_flags "$cmd"; then
    if [ "$has_dir" -eq 0 ]; then
      local default_dir="${CLAWHUB_DIR:-}"
      if [ -z "$default_dir" ]; then
        local home_value="${HOME:-}"
        if is_blank "$home_value"; then
          echo "clawhub.sh: HOME is not set; set HOME or CLAWHUB_DIR" >&2
          return 2
        fi
        default_dir="$HOME/.copilot-shell/skills"
      fi
      if ! check_value "--dir" "$default_dir"; then
        return 2
      fi
      before_args+=(--dir "$default_dir")
    fi
    if [ "$has_registry" -eq 0 ]; then
      if ! check_value "--registry" "$CLAWHUB_REGISTRY"; then
        return 2
      fi
      before_args+=(--registry "$CLAWHUB_REGISTRY")
    fi
  fi

  if ! validate_bin "$CLAWHUB_BIN"; then
    return 2
  fi

  "$CLAWHUB_BIN" ${before_args[@]+"${before_args[@]}"} ${dd_args[@]+"${dd_args[@]}"}
}

main "$@"
