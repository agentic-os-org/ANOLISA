# Bash 脚本编写指南

本文档提供 ALinux 4 环境下编写健壮 bash 脚本的详细指南。

---

## 安全三要素

始终在每个非平凡脚本的顶部使用：

```bash
#!/usr/bin/env bash
set -euo pipefail
# -e: 出错时退出
# -u: 将未设置变量视为错误
# -o pipefail: 管道中任何命令失败则管道失败
```

---

## 退出时清理

只在 `EXIT` 中清理临时目录。收到 `INT` 或 `TERM` 时先分别以 130 或 143 退出，再由 `EXIT` 统一清理。这样即使上一个命令成功，调用方也能识别中断，清理函数只执行一次。

```bash
TMPDIR_WORK=""
cleanup() {
    local exit_code=$?
    [[ -n "$TMPDIR_WORK" ]] && rm -rf "$TMPDIR_WORK"
    exit "$exit_code"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# 使用 mktemp 创建安全的临时目录
TMPDIR_WORK=$(mktemp -d)
```

---

## 参数解析

把选项放在唯一的部署目标前，例如 `./deploy.sh -e staging -d app.example`。
`getopts` 遇到目标就会停止解析，也可能把紧跟在 `-e` 后的 `-d` 当作环境名。
为避免误执行部署，下面的模板拒绝多余参数，环境名和目标都不能为空或以 `-` 开头。

```bash
usage() {
    echo "用法: $0 [-e 环境] [-d] <目标>"
    echo "  -e 环境   环境(默认: staging)"
    echo "  -d       试运行模式"
    exit 1
}

ENV="staging"
DRY_RUN=false

while getopts ":e:dh" opt; do
    case $opt in
        e)
            [[ -n "$OPTARG" && "$OPTARG" != -* ]] || { echo "错误: -e 需要环境名" >&2; usage; }
            ENV="$OPTARG"
            ;;
        d) DRY_RUN=true ;;
        h) usage ;;
        :) echo "选项 -$OPTARG 需要参数。" >&2; usage ;;
        \?) echo "未知选项: -$OPTARG" >&2; usage ;;
    esac
done
shift $((OPTIND - 1))

if [[ $# -ne 1 || -z "$1" || "$1" == -* ]]; then
    echo "错误: 请将选项放在唯一的部署目标前" >&2
    usage
fi
TARGET="$1"
```

---

## 日志记录

带时间戳的日志函数：

```bash
log() { echo "[$(date '+%Y-%m-%dT%H:%M:%S')] $*"; }
log "开始部署: env=$ENV target=$TARGET"
```

---

## 试运行模式

包装器函数实现试运行：

```bash
run() {
    if [[ "$DRY_RUN" == true ]]; then
        echo "[试运行] $*"
    else
        "$@"
    fi
}

run rsync -av --exclude='.git' "./" "deploy@${TARGET}:/opt/app/"
```

---

## 完整脚本模板

```bash
#!/usr/bin/env bash
set -euo pipefail

# 退出时清理
TMPDIR_WORK=""
cleanup() {
    local exit_code=$?
    [[ -n "$TMPDIR_WORK" ]] && rm -rf "$TMPDIR_WORK"
    exit "$exit_code"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# 参数解析
usage() {
    echo "用法: $0 [-e 环境] [-d] <目标>"
    echo "  -e 环境   环境(默认: staging)"
    echo "  -d       试运行模式"
    exit 1
}

ENV="staging"
DRY_RUN=false

while getopts ":e:dh" opt; do
    case $opt in
        e)
            [[ -n "$OPTARG" && "$OPTARG" != -* ]] || { echo "错误: -e 需要环境名" >&2; usage; }
            ENV="$OPTARG"
            ;;
        d) DRY_RUN=true ;;
        h) usage ;;
        :) echo "选项 -$OPTARG 需要参数。" >&2; usage ;;
        \?) echo "未知选项: -$OPTARG" >&2; usage ;;
    esac
done
shift $((OPTIND - 1))

if [[ $# -ne 1 || -z "$1" || "$1" == -* ]]; then
    echo "错误: 请将选项放在唯一的部署目标前" >&2
    usage
fi
TARGET="$1"

# 创建临时目录
TMPDIR_WORK=$(mktemp -d)

# 日志函数
log() { echo "[$(date '+%Y-%m-%dT%H:%M:%S')] $*"; }

# 试运行包装器
run() {
    if [[ "$DRY_RUN" == true ]]; then
        echo "[试运行] $*"
    else
        "$@"
    fi
}

# 主逻辑
log "开始部署: env=$ENV target=$TARGET dry_run=$DRY_RUN"
run rsync -av --exclude='.git' "./" "deploy@${TARGET}:/opt/app/"
log "部署完成"
```

---

## 常见陷阱与解决

| 问题 | 原因 | 解决方案 |
|------|------|----------|
| 脚本意外退出且无错误消息 | `set -e` 被返回非零的命令触发 | 添加 `\|\|` 逻辑或使用 `set +e` 临时禁用 |
| 变量未定义导致退出 | `set -u` 检测到未设置变量 | 使用 `${VAR:-default}` 提供默认值 |
| 管道中某命令失败被忽略 | 未使用 `pipefail` | 确保 `set -o pipefail` |
| 空格导致参数拆分 | 变量未加引号 | 始终使用 `"$VAR"` 而非 `$VAR` |
