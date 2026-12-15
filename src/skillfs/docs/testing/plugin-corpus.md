# Check SkillFS against public Agent Plugins

[中文版](plugin-corpus_zh.md)

Use this test to compare a SkillFS build with pinned Agent Plugins 1.0.0
packages. It reads package files without starting their MCP servers.

## Run the test

Use Linux, Python 3.11 or later, GNU tar, and a SkillFS build with package
support. Run these commands from `src/skillfs`. Set `SKILLFS_BIN` to select
a different binary. The default is `target/debug/skillfs`.

1. Build SkillFS. Check the test runner with the local `reports` fixture.

   ```sh
   cargo build --locked -p skillfs
   python3 tests/plugin/test_corpus.py
   ```

2. Use curl to download missing archives from GitHub. Use a private cache
   directory. Allow 1 GiB for the cache and temporary files.

   ```sh
   cache="$HOME/.cache/skillfs/plugin-corpus"
   python3 tests/plugin/corpus.py --cache "$cache" --fetch
   ```

   The runner checks each archive and package tree. It compares
   `skillfs validate --package` results with the [lock file](../../tests/plugin/corpus.lock.toml).
   Each `PASS` line gives the package, revision, and component counts.
   Omit `--fetch` to use only cached files.

3. To test the mounted views, make sure FUSE 3, `/dev/fuse`, and
   `fusermount3` are available. Run the offline test with `--mount`.

   ```sh
   python3 tests/plugin/corpus.py --cache "$cache" --mount
   ```

   The test checks the manifest, README, and active MCP configuration bytes.
   It compares each projected Skill with its package view and checks the
   package ID, source, and version in `skillfs explain`. The test unmounts
   each package before it starts the next one.

Both runs must finish with `Passed 24 packages, 386 Skills, 15 MCP servers.`
These counts include the conformance fixtures. For a local tool call, use
the [Hermes test](plugin-consumers.md).

## Check a difference

The lock includes 20 public snapshots with portable components. Nine have
only Skills, three have only MCP servers, and eight have both. Two other
public snapshots have no valid portable components. Two conformance
fixtures test failure isolation. Keep both the source and published
revisions of `github/awesome-copilot`. They expose different components.

Each `FAIL` line identifies the package and the reason. The runner checks
the remaining packages, reports the failure and pass counts, and exits
with status 1 if any package fails.

If an archive is missing or fails verification, the runner marks all its
packages as failed and continues with the next archive. Check the pinned
revision and SHA-256 before you replace a cached archive. The tree ID
refers to the exported directory, which can differ from the repository tree.

For a validation difference, compare the reported Skill names, server
names and transports, and diagnostics with the lock. Each diagnostic
records its severity, path, and JSON pointer. An omitted list is empty.
Review each difference before you update an expected result.
