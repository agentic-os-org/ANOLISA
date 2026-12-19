#!/usr/bin/env bash
# QwenPaw 一键安装部署脚本
# 用法: bash setup.sh <百炼API_KEY> <钉钉CLIENT_ID> <钉钉CLIENT_SECRET> [模型名称]
#
# 示例:
#   bash setup.sh sk-xxxx dingxxxx your_secret
#   bash setup.sh sk-xxxx dingxxxx your_secret qwen3-235b-a22b-thinking-2507

set -euo pipefail

# ── 参数校验 ──────────────────────────────────────────────
DASHSCOPE_API_KEY="${1:-}"
DINGTALK_CLIENT_ID="${2:-}"
DINGTALK_CLIENT_SECRET="${3:-}"
MODEL_NAME="${4:-qwen3-max}"

if [ "$#" -gt 4 ] || [ -z "$DASHSCOPE_API_KEY" ] ||
   [ -z "$DINGTALK_CLIENT_ID" ] || [ -z "$DINGTALK_CLIENT_SECRET" ]; then
  echo "用法: bash setup.sh <百炼API_KEY> <钉钉CLIENT_ID> <钉钉CLIENT_SECRET> [模型名称]"
  echo ""
  echo "必填参数:"
  echo "  百炼API_KEY        以 sk- 开头，从 https://bailian.console.aliyun.com/ 获取"
  echo "  钉钉CLIENT_ID      即 AppKey，从钉钉开发者后台获取"
  echo "  钉钉CLIENT_SECRET  即 AppSecret，从钉钉开发者后台获取"
  echo ""
  echo "可选参数:"
  echo "  模型名称           默认 qwen3-max，可选 qwen3-235b-a22b-thinking-2507, deepseek-v3.2 等"
  exit 1
fi

if [[ "$DASHSCOPE_API_KEY" != sk-* ]]; then
  echo "错误: 百炼 API Key 应以 sk- 开头，请检查"
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
QWENPAW_DIR="$HOME/.qwenpaw"
SECRET_DIR="$HOME/.qwenpaw.secret"

echo "=============================="
echo " QwenPaw 安装部署"
echo "=============================="
echo "百炼 API Key:  ${DASHSCOPE_API_KEY:0:8}..."
echo "钉钉 Client ID: ${DINGTALK_CLIENT_ID:0:8}..."
echo "模型: $MODEL_NAME"
echo ""

# ── 步骤 1: 检查并安装 uv ─────────────────────────────────
echo "[1/6] 检查 uv..."
uv_command=uv
if command -v uv &>/dev/null; then
  echo "  uv 已安装: $(uv --version 2>/dev/null)"
else
  echo "  uv 未安装，正在安装..."
  if pip install uv -i https://mirrors.aliyun.com/pypi/simple/ -q 2>/dev/null; then
    if ! command -v uv &>/dev/null && [ -x "$HOME/.local/bin/uv" ]; then
      uv_command="$HOME/.local/bin/uv"
    fi
    echo "  uv 安装完成 (pip): $("$uv_command" --version 2>/dev/null)"
  else
    echo "  pip 安装失败，尝试官方脚本..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
    echo "  uv 安装完成 (script): $(uv --version 2>/dev/null)"
  fi
fi

# ── 步骤 2: 安装 QwenPaw ──────────────────────────────────
echo "[2/6] 安装 QwenPaw..."
# Non-login shells may not have read the PATH entry written by setup.
if ! command -v qwenpaw &>/dev/null \
  && [ -n "${QWENPAW_DIR:-}" ] \
  && [ -f "${QWENPAW_DIR}/bin/qwenpaw" ] \
  && [ -x "${QWENPAW_DIR}/bin/qwenpaw" ]; then
  export PATH="$PATH:${QWENPAW_DIR}/bin"
fi
if command -v qwenpaw &>/dev/null; then
  echo "  qwenpaw 已安装: $(qwenpaw --version 2>/dev/null || echo '未知版本')"
else
  if "$uv_command" pip install qwenpaw --index-url https://mirrors.aliyun.com/pypi/simple/ 2>/dev/null; then
    echo "  安装完成 (阿里云镜像)"
  else
    echo "  阿里云镜像安装失败，尝试官方脚本..."
    curl -fsSL https://qwenpaw.agentscope.io/install.sh | bash
  fi
  export PATH="$HOME/.qwenpaw/bin:$PATH"
  # 写入 bashrc（如果还没有的话）
  if ! grep -q '.qwenpaw/bin' "$HOME/.bashrc" 2>/dev/null; then
    echo 'export PATH="$HOME/.qwenpaw/bin:$PATH"' >> "$HOME/.bashrc"
  fi
  echo "  安装完成: $(qwenpaw --version 2>/dev/null || echo '请重新打开终端')"
fi

# ── 步骤 3: 创建目录结构 ──────────────────────────────────
echo "[3/6] 创建目录结构..."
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
mkdir -p "$QWENPAW_DIR/media"
mkdir -p "$QWENPAW_DIR/active_skills"
mkdir -p "$QWENPAW_DIR/customized_skills"
(umask 077 && mkdir -p "$SECRET_DIR/providers/builtin" "$SECRET_DIR/providers/custom")
chmod 700 "$SECRET_DIR" "$SECRET_DIR/providers" "$SECRET_DIR/providers/builtin" "$SECRET_DIR/providers/custom"
echo "  目录创建完成"

# ── 步骤 4: 写入配置文件 ──────────────────────────────────
echo "[4/6] 写入配置文件..."

# Stage all three files before replacing any working configuration.
QP_DINGTALK_CLIENT_ID="$DINGTALK_CLIENT_ID" \
QP_DINGTALK_CLIENT_SECRET="$DINGTALK_CLIENT_SECRET" \
QP_DASHSCOPE_API_KEY="$DASHSCOPE_API_KEY" \
QP_MODEL_NAME="$MODEL_NAME" \
python3 - "$SKILL_DIR/reference" "$QWENPAW_DIR" "$SECRET_DIR/providers" <<'PY'
import json
import os
import sys
import tempfile
from pathlib import Path


def render_template(template: Path, assignments: dict) -> str:
    if not template.is_file():
        raise SystemExit(f"错误: 找不到模板文件 {template}")
    try:
        with template.open(encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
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
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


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

staged = {}
try:
    for template, dest, assignments in configs:
        if not dest.is_symlink() and dest.is_dir():
            raise SystemExit(f"错误: 配置文件路径是目录: {dest}")
        payload = render_template(template, assignments)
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
        os.replace(staged[dest], dest)
        del staged[dest]
finally:
    for tmp_name in staged.values():
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
PY
echo "  config.json 已写入"
echo "  dashscope.json 已写入"
echo "  active_model.json 已写入"

# 3d: Markdown 文件 — 复制到 ~/.qwenpaw/（原子替换避免写穿已有符号链接）
for md_file in AGENTS.md SOUL.md PROFILE.md MEMORY.md BOOTSTRAP.md HEARTBEAT.md; do
  src="$SKILL_DIR/reference/$md_file"
  dest="$QWENPAW_DIR/$md_file"
  if [ -f "$src" ]; then
    tmp_md=$(mktemp "$QWENPAW_DIR/.${md_file}.XXXXXX")
    if cp "$src" "$tmp_md" && chmod 644 "$tmp_md" && python3 -c 'import os, sys; os.replace(sys.argv[1], sys.argv[2])' "$tmp_md" "$dest"; then
      :
    else
      rm -f "$tmp_md"
      exit 1
    fi
  else
    echo "  警告: 找不到 $src，跳过"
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
  if python3 -c 'import json, sys
with open(sys.argv[1], encoding="utf-8-sig") as fh:
    json.load(fh)' "$jf" 2>/dev/null; then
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

# 先停掉旧进程（如果有）
if pgrep -f "qwenpaw app" > /dev/null 2>&1; then
  echo "  停止已有 QwenPaw 进程..."
  kill $(pgrep -f "qwenpaw app") 2>/dev/null || true
  sleep 2
fi

if [ -L "$QWENPAW_DIR/qwenpaw.log" ]; then
  echo "错误: 日志文件不能是符号链接: $QWENPAW_DIR/qwenpaw.log" >&2
  exit 1
fi
nohup qwenpaw app --host 0.0.0.0 --port 8088 > "$QWENPAW_DIR/qwenpaw.log" 2>&1 &
QWENPAW_PID=$!
echo "  QwenPaw 已启动 (PID: $QWENPAW_PID)"
echo "  等待服务就绪..."
# Probe attempts and each connection are bounded; a dead process cannot become ready.
QWENPAW_READY=false
for readiness_attempt in {1..30}; do
  if ! kill -0 "$QWENPAW_PID" 2>/dev/null; then
    echo "  错误: QwenPaw 进程已退出，请查看日志: $QWENPAW_DIR/qwenpaw.log"
    exit 1
  fi
  readiness_status=$(curl -s --connect-timeout 2 --max-time 2 -o /dev/null \
    -w "%{http_code}" "http://localhost:8088/" 2>/dev/null) || readiness_status=""
  case "$readiness_status" in
    200|404) QWENPAW_READY=true; break ;;
  esac
  sleep 1
done
if [ "$QWENPAW_READY" != true ]; then
  echo "  错误: QwenPaw 服务未就绪，请查看日志: $QWENPAW_DIR/qwenpaw.log"
  exit 1
fi
echo "  服务已就绪"

echo ""
echo "=============================="
echo " 部署完成!"
echo "=============================="
echo ""
echo "服务地址:  http://localhost:8088/"
echo "日志文件:  $QWENPAW_DIR/qwenpaw.log"
echo "停止服务:  kill $QWENPAW_PID"
echo ""
echo "在钉钉中搜索你的机器人名称即可开始对话。"
echo ""
echo "如需查看钉钉频道状态:"
echo "  qwenpaw channels list"
