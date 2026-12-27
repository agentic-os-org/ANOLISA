#!/usr/bin/env bash
set -euo pipefail

CLAWHUB_BIN="${CLAWHUB_BIN:-clawhub}"
CLAWHUB_DIR="${CLAWHUB_DIR:-$HOME/.copilot-shell/skills}"
CLAWHUB_REGISTRY="${CLAWHUB_REGISTRY:-https://cn.clawhub-mirror.com}"

usage() {
  printf '%s\n' \
    'Usage: clawhub.sh <command> [args...]' \
    '' \
    'Run clawhub with --dir and --registry added to skill operations.'
}

needs_flags() {
  case "$1" in
    login|logout|whoami|-V|--version|--cli-version|-h|--help|help) return 1 ;;
    *) return 0 ;;
  esac
}

has_flag() {
  local flag="$1"
  shift
  local arg
  for arg in "$@"; do
    case "$arg" in
      "$flag"|"$flag"=*) return 0 ;;
    esac
  done
  return 1
}

main() {
  if [ "$#" -eq 0 ]; then
    usage >&2
    return 2
  fi

  local cmd="$1"
  shift
  local args=("$@")

  if needs_flags "$cmd"; then
    if ! has_flag --dir ${args[@]+"${args[@]}"}; then
      args+=(--dir "$CLAWHUB_DIR")
    fi
    if ! has_flag --registry ${args[@]+"${args[@]}"}; then
      args+=(--registry "$CLAWHUB_REGISTRY")
    fi
  fi

  "$CLAWHUB_BIN" "$cmd" ${args[@]+"${args[@]}"}
}

main "$@"
