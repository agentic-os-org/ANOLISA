# Go 测试输出样本

`encoding_json.txt` 和 `archive_zip.txt` 是 Debian WSL 环境中使用
linux/amd64 Go 1.27.5 运行标准库测试得到的标准输出。`serial_failure.txt`
来自本地 Go 测试模块，包含 24 个通过的十进制编码用例和一个故意失败的断言。
三个命令的标准错误输出均为空。

| 样本 | 命令 | 退出码 |
| --- | --- | ---: |
| `encoding_json.txt` | `go test -v -count=1 encoding/json` | 0 |
| `archive_zip.txt` | `go test -v -count=1 -skip '^TestZip64' archive/zip` | 0 |
| `serial_failure.txt` | `ANOLISA_GO_FIXTURE_FAILURE=1 go test -v -count=1 .` | 1 |

归档测试跳过了占用资源较多的 Zip64 用例。`provenance.json` 记录准确的命令、
工具链和原始抓包的 SHA-256。重跑时测试耗时可能不同，`.expected.txt` 固定了已提交输入
对应的压缩布局。

`cargo test -p tokenless-compressors --test go_verbose` 会核对抓包和独立解码结果。
Hook 一致性测试还使用 `serial_failure.txt` 验证外壳元数据和现有工具输出替换字段。
