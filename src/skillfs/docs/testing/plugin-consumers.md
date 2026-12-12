# Test a mounted plugin with Hermes

Run this opt-in Linux check from `src/skillfs` on a build with
`[[packages]]` support. It needs Python 3.11+, a working FUSE 3 setup
(including `fusermount3` and `/dev/fuse`) and a filesystem that permits
execution. Use a disposable Hermes checkout and the pinned project's
`uv.lock`. Only dependency preparation needs network access.

```sh
cargo build --locked -p skillfs
work=$(mktemp -d)
git clone https://github.com/NousResearch/hermes-agent.git "$work/hermes"
git -C "$work/hermes" checkout --detach 9514d354ca47267c4c2c08dc639dd8f9331abc5d
uv sync --project "$work/hermes" --frozen --no-dev --extra mcp
export PATH="$work/hermes/.venv/bin:$PATH"
python3 tests/plugin/plugin_test.py
```

The test uses `target/debug/skillfs` by default. Set `SKILLFS_BIN` to
test another build. A temporary Hermes 0.21.0 profile links directly to
the mounted `reports` package. A loopback model requests one `lookup`
call through `hermes chat --oneshot`. No API keys are needed.

Expect `Hermes read the mounted report and called lookup.` The test checks
Skill discovery, an invalid server diagnostic, an unavailable sibling,
the stdio messages, package paths and external plugin data. It unmounts
the view and removes the profile on exit. The checkout in `$work` can
be reused for later runs.

## Compare shell and native calls

Use a SkillFS build with both package mounts and `skillfs tools`. In the
same shell as above, prepare the optional Linux mcpfs backend once. Its
build requires a current stable Rust toolchain, a C compiler, pkg-config
and OpenSSL development headers. The generated tool scripts use Bash.

```sh
git clone https://github.com/openai/mcpfs.git "$work/mcpfs"
git -C "$work/mcpfs" checkout --detach 48b359f59fb58b7d679594d42dadaa205fd2e62c
cargo +stable build --locked --manifest-path "$work/mcpfs/Cargo.toml" -p mcpfs-fusefs
export PATH="$work/mcpfs/target/debug:$PATH"
python3 tests/plugin/plugin_test.py --with-tools
```

The offline check runs Hermes first, then starts the selected server
through mcpfs from the same package mount. It compares the Skill contents,
tool name, arguments, paths and results, allowing separate data directories.
Expect `Shell and Hermes results match.` A failed sibling must leave the
healthy mount usable. Inspecting `--help` must make zero tool calls.
