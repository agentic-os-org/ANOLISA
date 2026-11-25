# AW Provider 协作目录

[English](README.md)

本目录收录具体的 AW Provider 实现。每个子目录独立维护自身的桥接代码、契约测试、配置示例与构建说明。
AW 框架和协议库留在 `../src/aw/crates/`。

| Provider | 能力 | 来源 |
| --- | --- | --- |
| [Ask](ask/README_zh.md) | 逐次审批 Shell 调用 | 应用的审批回调 |
| [model-policy](model-policy/README_zh.md) | API 与模型精确白名单 | 独立 Python 3 示例 |
| [sec-core](agent-sec-core/README_zh.md) | 代码、PII、Skill 与 Bash 沙箱检查 | 第一方 sec-core CLI 与守护进程 |
| [Tokenless](tokenless/README_zh.md) | 工具输出压缩与命令建议 | 单独安装的 Tokenless CLI |
| [compress2file](compress2file/README_zh.md) | 记录压缩前的快照和元数据 | 独立 Python 3 示例 |
| [ws-ckpt](ws-ckpt/README_zh.md) | 提交输入时创建工作区快照 | 单独安装的 ws-ckpt CLI 和守护进程 |
| [Semantic Arbiter](semantic-arbiter/README_zh.md) | 仅观察的 `task_scope` shadow 评估 | 第一方 `src/semantic-arbiter` 库 |

Semantic Arbiter 使用独立的 `aw-provider-semantic-arbiter` 包和同名程序。
Shadow 评估不批准或阻断工具执行；该 Provider 不包含在 AW 安装器或发行包中。

## 选择托管与分发路径

| 路径 | 适用场景 | 运行时接入 |
| --- | --- | --- |
| 仓内协作（`providers/<name>/`） | 向 ANOLISA 贡献公共或一方 Provider | 在 `providers.<id>.transport.argv` 中指定已安装程序 |
| 独立仓库 | 独立维护与发布 Provider | 通过 stdio 实现 `aw-provider/v1alpha2` 并配置 `transport.argv` |
| 归档 / RPM 打包 | 与 AW 配套分发 `sec-core` 或 `tokenless` | 使用 `distribution/packaging/aw/` 脚本或 RPM spec 构建 |

AW 运行时只依赖 `aw-provider/v1alpha2` stdio 协议和 `transport.argv` 指向的可执行文件，不依赖 Cargo 包名或源码路径。

## 贡献新 Provider

在 `providers/<name>/` 新增实现时，一并提交以下内容：

1. 维护人联系方式、上游来源、许可证、支持的后端版本，以及双语 `README.md` / `README_zh.md`。
2. Provider 实现、接入 AW 门禁的离线契约测试，以及可运行的配置示例。
3. 构建安装步骤、后端依赖、数据路径和清理步骤。

遵守以下工作区约束：

- 每个 Rust Provider 维护独立的 `Cargo.toml` 和 `Cargo.lock`；`providers/` 不设公共 Cargo workspace。
- 框架 crate 不依赖具体 Provider。
- 原生框架适配留在 `aw-adapter`，后端策略逻辑留在 Provider。
- 其他语言使用自有工具链，并通过 stdio 实现同一协议即可。

## 打包与分发

组件 owner 维护 Provider 的实现、依赖和发布。
OS 发行方选择兼容的框架、Provider 和后端版本，验证组合并交付安装与升级包。

当前构建边界：仓内两个 Rust Provider（`agent-sec-core` 和 `tokenless`）仍引用仓库内的 AW 库，且 Tokenless 组合测试依赖 `sec-core` 桥接库，暂不支持仓外独立构建。

从干净检出构建独立的 `core`、`sec-core`、`tokenless` 和 `ws-ckpt` 归档：

```bash
make -C distribution aw-packages VERSION=0.3.0 COMPONENTS='core sec-core tokenless ws-ckpt' OUTPUT="$PWD/target/aw-packages"
```

在 `providers/` 下新增子目录不会自动加入归档。若要纳入统一分发，还需在 `distribution/packaging/aw/` 中补充包清单、构建安装逻辑和生命周期测试。

### 本地扩展安装器与 RPM 边界

- AW 本地 raw 扩展安装器只接受声明 `aw-provider/v1alpha2` 的 `package.json` bundle，拒绝旧版 `manifest.json`、core 包和普通后端程序。
- 运行 Provider 不要求使用本地扩展安装器；在 `providers.<id>.transport.argv` 中填写已安装程序的路径即可。
- 以 RPM 交付 Provider 时，声明其后端依赖，后端程序与服务由后端 owner 交付。

协议规范、最小骨架与验证入口见 [Provider 开发与分发](../docs/developer-guide/zh/aw/providers/index.md)。
