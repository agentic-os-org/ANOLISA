# 默认网关检查脚本

`scripts/network_gateway.sh` 从 `ip route show default` 中取第一条使用 `via` 形式的默认路由的合法 IPv4 网关，校验后再执行 `ping`，避免主机存在多个默认路由时把多个地址展开成 `ping` 的额外参数。

## 用法

```bash
bash scripts/network_gateway.sh
PING_COUNT=2 bash scripts/network_gateway.sh
```

## 行为

- 每次检查只运行一次 `ip route show default`。查询成功后，按输出顺序检查 `default via` 和 `default nhid <数字 ID> via` 路由，跳过无效地址，选取第一个合法的 IPv4 网关。
- 网关地址必须紧跟在 `via` 后面，包含四段十进制数（每段 0–255，无前导零或多余字符）。脚本跳过 `default dev <接口>`、`blackhole`、`unreachable` 或 `nexthop` 等非直接 `via` 形式。
- 路由查询失败时保留失败状态，输出 `default route lookup failed`，即使已经读到部分路由也不执行 `ping`。
- 查询结果中没有合法 IPv4 网关时，向 stderr 输出 `Error: no IPv4 default gateway found` 并以状态 1 退出，不调用 `ping`。
- `ping` 失败时保留 `ping` 的退出状态。
- `PING_COUNT` 未设置或为空时默认为 `4`；设置非空值时必须是无前导零的正整数（如 `1`、`2`、`4`）且不超过 `2147483647`（`ping -c` 的 C int 上限），否则在查询路由和执行 `ping` 前向 stderr 输出 `Error: invalid PING_COUNT:` 与用法并以状态 2 退出。
- `-h`/`--help` 输出用法并以状态 0 退出（不受 `PING_COUNT` 影响）；只接受无参数或单个 `-h`/`--help`，显式空参数、多余参数或其他未知参数以状态 2 退出，且不调用 `ping`。
- `PING_COUNT` 超过 `2147483647` 时同样在查询路由前以状态 2 退出，不会把溢出值传给 `ping -c`。
