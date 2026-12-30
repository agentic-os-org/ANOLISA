#!/usr/bin/env bash
set -euo pipefail

CLAWHUB_BIN="${CLAWHUB_BIN:-clawhub}"
CLAWHUB_DIR="${CLAWHUB_DIR:-$HOME/.copilot-shell/skills}"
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
      case "$arg" in
        ""|-*)
          missing_value "$expect_value"
          return 2
          ;;
      esac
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
      "")
        if [ -z "$cmd" ]; then
          usage >&2
          return 2
        fi
        ;;
      --dir) has_dir=1; expect_value="--dir" ;;
      --registry) has_registry=1; expect_value="--registry" ;;
      --workdir|--site) expect_value="$arg" ;;
      --dir=*|--registry=*|--workdir=*|--site=*)
        option=${arg%%=*}
        value=${arg#*=}
        if [ -z "$value" ]; then
          missing_value "$option"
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
      before_args+=(--dir "$CLAWHUB_DIR")
    fi
    if [ "$has_registry" -eq 0 ]; then
      before_args+=(--registry "$CLAWHUB_REGISTRY")
    fi
  fi

  "$CLAWHUB_BIN" ${before_args[@]+"${before_args[@]}"} ${dd_args[@]+"${dd_args[@]}"}
}

main "$@"
