# pytest 原生详细日志

[English](README.md)

通过用例包含 48 条参数化结果。混合用例另有失败、跳过、预期失败和意外通过。
两份日志均在 Windows 上运行 pytest 生成。[采集记录](provenance.json) 包含命令参数、
运行器版本、退出码及 SHA-256。

采集脚本会移除本机工作目录与解释器路径，输出采用 UTF-8 和 LF。
BuildLog 集成测试也会使用 CRLF 重放抓包。耗时为采集当次的测量值。

```powershell
python tests/capture_pytest_verbose.py --output .\pytest-captures
```
