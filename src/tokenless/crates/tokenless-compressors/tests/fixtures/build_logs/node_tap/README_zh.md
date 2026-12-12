# Node TAP 原生抓包

[English](README.md)

通过用例采集于 Windows x64 的 Node.js 20.20.2，包含仅记录耗时的旧式通过记录。
混合用例采集于 Node.js 24.13.0，包含实际断言失败、跳过、TODO、嵌套测试，以及
带类型字段的通过记录。

日志由相邻的 JavaScript 样本通过 `node --test --test-reporter=tap` 生成。
[采集记录](provenance.json) 包含实际退出码与 SHA-256 校验值。
采集路径已替换为样本路径。UTF-8 文件以 LF 保存，集成测试也会重放 CRLF
和带宿主命令回显的日志。
