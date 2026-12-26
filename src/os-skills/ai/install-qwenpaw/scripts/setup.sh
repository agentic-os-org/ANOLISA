#!/usr/bin/env bash
# QwenPaw 一键安装部署脚本
# 用法: bash setup.sh <百炼API_KEY> <钉钉CLIENT_ID> <钉钉CLIENT_SECRET> [模型名称]
#
# 示例:
#   bash setup.sh sk-xxxx dingxxxx your_secret
#   bash setup.sh sk-xxxx dingxxxx your_secret qwen3-235b-a22b-thinking-2507

set -euo pipefail

# ── 参数校验 ──────────────────────────────────────────────
usage() {
  printf '%s\n' \
    '用法: bash setup.sh <百炼API_KEY> <钉钉CLIENT_ID> <钉钉CLIENT_SECRET> [模型名称]' \
    '      bash setup.sh -h | --help' \
    '' \
    '必填参数:' \
    '  百炼API_KEY        以 sk- 开头，从 https://bailian.console.aliyun.com/ 获取' \
    '  钉钉CLIENT_ID      即 AppKey，从钉钉开发者后台获取' \
    '  钉钉CLIENT_SECRET  即 AppSecret，从钉钉开发者后台获取' \
    '' \
    '可选参数:' \
    '  模型名称           默认 qwen3-max，可选 qwen3-235b-a22b-thinking-2507, deepseek-v3.2 等' \
    '  -h, --help         显示本帮助信息并退出'
}

_trim_ascii_ws() {
  local _var="$1"
  local _val="$2"
  local _ws=$' \t\r\n'
  while [[ -n "$_val" && "$_ws" == *"${_val:0:1}"* ]]; do
    _val="${_val:1}"
  done
  while [[ -n "$_val" && "$_ws" == *"${_val: -1}"* ]]; do
    _val="${_val:0:${#_val}-1}"
  done
  printf -v "$_var" '%s' "$_val"
}

_has_ws_or_ctrl() {
  case "$1" in
    *[$' \t\r\n\v\f\x01\x02\x03\x04\x05\x06\x07\x08\x0e\x0f\x10\x11\x12\x13\x14\x15\x16\x17\x18\x19\x1a\x1b\x1c\x1d\x1e\x1f\x7f']*)
      return 0
      ;;
  esac
  return 1
}

if [ "$#" -eq 1 ] && { [ "$1" = "-h" ] || [ "$1" = "--help" ]; }; then
  usage
  exit 0
fi

if [ "$#" -lt 3 ] || [ "$#" -gt 4 ]; then
  usage >&2
  exit 1
fi

RAW_MODEL_NAME="${4:-}"
_trim_ascii_ws DASHSCOPE_API_KEY "$1"
_trim_ascii_ws DINGTALK_CLIENT_ID "$2"
_trim_ascii_ws DINGTALK_CLIENT_SECRET "$3"
_trim_ascii_ws MODEL_NAME "$RAW_MODEL_NAME"

if [ -z "$DASHSCOPE_API_KEY" ] ||
   [ -z "$DINGTALK_CLIENT_ID" ] ||
   [ -z "$DINGTALK_CLIENT_SECRET" ]; then
  usage >&2
  exit 1
fi

if [ "$#" -eq 4 ] && [ -n "$RAW_MODEL_NAME" ] && [ -z "$MODEL_NAME" ]; then
  echo "错误: 模型名称不能为空白字符，请检查" >&2
  exit 1
fi
MODEL_NAME="${MODEL_NAME:-qwen3-max}"

if [[ "$DASHSCOPE_API_KEY" != sk-* ]] || [ "${#DASHSCOPE_API_KEY}" -le 3 ]; then
  echo "错误: 百炼 API Key 应以 sk- 开头且包含有效密钥内容，请检查" >&2
  exit 1
fi

for _field_entry in \
  "百炼 API Key:$DASHSCOPE_API_KEY" \
  "钉钉 Client ID:$DINGTALK_CLIENT_ID" \
  "钉钉 Client Secret:$DINGTALK_CLIENT_SECRET" \
  "模型名称:$MODEL_NAME"; do
  if _has_ws_or_ctrl "${_field_entry#*:}"; then
    echo "错误: ${_field_entry%%:*} 不能包含空白或控制字符，请检查" >&2
    exit 1
  fi
done

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_DIR="$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)"
QWENPAW_DIR="$HOME/.qwenpaw"
SECRET_DIR="$HOME/.qwenpaw.secret"

echo "=============================="
echo " QwenPaw 安装部署"
echo "=============================="
echo "百炼 API Key:  ${DASHSCOPE_API_KEY:0:8}..."
echo "钉钉 Client ID: ${DINGTALK_CLIENT_ID:0:8}..."
echo "模型: $MODEL_NAME"
echo ""

# Reject symlinked state directories before uv, qwenpaw, or ~/.bashrc is touched.
for qwenpaw_path in "$QWENPAW_DIR" "$QWENPAW_DIR/media" "$QWENPAW_DIR/active_skills" "$QWENPAW_DIR/customized_skills"; do
  if [ -L "$qwenpaw_path" ]; then
    echo "错误: 配置目录不能是符号链接: $qwenpaw_path" >&2
    exit 1
  fi
done
for secret_path in "$SECRET_DIR" "$SECRET_DIR/providers" "$SECRET_DIR/providers/builtin" "$SECRET_DIR/providers/custom"; do
  if [ -L "$secret_path" ]; then
    echo "错误: 密钥目录不能是符号链接: $secret_path" >&2
    exit 1
  fi
done

# ── 步骤 1: 检查并安装 uv ─────────────────────────────────
echo "[1/6] 检查 uv..."
_probe_uv() {
  local candidate="$1"
  local out=""
  if out="$("$candidate" --version 2>/dev/null)" && [ -n "$out" ]; then
    printf '%s\n' "$out"
    return 0
  fi
  return 1
}
uv_command=""
uv_version=""
if command -v uv &>/dev/null && uv_version="$(_probe_uv uv)"; then
  uv_command="uv"
  echo "  uv 已安装: $uv_version"
else
  if command -v uv &>/dev/null; then
    echo "  警告: 检测到 uv 但无法正常运行，尝试重新安装..." >&2
  else
    echo "  uv 未安装，正在安装..."
  fi
  if pip install uv -i https://mirrors.aliyun.com/pypi/simple/ -q 2>/dev/null; then
    if [ -x "$HOME/.local/bin/uv" ] && uv_version="$(_probe_uv "$HOME/.local/bin/uv")"; then
      uv_command="$HOME/.local/bin/uv"
    elif command -v uv &>/dev/null && uv_version="$(_probe_uv uv)"; then
      uv_command="uv"
    fi
    if [ -n "$uv_command" ]; then
      echo "  uv 安装完成 (pip): $uv_version"
    fi
  fi
  if [ -z "$uv_command" ]; then
    echo "  pip 安装失败或未获得可用 uv，尝试官方脚本..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
    if [ -x "$HOME/.local/bin/uv" ] && uv_version="$(_probe_uv "$HOME/.local/bin/uv")"; then
      uv_command="$HOME/.local/bin/uv"
    elif command -v uv &>/dev/null && uv_version="$(_probe_uv uv)"; then
      uv_command="uv"
    else
      echo "错误: uv 安装后仍不可用，请手动安装 uv 并确保其在 PATH 中可执行" >&2
      exit 1
    fi
    echo "  uv 安装完成 (script): $uv_version"
  fi
fi

# ── 步骤 2: 安装 QwenPaw ──────────────────────────────────
echo "[2/6] 安装 QwenPaw..."
_bashrc_rhs_contains_dir() {
  local rhs="$1"
  local target="${2%/}"
  target="${target:-/}"
  local home_dir="${HOME%/}"
  local seg="" in_sq=0 in_dq=0 i=0 len=${#rhs} ch next rest
  local at_seg_start=1 found=0

  while (( i < len )); do
    ch="${rhs:i:1}"
    if (( in_sq )); then
      if [ "$ch" = "'" ]; then
        in_sq=0
      elif [ "$ch" = ":" ]; then
        while [[ "$seg" == */ && "$seg" != "/" ]]; do seg="${seg%/}"; done
        if [ "$seg" = "$target" ]; then
          found=1
        fi
        seg=""
        at_seg_start=1
      else
        seg+="$ch"
        at_seg_start=0
      fi
      i=$((i + 1))
      continue
    fi

    if (( in_dq )); then
      if [ "$ch" = '"' ]; then
        in_dq=0
        i=$((i + 1))
      elif [ "$ch" = '\' ] && (( i + 1 < len )); then
        next="${rhs:i+1:1}"
        case "$next" in
          \"|\\|\$|\`)
            seg+="$next"
            at_seg_start=0
            i=$((i + 2))
            ;;
          *)
            seg+="$ch"
            at_seg_start=0
            i=$((i + 1))
            ;;
        esac
      elif [ "$ch" = ":" ]; then
        while [[ "$seg" == */ && "$seg" != "/" ]]; do seg="${seg%/}"; done
        if [ "$seg" = "$target" ]; then
          found=1
        fi
        seg=""
        at_seg_start=1
        i=$((i + 1))
      elif [ "$ch" = '$' ]; then
        rest="${rhs:i}"
        if [[ "$rest" == '${HOME}'* ]]; then
          seg+="$home_dir"
          at_seg_start=0
          i=$((i + 7))
        elif [[ "$rest" == '$HOME'* ]]; then
          next="${rest:5:1}"
          case "$next" in
            [A-Za-z0-9_])
              seg+="$ch"
              at_seg_start=0
              i=$((i + 1))
              ;;
            *)
              seg+="$home_dir"
              at_seg_start=0
              i=$((i + 5))
              ;;
          esac
        else
          seg+="$ch"
          at_seg_start=0
          i=$((i + 1))
        fi
      else
        seg+="$ch"
        at_seg_start=0
        i=$((i + 1))
      fi
      continue
    fi

    if [ "$ch" = "'" ]; then
      in_sq=1
      at_seg_start=0
      i=$((i + 1))
    elif [ "$ch" = '"' ]; then
      in_dq=1
      at_seg_start=0
      i=$((i + 1))
    elif [ "$ch" = '\' ] && (( i + 1 < len )); then
      next="${rhs:i+1:1}"
      if [ "$next" = ":" ]; then
        while [[ "$seg" == */ && "$seg" != "/" ]]; do seg="${seg%/}"; done
        if [ "$seg" = "$target" ]; then
          found=1
        fi
        seg=""
        at_seg_start=1
      else
        seg+="$next"
        at_seg_start=0
      fi
      i=$((i + 2))
    elif [ "$ch" = ":" ]; then
      while [[ "$seg" == */ && "$seg" != "/" ]]; do seg="${seg%/}"; done
      if [ "$seg" = "$target" ]; then
        found=1
      fi
      seg=""
      at_seg_start=1
      i=$((i + 1))
    elif (( at_seg_start )) && [ "$ch" = '~' ]; then
      next=""
      if (( i + 1 < len )); then
        next="${rhs:i+1:1}"
      fi
      if [ -z "$next" ] || [ "$next" = "/" ] || [ "$next" = ":" ]; then
        seg+="$home_dir"
      else
        seg+="$ch"
      fi
      at_seg_start=0
      i=$((i + 1))
    elif [ "$ch" = '$' ]; then
      rest="${rhs:i}"
      if [[ "$rest" == '${HOME}'* ]]; then
        seg+="$home_dir"
        at_seg_start=0
        i=$((i + 7))
      elif [[ "$rest" == '$HOME'* ]]; then
        next="${rest:5:1}"
        case "$next" in
          [A-Za-z0-9_])
            seg+="$ch"
            at_seg_start=0
            i=$((i + 1))
            ;;
          *)
            seg+="$home_dir"
            at_seg_start=0
            i=$((i + 5))
            ;;
        esac
      else
        seg+="$ch"
        at_seg_start=0
        i=$((i + 1))
      fi
    else
      seg+="$ch"
      at_seg_start=0
      i=$((i + 1))
    fi
  done

  if (( in_sq || in_dq )); then
    return 1
  fi
  while [[ "$seg" == */ && "$seg" != "/" ]]; do seg="${seg%/}"; done
  if [ "$seg" = "$target" ] || (( found )); then
    return 0
  fi
  return 1
}

_bashrc_cmd_sets_path_dir() {
  local target="$1"
  shift
  local idx=1 argc=$# tok rhs parse_opts=1

  while (( idx <= argc )); do
    tok="${!idx}"
    case "$tok" in
      then|do|else|elif|\{|!)
        idx=$((idx + 1))
        ;;
      *)
        break
        ;;
    esac
  done
  if (( idx > argc )); then
    return 1
  fi

  tok="${!idx}"
  case "$tok" in
    export|declare|typeset)
      idx=$((idx + 1))
      while (( idx <= argc )); do
        tok="${!idx}"
        if (( parse_opts )); then
          if [ "$tok" = "--" ]; then
            parse_opts=0
            idx=$((idx + 1))
            continue
          elif [[ "$tok" == -* ]]; then
            idx=$((idx + 1))
            continue
          fi
          parse_opts=0
        fi
        case "$tok" in
          PATH=*)
            rhs="${tok#PATH=}"
            _bashrc_rhs_contains_dir "$rhs" "$target" && return 0
            ;;
          PATH+=*)
            rhs="${tok#PATH+=}"
            _bashrc_rhs_contains_dir "$rhs" "$target" && return 0
            ;;
        esac
        idx=$((idx + 1))
      done
      return 1
      ;;
  esac

  local check_idx="$idx"
  while (( check_idx <= argc )); do
    tok="${!check_idx}"
    if ! [[ "$tok" =~ ^[A-Za-z_][A-Za-z0-9_]*\+?= ]]; then
      return 1
    fi
    check_idx=$((check_idx + 1))
  done

  while (( idx <= argc )); do
    tok="${!idx}"
    case "$tok" in
      PATH=*)
        rhs="${tok#PATH=}"
        _bashrc_rhs_contains_dir "$rhs" "$target" && return 0
        ;;
      PATH+=*)
        rhs="${tok#PATH+=}"
        _bashrc_rhs_contains_dir "$rhs" "$target" && return 0
        ;;
    esac
    idx=$((idx + 1))
  done
  return 1
}

_bashrc_has_path_dir() {
  local rc="$1"
  local target="$2"
  if [ ! -f "$rc" ] || [ ! -r "$rc" ]; then
    return 1
  fi

  local line i len ch in_sq in_dq tok
  local -a tokens=()
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    i=0
    len=${#line}
    in_sq=0
    in_dq=0
    tok=""
    tokens=()
    while (( i < len )); do
      ch="${line:i:1}"
      if (( in_sq )); then
        tok+="$ch"
        if [ "$ch" = "'" ]; then
          in_sq=0
        fi
        i=$((i + 1))
      elif (( in_dq )); then
        if [ "$ch" = '\' ] && (( i + 1 < len )); then
          tok+="${line:i:2}"
          i=$((i + 2))
        else
          tok+="$ch"
          if [ "$ch" = '"' ]; then
            in_dq=0
          fi
          i=$((i + 1))
        fi
      else
        case "$ch" in
          "'")
            in_sq=1
            tok+="$ch"
            i=$((i + 1))
            ;;
          '"')
            in_dq=1
            tok+="$ch"
            i=$((i + 1))
            ;;
          '\')
            if (( i + 1 < len )); then
              tok+="${line:i:2}"
              i=$((i + 2))
            else
              tok+="$ch"
              i=$((i + 1))
            fi
            ;;
          ' '|$'\t')
            if [ -n "$tok" ]; then
              tokens+=("$tok")
              tok=""
            fi
            i=$((i + 1))
            ;;
          '#')
            if [ -z "$tok" ]; then
              break
            fi
            tok+="$ch"
            i=$((i + 1))
            ;;
          ';'|'&'|'|'|'('|')')
            if [ -n "$tok" ]; then
              tokens+=("$tok")
              tok=""
            fi
            if (( ${#tokens[@]} > 0 )); then
              _bashrc_cmd_sets_path_dir "$target" "${tokens[@]}" && return 0
              tokens=()
            fi
            i=$((i + 1))
            ;;
          *)
            tok+="$ch"
            i=$((i + 1))
            ;;
        esac
      fi
    done
    if (( ! in_sq && ! in_dq )); then
      if [ -n "$tok" ]; then
        tokens+=("$tok")
      fi
      if (( ${#tokens[@]} > 0 )); then
        _bashrc_cmd_sets_path_dir "$target" "${tokens[@]}" && return 0
      fi
    fi
  done < "$rc"
  return 1
}

_ensure_qwenpaw_bashrc_path() {
  local target="${HOME%/}/.qwenpaw/bin"
  if ! _bashrc_has_path_dir "$HOME/.bashrc" "$target"; then
    # A read-only ~/.bashrc must not abort the remaining steps under set -e.
    if ! { { [ ! -s "$HOME/.bashrc" ] || [ -z "$(tail -c 1 "$HOME/.bashrc")" ] ||
             printf '\n' >> "$HOME/.bashrc"; } &&
           printf '%s\n' 'export PATH="$HOME/.qwenpaw/bin:$PATH"' >> "$HOME/.bashrc"; } 2>/dev/null; then
      echo '  警告: 无法写入 ~/.bashrc，请手动添加: export PATH="$HOME/.qwenpaw/bin:$PATH"' >&2
    fi
  fi
}

# Non-login shells may not have read the PATH entry written by setup.
used_local_bin_fallback=0
if ! command -v qwenpaw &>/dev/null \
  && [ -n "${QWENPAW_DIR:-}" ] \
  && [ -f "${QWENPAW_DIR}/bin/qwenpaw" ] \
  && [ -x "${QWENPAW_DIR}/bin/qwenpaw" ]; then
  export PATH="$PATH:${QWENPAW_DIR}/bin"
  used_local_bin_fallback=1
fi
if qwenpaw_version="$(qwenpaw --version 2>/dev/null)" && [ -n "$qwenpaw_version" ]; then
  if (( used_local_bin_fallback )); then
    _ensure_qwenpaw_bashrc_path
  fi
  echo "  qwenpaw 已安装: $qwenpaw_version"
else
  uv_pip_args=(pip install qwenpaw)
  if [ -z "${VIRTUAL_ENV:-}" ]; then
    uv_pip_args+=(--system)
  fi
  if "$uv_command" "${uv_pip_args[@]}" --index-url https://mirrors.aliyun.com/pypi/simple/ 2>/dev/null; then
    echo "  安装完成 (阿里云镜像)"
  else
    echo "  阿里云镜像安装失败，尝试官方脚本..."
    curl -fsSL https://qwenpaw.agentscope.io/install.sh | bash
  fi
  export PATH="$HOME/.qwenpaw/bin:$PATH"
  if ! qwenpaw_version="$(qwenpaw --version 2>/dev/null)" || [ -z "$qwenpaw_version" ]; then
    echo "  错误: 安装后无法运行 qwenpaw --version，请检查 Python 环境和 PATH。" >&2
    exit 1
  fi
  # 写入 bashrc（如果还没有的话）
  _ensure_qwenpaw_bashrc_path
  echo "  安装完成: $qwenpaw_version"
fi

# ── 步骤 3: 创建目录结构 ──────────────────────────────────
echo "[3/6] 创建目录结构..."
mkdir -p "$QWENPAW_DIR/media"
mkdir -p "$QWENPAW_DIR/active_skills"
mkdir -p "$QWENPAW_DIR/customized_skills"
(umask 077 && mkdir -p "$SECRET_DIR/providers/builtin" "$SECRET_DIR/providers/custom")
chmod 700 "$SECRET_DIR" "$SECRET_DIR/providers" "$SECRET_DIR/providers/builtin" "$SECRET_DIR/providers/custom"
echo "  目录创建完成"

# ── 步骤 4: 写入配置文件 ──────────────────────────────────
echo "[4/6] 写入配置文件..."

# Verify all required reference Markdown files exist and target paths are not directories before publishing configs.
REQUIRED_MD_FILES=(AGENTS.md SOUL.md PROFILE.md MEMORY.md BOOTSTRAP.md HEARTBEAT.md)
for md_file in "${REQUIRED_MD_FILES[@]}"; do
  src="$SKILL_DIR/reference/$md_file"
  dest="$QWENPAW_DIR/$md_file"
  if [ ! -f "$src" ]; then
    echo "  错误: 找不到参考文件 $src" >&2
    exit 1
  fi
  if [ ! -L "$dest" ] && [ -d "$dest" ]; then
    echo "  错误: 参考文件目标路径是目录: $dest" >&2
    exit 1
  fi
done

# Stage all three files before replacing any working configuration.
QP_DINGTALK_CLIENT_ID="$DINGTALK_CLIENT_ID" \
QP_DINGTALK_CLIENT_SECRET="$DINGTALK_CLIENT_SECRET" \
QP_DASHSCOPE_API_KEY="$DASHSCOPE_API_KEY" \
QP_MODEL_NAME="$MODEL_NAME" \
python3 - "$SKILL_DIR/reference" "$QWENPAW_DIR" "$SECRET_DIR/providers" <<'PY'
import json
import math
import os
import sys
import tempfile
from decimal import Decimal, InvalidOperation
from pathlib import Path


def _validate_utf8_strings(data, template: Path) -> None:
    stack = [("$", data)]
    while stack:
        location, value = stack.pop()
        if isinstance(value, str):
            try:
                value.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise SystemExit(
                    f"{template}: invalid UTF-8 surrogate at {location}"
                ) from exc
        elif isinstance(value, dict):
            for key, item in reversed(list(value.items())):
                if isinstance(key, str):
                    try:
                        key.encode("utf-8")
                    except UnicodeEncodeError as exc:
                        raise SystemExit(
                            f"{template}: invalid UTF-8 surrogate in key at {location}"
                        ) from exc
                child = f"{location}.{key}" if location != "$" else str(key)
                stack.append((child, item))
        elif isinstance(value, list):
            for idx in range(len(value) - 1, -1, -1):
                stack.append((f"{location}[{idx}]", value[idx]))


# The final check in step 5 repeats these two rules; keep them the same.
# Their messages leave out the key and number, since output may be shared.
def _exact_number(token: str) -> float:
    # json accepts NaN and Infinity, and reads 1e400 as inf. Neither can be
    # written back as valid JSON.
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("non-finite JSON number")
    try:
        # Compare values, not text: 1.10 and 1e-3 may be reformatted safely.
        exact = Decimal(token) == Decimal(json.dumps(value))
    except InvalidOperation:
        exact = False
    if not exact:
        raise ValueError("JSON number would change when written back")
    return value


def _unique_keys(pairs: list) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON key in one object")
    return fields


def render_template(template: Path, assignments: dict) -> str:
    try:
        if not template.is_file():
            raise SystemExit(f"错误: 找不到模板文件 {template}")
        with template.open(encoding="utf-8-sig") as fh:
            data = json.load(
                fh,
                object_pairs_hook=_unique_keys,
                parse_constant=_exact_number,
                parse_float=_exact_number,
            )
    except (ValueError, OSError) as exc:
        raise SystemExit(f"{template}: {exc}") from exc

    for dotted_key, env_var in assignments.items():
        parts = dotted_key.split(".")
        cursor = data
        for part in parts[:-1]:
            if not isinstance(cursor, dict) or part not in cursor:
                raise SystemExit(f"{template}: missing key path: {dotted_key}")
            cursor = cursor[part]
        if not isinstance(cursor, dict) or parts[-1] not in cursor:
            raise SystemExit(f"{template}: missing key path: {dotted_key}")
        cursor[parts[-1]] = os.environ[env_var]
    _validate_utf8_strings(data, template)
    return json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


reference, workspace, providers = map(Path, sys.argv[1:])
configs = (
    (
        reference / "config.json.example",
        workspace / "config.json",
        {
            "channels.dingtalk.client_id": "QP_DINGTALK_CLIENT_ID",
            "channels.dingtalk.client_secret": "QP_DINGTALK_CLIENT_SECRET",
        },
    ),
    (
        reference / "dashscope.json",
        providers / "builtin" / "dashscope.json",
        {"api_key": "QP_DASHSCOPE_API_KEY"},
    ),
    (
        reference / "active_model.json",
        providers / "active_model.json",
        {"model": "QP_MODEL_NAME"},
    ),
)

rendered_err_target = None
rendered = []
staged = {}
try:
    for template, dest, assignments in configs:
        rendered_err_target = dest
        if not dest.is_symlink() and dest.is_dir():
            raise SystemExit(f"错误: 配置文件路径是目录: {dest}")
        rendered.append((dest, render_template(template, assignments)))

    for dest, payload in rendered:
        rendered_err_target = dest
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix=f".{dest.name}.",
            dir=dest.parent,
            delete=False,
        ) as out:
            staged[dest] = out.name
            if hasattr(os, "fchmod"):
                os.fchmod(out.fileno(), 0o600)
            else:
                os.chmod(out.name, 0o600)
            out.write(payload)
            out.flush()
            os.fsync(out.fileno())

    # Each rename is atomic. A crash between renames can still leave a mixed set.
    for _, dest, _ in configs:
        rendered_err_target = dest
        os.replace(staged[dest], dest)
        del staged[dest]
except OSError as exc:
    raise SystemExit(f"{rendered_err_target}: {exc}") from exc
finally:
    for tmp_name in staged.values():
        try:
            os.unlink(tmp_name)
        except OSError as unlink_err:
            print(
                f"警告: 清理临时配置文件失败 {tmp_name}: {unlink_err}",
                file=sys.stderr,
            )
PY
echo "  config.json 已写入"
echo "  dashscope.json 已写入"
echo "  active_model.json 已写入"

# 3d: Markdown 文件 — 复制到 ~/.qwenpaw/（原子替换避免写穿已有符号链接）
for md_file in "${REQUIRED_MD_FILES[@]}"; do
  src="$SKILL_DIR/reference/$md_file"
  dest="$QWENPAW_DIR/$md_file"
  if [ ! -L "$dest" ] && [ -d "$dest" ]; then
    echo "  错误: 参考文件目标路径是目录: $dest" >&2
    exit 1
  fi
  if [ -f "$src" ]; then
    tmp_md=$(mktemp "$QWENPAW_DIR/.${md_file}.XXXXXX")
    if cp "$src" "$tmp_md" && chmod 644 "$tmp_md" && python3 -c 'import os, sys; os.replace(sys.argv[1], sys.argv[2])' "$tmp_md" "$dest"; then
      :
    else
      rm -f "$tmp_md"
      exit 1
    fi
  else
    echo "  错误: 找不到参考文件 $src" >&2
    exit 1
  fi
done
echo "  Markdown 文件已复制"

# ── 步骤 5: 验证文件完整性 ──────────────────────────────
echo "[5/6] 验证文件完整性..."
ALL_OK=true
for f in \
  "$QWENPAW_DIR/config.json" \
  "$SECRET_DIR/providers/builtin/dashscope.json" \
  "$SECRET_DIR/providers/active_model.json" \
  "$QWENPAW_DIR/AGENTS.md" \
  "$QWENPAW_DIR/SOUL.md" \
  "$QWENPAW_DIR/PROFILE.md" \
  "$QWENPAW_DIR/MEMORY.md" \
  "$QWENPAW_DIR/BOOTSTRAP.md" \
  "$QWENPAW_DIR/HEARTBEAT.md"; do
  if [ -f "$f" ]; then
    echo "  OK: $f"
  else
    echo "  MISSING: $f"
    ALL_OK=false
  fi
done

# 验证 JSON 合法性
for jf in "$QWENPAW_DIR/config.json" "$SECRET_DIR/providers/builtin/dashscope.json" "$SECRET_DIR/providers/active_model.json"; do
  if python3 -c 'import json, math, sys
from decimal import Decimal
def exact_number(token):
    value = float(token)
    if not math.isfinite(value) or Decimal(token) != Decimal(json.dumps(value)):
        raise ValueError("number cannot be kept")
    return value
def unique_keys(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate key")
    return fields
with open(sys.argv[1], encoding="utf-8-sig") as fh:
    json.load(
        fh,
        object_pairs_hook=unique_keys,
        parse_constant=exact_number,
        parse_float=exact_number,
    )' "$jf" 2>/dev/null; then
    echo "  JSON OK: $jf"
  else
    echo "  JSON ERROR: $jf"
    ALL_OK=false
  fi
done

if [ "$ALL_OK" = false ]; then
  echo ""
  echo "有文件缺失或 JSON 格式错误，请检查后重试"
  exit 1
fi

# ── 步骤 6: 启动服务 ─────────────────────────────────────
echo "[6/6] 启动服务..."
PID_FILE="$QWENPAW_DIR/qwenpaw.pid"
if [ -L "$PID_FILE" ] || [ -d "$PID_FILE" ]; then
  echo "错误: PID 文件不能是符号链接或目录: $PID_FILE" >&2
  exit 1
fi
if [ -L "$QWENPAW_DIR/qwenpaw.log" ] || [ -d "$QWENPAW_DIR/qwenpaw.log" ]; then
  echo "错误: 日志文件不能是符号链接或目录: $QWENPAW_DIR/qwenpaw.log" >&2
  exit 1
fi
# 仅停掉上一次由本脚本启动且通过 UID 与命令行校验的 QwenPaw 进程（如果有）
OLD_QWENPAW_PID="$(python3 - "$PID_FILE" "$$" "$PPID" <<'PY'
import os, re, stat, subprocess, sys
from pathlib import Path
def _is_qwenpaw_app(args_str, argv):
    tokens = argv if argv is not None else args_str.split()
    while tokens and os.path.basename(tokens[0]) in ("nohup", "env"):
        is_env = os.path.basename(tokens[0]) == "env"
        tokens = tokens[1:]
        after_dd = False
        while tokens:
            tok = tokens[0]
            if after_dd:
                if "=" in tok and not tok.startswith("=") and "/" not in tok.split("=", 1)[0]:
                    tokens = tokens[1:]
                    continue
                break
            if tok == "--":
                tokens = tokens[1:]
                if is_env:
                    after_dd = True
                    continue
                break
            if not is_env:
                break
            if tok in ("--unset", "--chdir", "--argv0", "--env0-from"):
                tokens = tokens[2:]
            elif tok.startswith(("--unset=", "--chdir=", "--argv0=", "--env0-from=")):
                tokens = tokens[1:]
            elif tok == "--split-string" or tok.startswith("--split-string="):
                return False
            elif tok == "-" or tok in ("--ignore-environment", "--null", "--debug", "--list-signal-handling", "--block-signal", "--default-signal", "--ignore-signal") or tok.startswith(("--block-signal=", "--default-signal=", "--ignore-signal=")):
                tokens = tokens[1:]
            elif tok.startswith("--"):
                return False
            elif tok.startswith("-"):
                step = 1
                for k, ch in enumerate(tok[1:]):
                    if ch == "S":
                        return False
                    if ch in ("u", "C", "a"):
                        if k + 1 == len(tok[1:]):
                            step = 2
                        break
                    if ch not in ("i", "0", "v"):
                        return False
                tokens = tokens[step:]
            elif "=" in tok and not tok.startswith("=") and "/" not in tok.split("=", 1)[0]:
                tokens = tokens[1:]
            else:
                break
    if len(tokens) < 2:
        return False
    exe = os.path.basename(tokens[0])
    if exe == "qwenpaw":
        return tokens[1] == "app"
    is_py = exe.lower() in ("python", "pypy3") or exe.lower().startswith("python3")
    is_sh = exe in ("sh", "bash", "dash", "zsh")
    idx = 1 if (is_py or is_sh) else None
    while idx is not None and idx < len(tokens):
        flag = tokens[idx]
        if flag == "--":
            idx += 1
            break
        if flag == "-":
            return False
        if is_py:
            if not flag.startswith("-"):
                break
            if flag == "--check-hash-based-pycs":
                idx += 2
            elif flag.startswith("--"):
                return False
            else:
                step = 1
                for k, ch in enumerate(flag[1:]):
                    if ch in ("c", "m"):
                        return False
                    if ch in ("W", "X", "Q"):
                        if k + 1 == len(flag[1:]):
                            step = 2
                        break
                    if ch not in ("b", "B", "d", "E", "i", "I", "O", "P", "q", "s", "S", "u", "v", "x", "t"):
                        return False
                idx += step
        else:
            if not flag.startswith(("-", "+")):
                break
            if flag == "+":
                return False
            if flag in ("--init-file", "--rcfile"):
                idx += 2
            elif flag.startswith(("--init-file=", "--rcfile=")):
                idx += 1
            elif flag in ("--debug", "--debugger", "--login", "--noediting", "--noprofile", "--norc", "--no-rcs", "--posix", "--restricted", "--verbose"):
                idx += 1
            elif flag.startswith("--"):
                return False
            else:
                cluster = flag[1:]
                step = 1
                for k, ch in enumerate(cluster):
                    if ch in ("c", "s", "D") or (flag.startswith("-") and ch == "n"):
                        return False
                    if ch == "o":
                        glued = exe == "zsh" and k + 1 < len(cluster)
                        if glued:
                            opt_name = cluster[k + 1:]
                        else:
                            if idx + step >= len(tokens):
                                return False
                            opt_name = tokens[idx + step]
                        if exe == "zsh":
                            norm = opt_name.lower().replace("_", "").replace("-", "")
                            neg = flag.startswith("+")
                            if norm.startswith("no") and norm[2:] in ("shinstdin", "stdin", "exec"):
                                neg = not neg
                                norm = norm[2:]
                            if (norm in ("shinstdin", "stdin") and not neg) or (norm == "exec" and neg):
                                return False
                        elif flag.startswith("-") and opt_name == "noexec":
                            return False
                        if glued:
                            break
                        step += 1
                    elif ch == "O" and exe == "bash":
                        step += 1
                idx += step
    if idx is not None and idx + 1 < len(tokens) and os.path.basename(tokens[idx]) == "qwenpaw" and tokens[idx + 1] == "app":
        return True
    if argv is None:
        # Handle space-containing executable/script paths when ps joins argv with spaces.
        for j in range(1, len(tokens)):
            if tokens[j] == "app" and any(os.path.basename(c) == "qwenpaw" and os.path.isfile(c) for c in ([" ".join(tokens[:j])] + ([" ".join(tokens[idx:j])] if idx is not None and idx < j else []))):
                return True
    return False
def _read_process_info(pid):
    try:
        proc = subprocess.run(["ps", "-ww", "-o", "uid=,args=", "-p", str(pid)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True, check=False)
        lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()] if proc.returncode == 0 else []
        parts = lines[0].split(None, 1) if lines else []
        return (int(parts[0]), parts[1], None) if len(parts) == 2 and parts[0].isdigit() else None
    except OSError:
        try:
            proc_dir = Path("/proc") / str(pid)
            argv = [arg.decode("utf-8", "surrogateescape") for arg in (proc_dir / "cmdline").read_bytes().split(b"\x00") if arg]
            return (proc_dir.stat().st_uid, " ".join(argv), argv) if argv else None
        except OSError:
            return None
pid_path, excluded = Path(sys.argv[1]), {os.getpid(), os.getppid(), int(sys.argv[2]), int(sys.argv[3])}
try:
    raw_pid = pid_path.read_bytes()[:64].strip() if stat.S_ISREG(os.lstat(pid_path).st_mode) else b""
except OSError:
    raw_pid = b""
if re.fullmatch(rb"[0-9]+", raw_pid) and int(raw_pid) > 1 and int(raw_pid) not in excluded:
    info = _read_process_info(int(raw_pid))
    if info is not None and info[0] == os.getuid() and _is_qwenpaw_app(info[1], info[2]):
        print(int(raw_pid))
PY
)"
if [ -n "$OLD_QWENPAW_PID" ]; then
  echo "  停止已有 QwenPaw 进程 (PID: $OLD_QWENPAW_PID)..."
  kill "$OLD_QWENPAW_PID" 2>/dev/null || true
  sleep 2
fi
nohup qwenpaw app --host 0.0.0.0 --port 8088 > "$QWENPAW_DIR/qwenpaw.log" 2>&1 &
QWENPAW_PID=$!
tmp_pid="$(mktemp "$QWENPAW_DIR/.qwenpaw.pid.XXXXXX")"
if ! (chmod 600 "$tmp_pid" && printf '%s\n' "$QWENPAW_PID" > "$tmp_pid" && python3 -c 'import os, sys; os.replace(sys.argv[1], sys.argv[2])' "$tmp_pid" "$PID_FILE"); then
  rm -f "$tmp_pid"
  exit 1
fi
echo "  QwenPaw 已启动 (PID: $QWENPAW_PID)"
echo "  等待服务就绪..."
sleep 5

# 验证服务是否正常
if curl -s -o /dev/null -w "%{http_code}" "http://localhost:8088/" 2>/dev/null | grep -q "200\|404"; then
  echo "  服务已就绪"
else
  echo "  警告: 服务可能未就绪，请查看日志: tail -f $QWENPAW_DIR/qwenpaw.log"
fi

echo ""
echo "=============================="
echo " 部署完成!"
echo "=============================="
echo ""
echo "服务地址:  http://localhost:8088/"
echo "日志文件:  $QWENPAW_DIR/qwenpaw.log"
echo "PID 文件:  $PID_FILE"
echo "停止服务:  kill $QWENPAW_PID"
echo ""
echo "在钉钉中搜索你的机器人名称即可开始对话。"
echo ""
echo "如需查看钉钉频道状态:"
echo "  qwenpaw channels list"
