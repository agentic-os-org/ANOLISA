# selective-claw

[OpenClaw](https://github.com/openclaw/openclaw) 的选择性上下文管理插件。将所有消息完整保存在 SQLite 中，通过摘要压缩旧轮次 + 保留最近轮次原文的方式管理上下文窗口，并提供 `expand_turn` 工具让 LLM 按需展开被压缩的历史轮次。

## 目录

- [功能概述](#功能概述)
- [工作原理](#工作原理)
- [快速上手](#快速上手)
- [配置项](#配置项)
- [项目架构](#项目架构)
- [开发指南](#开发指南)
- [许可证](#许可证)

## 功能概述

当对话变长时，Agent 通常会丢失早期的决策、约束和上下文。selective-claw 通过以下方式解决这个问题：

1. **持久化所有消息** — 存入 SQLite 数据库，永不删除
2. **摘要压缩旧轮次** — 超出 freshTailTurns 的旧轮次自动生成一句话摘要
3. **保留最近轮次原文** — 最近 N 个 turn 的消息始终原样传递给 LLM
4. **按需展开** — LLM 可通过 `expand_turn` 工具，按窗口中的轮次编号展开被压缩轮次的完整原始消息

最近一次成功组装的上下文窗口编号会映射到持久归档轮次，完整轮次在缓存淘汰或重启后仍可
召回。每次 `assemble` 替换内存窗口和持久映射；`afterTurn` 继续归档和生成摘要，不改动
已发布的窗口。保存的消息边界排除同轮后来追加的消息；局部轮次、改写轮次或归档角色写法
不同的轮次，在实时缓存丢失后返回缺失。窗口外编号仍按原归档编号查找，并返回存储的角色
和内容。旧窗口标签会按最新成功窗口解析，可能静默返回新对应轮次的内容，
不会因标签过期而报告缺失；同会话并发运行也没有独立的窗口标识。映射写入失败会
使宿主收到上下文组装错误；操作人员须修复归档写入问题后重试。此时保留上一份完整映射，
但不回滚此前导入的消息。新增的 `recall_aliases` 表不改写消息，旧版本忽略该表。
完整边界见[用户指南](../../../../docs/user-guide/zh/tokenless/framework-integration.md#openclaw)。

归档、历史摘要和 `expand_turn` 使用相同的轮次边界。宿主的 `custom` 消息按归档规则开始一个新轮次，后续问答的摘要与展开编号保持对应。

宿主传入的 `tokenBudget` 按本地 Token 估算限制组装结果：优先保留完整的最近轮次，
剩余空间保留连续的较新历史摘要，遇到放不下的摘要后不再填入更旧的轮次。省略范围会在
预算允许时显示为带 `expand_turn` 提示的标记；空间不足以容纳标记时，宿主日志仍会记录
省略范围。原始消息保留在 SQLite 中，不会截断工具调用或工具结果。
如果最近轮次本身已经超过预算，组装抛出从插件入口导出的 `TokenBudgetExceededError`
（`RangeError` 的子类），携带 `requiredTokens`、`tokenBudget`、`freshTailTurnCount` 和
`freshTailMessageCount`。宿主应捕获该错误、减少近期输入或提高预算后重试。直接调用
`Assembler` 时，预算必须为有限正数，否则抛出 `TypeError`；`stats.droppedTurns` 只统计已显示的无摘要预览，
`stats.omittedTurns` 单独统计预算省略的轮次。
宿主预算缺失、非有限或非正时，沿用 128,000 的默认预算。标记放不下时，模型看不到
省略范围；日志仅供宿主诊断，并不保证模型能发现或恢复被省略的信息。这不改变归档
召回的编号和缓存行为。预算只约束插件成功返回的本地估算，不包括宿主另加的消息或
提供方的实际计数。OpenClaw 2026.5.22 会捕获组装错误并继续使用原始流水线消息，
因此插件拒绝超大近期上下文不等于宿主阻止超限请求。

## 工作原理

```
Gateway 调用链：assemble() → LLM 推理 → afterTurn()

assemble() 组装上下文：
┌─────────────────────────────────────────┐
│  [summary] Earlier conversation context: │  旧轮次的一句话摘要
│  Turn 1: 讨论了部署方案                    │
│  Turn 3: 确定了数据库选型                   │
├─────────────────────────────────────────┤
│  最近 3 个 turn 的原始消息                  │  原样保留
│  (user/assistant/tool 消息)               │
└─────────────────────────────────────────┘

LLM 推理时：
  - 看到摘要，如果需要某个旧 turn 的细节
  - 调用 expand_turn({ turn_ids: [1] })
  - 工具返回该 turn 的完整原始消息

afterTurn() 生成摘要：
  - 为 freshTail 之外且尚无摘要的 turn 并行调用 LLM
  - 每个 turn 生成一句话摘要，存入 DB
```

每个会话最多同时生成 4 份摘要。`assemble` 和 `afterTurn` 遇到相同输入时共享正在进行的请求。
模型调用失败或只返回预览后，该会话暂停调用 60 秒，期间用原文首行预览，原始消息仍可通过
`expand_turn` 展开。到期后的下一次组装或轮次结束只放行一次探测；成功后恢复正常生成，
失败则再等 60 秒。预览和重试状态只在内存中保留，会话被逐出缓存或引擎重启后即可重新尝试。
成功生成的完整轮次摘要才会写入归档。

## 快速上手

### 前置条件

- 支持插件上下文引擎的 OpenClaw（`>=2026.5.22`）
- Node.js 22+（需要 `node:sqlite` 内置模块）

### 安装插件

通过本地路径安装（源码方式）：

```bash
openclaw plugins install /path/to/selective-claw
```

### 验证生效

安装后，selective-claw 会自动注册为上下文引擎，并注册 `expand_turn` 和 `search_turns` 工具。
默认配置即可工作，无需额外设置。

`search_turns({ query: "Docker compose", limit: 5 })` 可在当前会话的全部已存储消息中按关键词查找轮次，
包括尚未摘要的最近消息。所有关键词必须出现在同一条消息中，引号短语还要求词语相邻。
每个匹配项返回 `turnSeq`、消息序号、角色和简短预览；再将需要的轮次编号传给
`expand_turn({ turn_ids: [2] })` 读取完整消息。默认返回 5 条匹配消息，`limit` 必须为 1–20 的整数。
`found` 是当前页的消息数；`truncated` 为 true 时，用 `nextOffset` 作为下一次查询的 `offset`。
先检查 `status`，区分无匹配、参数错误、未确定会话、无已存储消息及搜索不可用。
两个工具都绑定调用方会话；无法确定会话时返回 `session_unresolved`，不会读取其他活跃会话。
完整用法见[Agent 集成指南](../../../../docs/user-guide/zh/tokenless/framework-integration.md)。

## 配置项

所有配置均为可选。在 OpenClaw 配置的 `plugins.entries.selective-claw.config` 中设置；
宿主通过 `api.pluginConfig` 将这些选项传给插件：

```json
{
  "plugins": {
    "entries": {
      "selective-claw": {
        "config": {
          "enabled": true,
          "freshTailTurns": 3,
          "dbPath": "~/.openclaw/selective-claw.db"
        }
      }
    }
  }
}
```

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `enabled` | `true` | 启用或禁用插件 |
| `freshTailTurns` | `3` | 始终保留原文的最近轮次数 |
| `dbPath` | `~/.openclaw/selective-claw.db` | SQLite 数据库文件路径 |

`dbPath` 中的 `~/` 会展开为当前用户的主目录。未设置路径时使用 `OPENCLAW_STATE_DIR`，
该环境变量也未设置时使用 `~/.openclaw`。设置 `enabled: false` 时不打开数据库，也不注册引擎或工具。

## 项目架构

```
selective-claw/
├── src/
│   ├── plugin/index.ts      # OpenClaw 插件入口，注册引擎和 expand_turn 工具
│   ├── engine.ts             # ContextEngine 与注册工具的窗口召回实现
│   ├── assembler.ts          # 摘要 + fresh tail 组装器
│   ├── recall-tool.ts        # 旧独立归档召回辅助函数与结果类型
│   ├── summarize.ts          # LLM 摘要生成
│   ├── estimate-tokens.ts    # Token 估算
│   ├── fts5-sanitize.ts      # FTS5 查询清理
│   ├── openclaw-bridge.ts    # OpenClaw 类型定义
│   ├── types.ts              # 配置类型
│   ├── db/
│   │   ├── connection.ts     # SQLite 连接（WAL 模式）
│   │   └── migration.ts      # 数据表：messages、recall_aliases、FTS5
│   └── store/
│       ├── message-store.ts  # 消息 CRUD + 全文搜索
│       └── index.ts          # 重导出
├── benchmark/                # 手动运行的迁移性能基准
└── test/                     # Vitest 测试套件（64 个测试）
```

### 核心设计决策

- **`ownsCompaction: true`** — 告知 OpenClaw 不要触发自带的自动压缩，由 selective-claw 管理上下文
- **`compact()` 返回成功** — 实际裁剪在 assemble 中完成，compact 只是告诉 gateway "已处理"
- **消息通过 reconcile 入库** — Gateway 不调用 ingest()，消息通过 assemble/afterTurn 的 params.messages 增量导入
- **内容对齐** — reconcileMessages 使用 rawMessage JSON 匹配做增量导入，处理 gateway 替换消息的情况
- **FTS5 + Porter 词干提取** — `tokenize='porter unicode61'` 提供词干化和 Unicode 支持

## 开发指南

```bash
# 安装依赖
npm install

# 运行测试（需要 Node 22+，使用 node:sqlite）
npm test

# 构建
npm run build
```

### 运行测试

测试使用内存数据库，无需文件系统配置：

```bash
npm test                              # 全部 64 个测试
npx vitest run test/assembler.test.ts # 运行单个测试套件
```

### 迁移性能基准

安装开发依赖后，手动比较旧归档回填的新旧 SQL：

```bash
node --experimental-sqlite benchmark/turn-backfill.mjs --rows=1000,2000,4000 --rounds=3
```

脚本使用临时文件数据库和生产连接配置，输出原始样本、中位数与查询计划，
并核对消息、轮次和全文索引。偶数轮数取两个中间样本的均值。
计时仅覆盖完整迁移，不包含数据准备，也不代表整个会话的性能。
旧算法在较大归档上可能运行较久。

此基准不由 `npm test` 自动执行，也没有 CI 耗时门槛或查询计划断言；
修改回填 SQL 时应手动复跑，正确性测试通过不能单独排除执行成本回退。

## 许可证

Apache License 2.0
