# AW 的 ws-ckpt Provider

[English](README.md)

此 Provider 在 AW 的 `input.submit` Hook 调用已安装的 `ws-ckpt` CLI。
自动快照默认关闭。请分别安装 AW 和兼容的 ws-ckpt CLI、守护进程。
AW Provider 归档自带 ws-ckpt Skill，可用于在对话里绑定工作区和管理开关。

## 构建和安装

在 Linux 上从仓库根目录构建。

```bash
./scripts/build-all.sh --component aw-provider-ws-ckpt --no-install
make -C providers/ws-ckpt install PREFIX=/usr/local DESTDIR=/absolute/path/to/staging-root
```

原生安装把 Provider 放在 `<prefix>/libexec/aw/providers/ws-ckpt/`，
能力清单和完整示例放在 `<prefix>/share/aw/providers/ws-ckpt/`。如果设置了
`AWPRJ`，使用该命名空间下的路径。原生安装只复制 Provider 文件。

### 配置原生安装

先安装 AW 和 Qoder CLI、登录 Qoder 并启动 ws-ckpt 守护进程。填写实际的安装
前缀和安装时使用的 `AWPRJ`。如果覆盖了 `LIBEXECDIR` 或 `DATADIR`，请使用对应的路径。

```bash
PREFIX=/usr/local
AWPRJ=
AW_HOME="$HOME/.config/aw/ws-ckpt-native"
PROVIDERS_DIR="${PREFIX%/}/libexec/${AWPRJ:+$AWPRJ/}aw/providers"
WS_CKPT_CLI="$(command -v ws-ckpt)"
AW_QODER="$(command -v qodercli)"
```

将 `${PREFIX%/}/share/${AWPRJ:+$AWPRJ/}aw/providers/ws-ckpt/examples/aw.yaml`
复制为新的配置 `$AW_HOME/aw.yaml`，文件权限设为 `0600`。保留 `spec.agents` 下的 `qoder`，
删除未使用的目标。将 `spec.daemon.state_dir` 设为 `$AW_HOME/state`，在
`spec.agents.qoder.argv` 中只填写 `$AW_QODER` 对应的绝对路径。Provider 的 `transport.argv` 依次填写
`$PROVIDERS_DIR/ws-ckpt/aw-provider-ws-ckpt`、`--cli` 和 `$WS_CKPT_CLI`。
在 YAML 中填写实际的绝对路径。需要自动安装 Skill 时，将 `config.skills.qoder.source`
指向 ws-ckpt 已安装的 Skill。无需自动安装时，将 Provider 配置写成 `config: {}`。

执行 `aw config validate --config "$AW_HOME/aw.yaml"` 后，继续[启动 Qoder](#启动-qoder)。

## 安装 Provider 归档

先安装 AW、登录 Qoder 并启动 ws-ckpt 守护进程。选择包含 ws-ckpt Provider 归档的候选产物
或发行版本，在存放归档和 `SHA256SUMS` 的目录执行以下命令。`AW_VERSION` 填归档标明的版本。

```bash
AW_VERSION=0.3.0
AW_PROVIDER_BUNDLE="aw-provider-ws-ckpt-$AW_VERSION-linux-$(uname -m)"
AW_PROVIDER_BUNDLE_DIR="$PWD/$AW_PROVIDER_BUNDLE"
AW_EXTENSION_PREFIX="$HOME/.local/lib/aw/extensions"
(
  set -e
  awk -v archive="$AW_PROVIDER_BUNDLE.tar.gz" '$0 == $1 "  " archive' SHA256SUMS |
    sha256sum --strict --check -
  tar -xzf "$AW_PROVIDER_BUNDLE.tar.gz"
  install -d -m 700 "$HOME/.local/lib/aw"
  aw install --prefix "$AW_EXTENSION_PREFIX" --bundle "$AW_PROVIDER_BUNDLE_DIR"
)
```

## 配置和启动

归档的 `templates/ws-ckpt.json` 为 Qoder 的 `input.submit` Hook 选择
`best_effort` 模式的 `ws-ckpt.auto_snapshot` 能力。用 `--template-var` 将 `PROVIDERS_DIR` 设为
已安装的 `ws-ckpt` Provider 目录的绝对父路径，将 `WS_CKPT_CLI` 设为后端
可执行文件的绝对路径。向 `qoder` 目标提交第一次输入时，如果 Agent 工作目录下的
`.qoder/skills/ws-ckpt` 缺失，Provider 会从随包安装的文件复制 Skill。已有 Skill
会保留，自动快照关闭时也能安装。自定义目标名或 Skill 安装位置可参照
`examples/aw.yaml` 的 `skills` 配置。Agent 的 `PATH` 和 Provider 的 `--cli` 应指向同一个
`ws-ckpt` 可执行文件。

把 Qoder 和 ws-ckpt 的可执行文件所在的绝对目录加入 `PATH`。用安装时的扩展前缀和归档
目录生成配置。自定义配置可省略 `skills`。需要配置时请使用准确的字段名 `skills`，
Provider 校验会拒绝未知字段。

```bash
AW_HOME="$HOME/.config/aw/ws-ckpt"
PROVIDERS_DIR="$AW_EXTENSION_PREFIX/libexec/aw/providers"
WS_CKPT_CLI="$(command -v ws-ckpt)"
AW_QODER="$(command -v qodercli)"

install -d -m 700 "$AW_HOME"
aw config init --short --prefix "$AW_EXTENSION_PREFIX" \
  --config "$AW_HOME/aw.yaml" --state-dir "$AW_HOME/state" \
  --qoder "$AW_QODER" --template "$AW_PROVIDER_BUNDLE_DIR/templates/ws-ckpt.json" \
  --template-var "PROVIDERS_DIR=$PROVIDERS_DIR" \
  --template-var "WS_CKPT_CLI=$WS_CKPT_CLI"
aw config validate --config "$AW_HOME/aw.yaml"
```

将 `aw.yaml` 和 `aw.deployment.json` 放在同一目录。短策略选择 Hook 能力，部署文件保存
可执行文件路径和能力清单。安装的能力清单变更后，重新生成这两个文件。生成的部署配置
为每个 Hook 事件提供 5 秒预算。需要单文件高级配置时，可参考完整示例 `examples/aw.yaml`。

### 启动 Qoder

同一系统账号下运行多份独立的 AW 配置时，请为每份配置使用不同的目标名，例如
`qoder-project-a` 和 `qoder-project-b`。同名目标会共用工作区绑定。将
`aw.deployment.json` 中 `configuration.spec.agents` 下的目标改名。使用完整
`aw.yaml` 时，改 `spec.agents` 下的目标名。如果配置了 Provider 的 `skills` 映射，同步改键。
启动和绑定命令的 `--agent` 及 `WS_CKPT_AW_TARGET` 都使用同一个目标名。
编辑后再执行 `aw config validate --config "$AW_HOME/aw.yaml"`。

如果工作区尚未注册，从工作区外执行 `ws-ckpt init --workspace /absolute/path/to/workspace`。
初始化可能迁移目录并在原路径留下软链接。首次绑定时，填好实际工作区路径，
在启动前以 Agent 用户执行下列命令。

```bash
WS_CKPT_WORKSPACE=/absolute/path/to/workspace
"$PROVIDERS_DIR/ws-ckpt/aw-provider-ws-ckpt" bind \
  --agent qoder --workspace "$WS_CKPT_WORKSPACE"
```

在 Agent 中切换绑定时，先查看当前工作区和目标工作区保存的开关，再确认切换。
在命令行切换时，先在绑定命令后追加 `--preview`。查看结果后，用
`--confirm-preview` 替换 `--preview`，并将返回的完整 JSON 作为一个参数传入。

从工作区外启动 Qoder，示例使用 `AW_HOME`。

```bash
cd "$AW_HOME"

WS_CKPT_AW_TARGET=qoder \
  WS_CKPT_AW_PROVIDER="$PROVIDERS_DIR/ws-ckpt/aw-provider-ws-ckpt" \
  PATH="$(dirname "$WS_CKPT_CLI"):$PATH" \
  aw run --config "$AW_HOME/aw.yaml" --agent qoder
```

Agent 发现 ws-ckpt Skill 后，可以按需在会话里绑定工作区并开启自动快照。
Provider 将绑定和开关保存在系统账户主目录下的
`.local/state/ws-ckpt/aw-policy.json`。
开启时，Provider 通过 ws-ckpt 管理的工作区软链接确认登记。
如果登记软链接被替换，或绑定别名指向别的工作区，Provider 会跳过打点。
核对绑定后重新开启自动快照即可。

自动快照需要支持 `checkpoint --guarded --json` 的 CLI 和支持 Guarded Checkpoint V2 的
daemon。Provider 每次收到输入都会查询当前子卷代次。后端不支持该协议或创建前代次变化时，
本次快照会跳过，不会退回普通 `checkpoint`。

创建结果不明确时，Provider 在本次调用的剩余时间内查询原操作的回执。
若返回 `checkpoint_unconfirmed`，快照可能已经创建，请先查看快照历史。
跨调用重放旧提交时，尤其是在处理了其他输入或发生回滚后，
Provider 可能查询不同代次的回执，或再次发起创建请求。

最近一次结果为 `checkpoint_evidence_capacity_reached` 时，工作区的快照凭据已满。
先用 `ws-ckpt list -w "$WS_CKPT_WORKSPACE" --reverse --limit 20` 查看最近的快照。
删除不再需要的 Guarded 快照可以释放名额。Provider 不会自行删除快照或开启定期清理。
保留策略见 [ws-ckpt 配置说明](https://github.com/agentic-os-org/ANOLISA/blob/main/docs/user-guide/zh/ws-ckpt/configuration.md#cli-配置)。

## 卸载 Provider 归档

退出 Qoder 及使用同一份配置的其他 Agent，再停止 AW 服务并卸载 Provider。

```bash
aw service stop --config "$AW_HOME/aw.yaml"
aw uninstall --prefix "$AW_EXTENSION_PREFIX" aw-provider-ws-ckpt
```
