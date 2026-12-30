# 默认网关检查脚本

`scripts/network_gateway.sh` 从 `ip route show default` 中取第一条使用 `via` 形式的默认路由的合法 IPv4 网关，校验后再执行 `ping`，避免主机存在多个默认路由时把多个地址展开成 `ping` 的额外参数。

## 用法

```bash
bash scripts/network_gateway.sh
PING_COUNT=2 bash scripts/network_gateway.sh
```

## 行为

- 按输出顺序选取第一条以 `default via` 或 `default nhid <数字 ID> via` 开头的路由，读取紧跟 `via` 的网关地址。`default dev <接口>`、`blackhole`、`unreachable` 或 `nexthop` 等非 `via` 形式不会被当作网关。
- 校验提取结果必须是合法 IPv4 地址（四段十进制 0–255，无前导零或多余字符）后才调用 `ping`。
- 路由查询失败时保留失败状态，输出 `default route lookup failed`，即使已经读到部分路由也不执行 `ping`。
- 没有符合上述格式的路由或提取结果不是合法 IPv4 地址时，向 stderr 输出 `Error: no IPv4 default gateway found` 并以状态 1 退出，不调用 `ping`。
- `ping` 失败时保留 `ping` 的退出状态。
- `PING_COUNT` 未设置或为空时默认为 `4`；设置非空值时必须是无前导零的正整数（如 `1`、`2`、`4`），否则在查询路由和执行 `ping` 前向 stderr 输出 `Error: invalid PING_COUNT:` 与用法并以状态 2 退出。
- `-h`/`--help` 输出用法并以状态 0 退出（不受 `PING_COUNT` 影响）；只接受无参数或单个 `-h`/`--help`，显式空参数、多余参数或其他未知参数以状态 2 退出，且不调用 `ping`。
- 第一条匹配路由的网关不是合法 IPv4 地址时，按输出顺序继续检查后续 `default via` 与 `default nhid <数字 ID> via` 路由，选用其中第一个合法 IPv4 网关；全部都不是合法 IPv4 地址时才按上一条报错退出。
