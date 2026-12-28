#!/usr/bin/env bash
set -euo pipefail

METADATA_BASE="${METADATA_BASE:-http://100.100.100.200/latest/meta-data}"
TOKEN_URL="${TOKEN_URL:-http://100.100.100.200/latest/api/token}"
TOKEN_TTL="${TOKEN_TTL:-21600}"

usage() {
  printf '%s\n' \
    'Usage: get-metadata.sh [--v2] <path>' \
    '' \
    'Fetch an Aliyun ECS metadata path. Use --v2 to request an IMDSv2 token first.'
}

fetch_token() {
  curl -g -fsS -X PUT "$TOKEN_URL" \
    -H "X-aliyun-ecs-metadata-token-ttl-seconds: $TOKEN_TTL"
}

fetch_metadata() {
  local path="$1"
  local token="${2:-}"
  if [ -n "$token" ]; then
    curl -g -fsS -H "X-aliyun-ecs-metadata-token: $token" "$METADATA_BASE/$path"
  else
    curl -g -fsS "$METADATA_BASE/$path"
  fi
}

validate_path() {
  local path="$1"
  case "$path" in
    ""|/*|*..*)
      printf 'Invalid metadata path: %s\n' "$path" >&2
      return 1
      ;;
  esac
  if [[ $path == *[[:space:][:cntrl:]]* || $path == *[?#%]* || $path == *\\* ]]; then
    printf 'Invalid metadata path: %s\n' "$path" >&2
    return 1
  fi
  case "$path" in
    *'['*|*']'*|*'{'*|*'}'*)
      printf 'Invalid metadata path: %s\n' "$path" >&2
      return 1
      ;;
  esac
  return 0
}

main() {
  local use_v2=0
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --v2) use_v2=1 ;;
      -h|--help) usage; return 0 ;;
      --) shift; break ;;
      -*) echo "Unknown option: $1" >&2; usage >&2; return 2 ;;
      *) break ;;
    esac
    shift
  done

  if [ "$#" -eq 0 ]; then
    usage >&2
    return 2
  fi
  if [ "$#" -ne 1 ]; then
    printf 'Unexpected argument: %s\n' "$2" >&2
    usage >&2
    return 2
  fi

  local path="$1"
  validate_path "$path" || return 2

  local token=""
  if [ "$use_v2" -eq 1 ]; then
    token=$(fetch_token)
  fi
  fetch_metadata "$path" "$token"
  printf '\n'
}

main "$@"
