# Go test output fixtures

`encoding_json.txt` and `archive_zip.txt` are stdout from standard-library
tests on Debian Linux under WSL with Go 1.27.5 for linux/amd64.
`serial_failure.txt` is stdout from a local Go test module that runs 24
passing decimal-encoding tests and one assertion that deliberately fails.
All three stderr streams were empty.

| Fixture | Command | Exit code |
| --- | --- | ---: |
| `encoding_json.txt` | `go test -v -count=1 encoding/json` | 0 |
| `archive_zip.txt` | `go test -v -count=1 -skip '^TestZip64' archive/zip` | 0 |
| `serial_failure.txt` | `ANOLISA_GO_FIXTURE_FAILURE=1 go test -v -count=1 .` | 1 |

The archive run skips the large Zip64 test to keep the capture bounded.
`provenance.json` records the exact commands, toolchain and SHA-256 digests
of the unmodified captures. Durations can vary when these tests are rerun.
The `.expected.txt` files pin the layout for the committed inputs.

Run `cargo test -p tokenless-compressors --test go_verbose` to check the
committed fixtures and reproduce the independent round-trip assertions.
The Hook parity suite also uses `serial_failure.txt` to exercise shell metadata
preservation and the existing tool-output replacement slots.
