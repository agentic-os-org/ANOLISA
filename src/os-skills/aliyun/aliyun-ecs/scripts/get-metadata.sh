#!/usr/bin/env bash
set -euo pipefail

METADATA_BASE="${METADATA_BASE:-http://100.100.100.200/latest/meta-data}"
TOKEN_URL="${TOKEN_URL:-http://100.100.100.200/latest/api/token}"
TOKEN_TTL="${TOKEN_TTL:-21600}"
CONNECT_TIMEOUT="${CONNECT_TIMEOUT:-2}"
MAX_TIME="${MAX_TIME:-5}"

usage() {
  printf '%s\n' \
    'Usage: get-metadata.sh [--v2] <path>' \
    '' \
    'Fetch an Aliyun ECS metadata path. Use --v2 to request an IMDSv2 token first.'
}

curl_imds() {
  curl -g -fsS --noproxy '*' --connect-timeout "$CONNECT_TIMEOUT" --max-time "$MAX_TIME" "$@"
}

validate_positive_int() {
  if [[ ! $2 =~ ^[1-9][0-9]*$ ]]; then
    printf 'Invalid %s: %s\n' "$1" "$2" >&2
    return 1
  fi
}

validate_token_ttl() {
  if [[ ! $1 =~ ^[1-9][0-9]{0,4}$ ]] || [ "$1" -gt 21600 ]; then
    printf 'Invalid TOKEN_TTL: %s (expected 1..21600)\n' "$1" >&2
    return 1
  fi
}

UNICODE_SPACES=$'\xc2\x85\n\xc2\xa0\n\xe1\x9a\x80\n\xe2\x80\x80\n\xe2\x80\x81\n\xe2\x80\x82\n\xe2\x80\x83\n\xe2\x80\x84\n\xe2\x80\x85\n\xe2\x80\x86\n\xe2\x80\x87\n\xe2\x80\x88\n\xe2\x80\x89\n\xe2\x80\x8a\n\xe2\x80\xa8\n\xe2\x80\xa9\n\xe2\x80\xaf\n\xe2\x81\x9f\n\xe3\x80\x80'

has_control_or_space_chars() {
  local value="$1"
  local LC_ALL=C
  [[ "$value" == *[$'\x01'-$'\x20'$'\x7f']* ]] && return 0
  [[ "$value" == *$'\xc2'[$'\x80'-$'\x9f']* ]] && return 0
  local i=0 len=${#value} byte need=0 first_need=0 lead=""
  while [ "$i" -lt "$len" ]; do
    byte="${value:i:1}"
    if [ "$need" -gt 0 ]; then
      case "$byte" in
        [$'\x80'-$'\xbf']) ;;
        *) return 0 ;;
      esac
      if [ "$first_need" -eq 1 ]; then
        case "$lead" in
          $'\xe0') [[ "$byte" == [$'\xa0'-$'\xbf'] ]] || return 0 ;;
          $'\xed') [[ "$byte" == [$'\x80'-$'\x9f'] ]] || return 0 ;;
          $'\xf0') [[ "$byte" == [$'\x90'-$'\xbf'] ]] || return 0 ;;
          $'\xf4') [[ "$byte" == [$'\x80'-$'\x8f'] ]] || return 0 ;;
        esac
        first_need=0
      fi
      need=$((need - 1))
    else
      case "$byte" in
        [$'\x20'-$'\x7e']) ;;
        [$'\x80'-$'\xbf']) return 0 ;;
        [$'\xc2'-$'\xdf']) need=1 ;;
        $'\xe0') need=2; lead=$byte; first_need=1 ;;
        [$'\xe1'-$'\xec'$'\xee'-$'\xef']) need=2 ;;
        $'\xed') need=2; lead=$byte; first_need=1 ;;
        $'\xf0') need=3; lead=$byte; first_need=1 ;;
        [$'\xf1'-$'\xf3']) need=3 ;;
        $'\xf4') need=3; lead=$byte; first_need=1 ;;
        *) return 0 ;;
      esac
    fi
    i=$((i + 1))
  done
  [ "$need" -eq 0 ] || return 0
  local sequence
  while IFS= read -r sequence; do
    [[ "$value" == *"$sequence"* ]] && return 0
  done <<< "$UNICODE_SPACES"
  return 1
}

validate_token() {
  if [ -z "$1" ] || has_control_or_space_chars "$1"; then
    printf 'Failed to obtain valid IMDSv2 token\n' >&2
    return 1
  fi
}

has_invalid_url_chars() {
  local url="$1"
  [[ "$url" == -* ]] ||
    has_control_or_space_chars "$url" ||
    [[ "$url" == *\\* ]]
}

validate_http_url() {
  local name="$1" url="$2"
  if [ -z "$url" ] || has_invalid_url_chars "$url" ||
     [[ ! "$url" =~ ^[Hh][Tt][Tt][Pp][Ss]?://[^/?#] ]]; then
    printf 'Invalid %s: expected an http:// or https:// URL\n' "$name" >&2
    return 1
  fi
}

normalize_metadata_base() {
  while [[ $METADATA_BASE == */ ]]; do
    METADATA_BASE="${METADATA_BASE%/}"
  done
  if [ -z "$METADATA_BASE" ]; then
    printf 'Invalid METADATA_BASE: must not be empty\n' >&2
    return 1
  fi
}

validate_metadata_base() {
  normalize_metadata_base || return 1
  if [[ "$METADATA_BASE" == *[?#]* ]]; then
    printf 'Invalid METADATA_BASE: must not contain query or fragment\n' >&2
    return 1
  fi
  validate_http_url METADATA_BASE "$METADATA_BASE"
}

validate_token_url() {
  validate_http_url TOKEN_URL "$TOKEN_URL"
}

fetch_token() {
  curl_imds -X PUT -H "X-aliyun-ecs-metadata-token-ttl-seconds: $TOKEN_TTL" -- "$TOKEN_URL"
}

read_token() {
  local output="" extra=""
  # Append a NUL sentinel inside an isolated producer so embedded or trailing
  # NUL bytes in the token response cannot be silently dropped by command
  # substitution, even if curl is a shell function calling exec or exit.
  if ! {
    local rc=0
    ( fetch_token ) || rc=$?
    printf '\0'
    exit "$rc"
  } | (
    # Keep exit local to the reader even if Bash inherited lastpipe.
    if ! IFS= read -r -d '' output; then
      exit 42
    fi
    if IFS= read -r -d '' extra; then
      while IFS= read -r -d '' _; do :; done
      exit 42
    fi
    printf '%s' "$output"
  ); then
    return 1
  fi
}

fetch_metadata() {
  local path="$1"
  if [ "$#" -ge 2 ]; then
    local token="$2"
    validate_token "$token" || return 1
    curl_imds -H "X-aliyun-ecs-metadata-token: $token" -- "$METADATA_BASE/$path"
  else
    curl_imds -- "$METADATA_BASE/$path"
  fi
}

validate_glob_characters() {
  local path="$1"
  case "$path" in
    *'['*|*']'*|*'{'*|*'}'*)
      printf 'Invalid metadata path: %s\n' "$path" >&2
      return 1
      ;;
  esac
  return 0
}

validate_path() {
  local path="$1"
  case "$path" in
    ""|/*|*..*)
      printf 'Invalid metadata path: %s\n' "$path" >&2
      return 1
      ;;
  esac
  if has_control_or_space_chars "$path" || [[ $path == *[?#%]* || $path == *\\* ]]; then
    printf 'Invalid metadata path: %s\n' "$path" >&2
    return 1
  fi
  validate_glob_characters "$path"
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
  validate_metadata_base || return 2
  validate_positive_int CONNECT_TIMEOUT "$CONNECT_TIMEOUT" || return 2
  validate_positive_int MAX_TIME "$MAX_TIME" || return 2

  if [ "$use_v2" -eq 1 ]; then
    validate_token_ttl "$TOKEN_TTL" || return 2
    validate_token_url || return 2
    local token=""
    # Keep trailing newlines in the captured response so validation can reject extra lines,
    # and reject embedded or trailing NUL bytes before command substitution drops them.
    if ! token=$(read_token && printf '.'); then
      printf 'Failed to obtain valid IMDSv2 token\n' >&2
      return 1
    fi
    token="${token%.}"
    token="${token%$'\n'}"
    token="${token%$'\r'}"
    validate_token "$token" || return 1
    fetch_metadata "$path" "$token"
  else
    fetch_metadata "$path"
  fi
  printf '\n'
}

main "$@"
