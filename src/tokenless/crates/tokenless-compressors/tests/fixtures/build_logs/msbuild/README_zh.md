# MSBuild 控制台抓包

[English](README.md)

这组日志采集于 Windows x64 的 .NET Framework MSBuild 4.8.9037.0。临时 C# 项目会产生 22 条弃用告警，失败用例另有 8 个未定义的名称。两类项目各使用普通控制台日志和启用汇总的简洁日志构建。退出码与 SHA-256 校验值记在 [provenance.json](provenance.json)。

抓包里的临时项目和编译器路径已脱敏。提交的 UTF-8 文件使用 LF，以便在不同系统间保持校验值一致。BuildLog 集成测试核对压缩输出并逐字节展开，同时用 CRLF 和关闭恢复通道的条件重放。

可在 Windows 的 Tokenless 目录运行下方脚本重新采集。时间戳与耗时随本次构建变化。

```powershell
python tests/capture_msbuild.py --msbuild "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\MSBuild.exe" --output .\msbuild-captures
```
