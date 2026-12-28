# 参考文档校验

修改内核开发指南后，在 `src/os-skills/devops/kernel-dev/` 目录运行校验脚本。
脚本按文件名检查 `docs/` 下的三份指南，只读取文本，不执行文档中的命令。

```bash
python3 -B scripts/validate-docs.py
```

| 文档 | 检查内容 |
| --- | --- |
| [troubleshooting.md](../docs/troubleshooting.md) | Secure Boot 验证命令 |
| [module-signing.md](../docs/module-signing.md) | MOK 菜单项和签名工具路径 |
| [build-performance.md](../docs/build-performance.md) | ccache 清理命令、distcc 目录和编译器参数 |

成功时标准输出为 `kernel-dev docs commands OK`，退出码为 `0`。
失败时脚本将诊断逐行写入标准错误，退出码为 `1`。
如果首行以 `docs directory:` 开头，请先检查目录类型和访问权限。
各类错误的处理方法见[校验规则与诊断](docs-validation-contract.md)。
