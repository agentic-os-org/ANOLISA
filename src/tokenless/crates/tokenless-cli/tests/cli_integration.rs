use std::process::Command;

use tokenless_ccr::{SqliteStore, StashStore, extract_hash};
use tokenless_runtime::{CompressOptions, MIN_TOON_CHARS, compress_response_with_store};
use tokenless_stats::{
    CompressionMode, OperationType, StatsRecord, StatsRecorder, estimate_tokens,
    estimate_tokens_from_bytes, get_home_dir,
};

fn tokenless_bin() -> Command {
    Command::new(env!("CARGO_BIN_EXE_tokenless"))
}

struct TempStatsDb {
    dir: std::path::PathBuf,
    path: std::path::PathBuf,
    record_id: i64,
}

impl TempStatsDb {
    fn new() -> Option<Self> {
        let home = get_home_dir();
        if home.is_empty() {
            return None;
        }
        let unique = format!(
            ".tokenless-cli-integration-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .ok()?
                .as_nanos()
        );
        let dir = std::path::PathBuf::from(home).join(unique);
        std::fs::create_dir_all(&dir).ok()?;
        let path = dir.join("stats.db");
        let recorder = StatsRecorder::new(&path).ok()?;
        let record_id = recorder
            .record(
                &StatsRecord::new(
                    OperationType::CompressResponse,
                    "integration-agent".to_string(),
                    17,
                    10,
                    9,
                    5,
                )
                .with_session_id("integration-session")
                .with_tool_use_id("integration-tool")
                .with_text("keep\nremove\n".to_string(), "keep\n".to_string()),
            )
            .ok()?;
        Some(Self {
            dir,
            path,
            record_id,
        })
    }

    fn command(&self) -> Command {
        let mut command = tokenless_bin();
        command.env("TOKENLESS_STATS_DB", &self.path);
        command
    }
}

impl Drop for TempStatsDb {
    fn drop(&mut self) {
        std::fs::remove_dir_all(&self.dir).ok();
    }
}

struct TempDataDir {
    _temp_dir: tempfile::TempDir,
    root: std::path::PathBuf,
    data_dir: std::path::PathBuf,
}

impl TempDataDir {
    /// Use system-wide temporary storage so rejection tests also run when the
    /// default temporary directory is inside the trusted user profile.
    fn new_external() -> Option<Self> {
        #[cfg(windows)]
        let base = std::path::PathBuf::from(std::env::var_os("SystemRoot")?).join("Temp");
        #[cfg(unix)]
        let base = std::path::PathBuf::from("/tmp");
        let temp_dir = tempfile::Builder::new()
            .prefix("tokenless-external-data-dir-")
            .tempdir_in(&base)
            .inspect_err(|error| {
                eprintln!(
                    "external-root fixture unavailable at {}: {error}",
                    base.display()
                )
            })
            .ok()?;
        let root = temp_dir.path().canonicalize().ok()?;
        let home = get_home_dir();
        if !home.is_empty() && root.starts_with(std::path::Path::new(&home).canonicalize().ok()?) {
            eprintln!(
                "external-root fixture is inside the trusted home: {}",
                root.display()
            );
            return None;
        }
        let data_dir = root.join("databases");
        Some(Self {
            _temp_dir: temp_dir,
            root,
            data_dir,
        })
    }

    fn new() -> Option<Self> {
        let temp_dir = tempfile::Builder::new()
            .prefix("tokenless-data-dir-integration-")
            .tempdir()
            .ok()?;
        let root = temp_dir.path().to_path_buf();
        let data_dir = root.join("databases");
        Some(Self {
            _temp_dir: temp_dir,
            root,
            data_dir,
        })
    }

    fn command(&self) -> Command {
        let mut command = tokenless_bin();
        self.configure(&mut command);
        command
    }

    /// Apply this fixture's database isolation to a `Command` the caller
    /// builds itself — the unwritable-stderr tests need to set stdio and
    /// cannot go through [`TempDataDir::command`].
    fn configure<'a>(&self, command: &'a mut Command) -> &'a mut Command {
        command
            .env("TOKENLESS_DATA_DIR", &self.data_dir)
            .env_remove("TOKENLESS_STATS_DB")
            .env_remove("TOKENLESS_STASH_DB")
    }
}

#[test]
fn data_dir_env_routes_stats_and_stash_databases() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };

    let stats_output = fixture
        .command()
        .args(["stats", "summary"])
        .output()
        .unwrap();
    assert!(
        stats_output.status.success(),
        "stats command failed: {}",
        String::from_utf8_lossy(&stats_output.stderr)
    );
    assert!(!String::from_utf8_lossy(&stats_output.stderr).contains("ignoring TOKENLESS_DATA_DIR"));
    assert!(fixture.data_dir.join("stats.db").is_file());
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            fixture.data_dir.metadata().unwrap().permissions().mode() & 0o777,
            0o700
        );
    }

    let stash_db = fixture.data_dir.join("stash.db");
    let missing_output = fixture
        .command()
        .args(["retrieve", "abcdef0123456789abcdef01"])
        .output()
        .unwrap();
    assert_eq!(missing_output.status.code(), Some(1));
    let error = String::from_utf8_lossy(&missing_output.stderr);
    assert!(error.contains("stash database not found at"), "{error}");
    assert!(error.contains(&*stash_db.to_string_lossy()), "{error}");
    assert!(!stash_db.exists());

    let payload = "payload from the data directory";
    let store = SqliteStore::new(&stash_db).unwrap();
    let hash = store.stash(payload).unwrap().key;
    drop(store);
    let output = fixture
        .command()
        .args(["retrieve", &hash])
        .output()
        .unwrap();
    assert!(output.status.success(), "{output:?}");
    assert_eq!(output.stdout.as_slice(), payload.as_bytes());
}

#[test]
fn stats_db_env_takes_precedence_over_data_dir() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    let explicit_dir = fixture.data_dir.join("explicit");
    std::fs::create_dir_all(&explicit_dir).unwrap();
    let explicit_db = explicit_dir.join("stats.db");

    let output = fixture
        .command()
        .env("TOKENLESS_STATS_DB", &explicit_db)
        .args(["stats", "summary"])
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "stats command failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(explicit_db.is_file());
    assert!(!fixture.data_dir.join("stats.db").exists());
}

#[test]
fn stash_db_env_takes_precedence_over_data_dir() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    let explicit_dir = fixture.data_dir.join("explicit");
    std::fs::create_dir_all(&explicit_dir).unwrap();
    let explicit_db = explicit_dir.join("stash.db");
    let payload = "payload from the explicit stash";
    let store = SqliteStore::new(&explicit_db).unwrap();
    let hash = store.stash(payload).unwrap().key;
    drop(store);

    let output = fixture
        .command()
        .env("TOKENLESS_STASH_DB", &explicit_db)
        .args(["retrieve", &hash])
        .output()
        .unwrap();
    assert!(output.status.success(), "{output:?}");
    assert_eq!(output.stdout.as_slice(), payload.as_bytes());
    assert!(!fixture.data_dir.join("stash.db").exists());
}

#[test]
fn invalid_explicit_data_dir_does_not_fall_back_to_home() {
    let output = tokenless_bin()
        .env("TOKENLESS_DATA_DIR", "relative/data")
        .env_remove("TOKENLESS_STATS_DB")
        .args(["stats", "summary"])
        .output()
        .unwrap();

    assert!(!output.status.success());
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(stderr.contains("path 'relative/data' is not absolute"));
}

#[test]
fn invalid_explicit_data_dir_does_not_block_stats_status() {
    let output = tokenless_bin()
        .env("TOKENLESS_DATA_DIR", "relative/data")
        .env_remove("TOKENLESS_STATS_DB")
        .args(["stats", "status"])
        .output()
        .unwrap();

    assert!(output.status.success());
    assert!(String::from_utf8_lossy(&output.stdout).contains("Stats recording:"));
    assert!(output.stderr.is_empty());
}

#[test]
fn valid_stats_db_override_wins_over_invalid_data_dir() {
    let fixture = match TempStatsDb::new() {
        Some(fixture) => fixture,
        None => return,
    };
    let output = fixture
        .command()
        .env("TOKENLESS_DATA_DIR", "relative/data")
        .args(["stats", "summary"])
        .output()
        .unwrap();

    assert!(output.status.success());
    assert!(fixture.path.is_file());
}

#[test]
fn stats_db_override_cannot_escape_selected_data_dir() {
    let fixture = match TempDataDir::new_external() {
        Some(fixture) => fixture,
        None => return,
    };
    let outside_db = fixture.root.join("outside-stats.db");
    let output = fixture
        .command()
        .env("TOKENLESS_STATS_DB", &outside_db)
        .args(["stats", "summary"])
        .output()
        .unwrap();

    assert!(output.status.success());
    assert!(!outside_db.exists());
    assert!(fixture.data_dir.join("stats.db").is_file());
    assert!(String::from_utf8_lossy(&output.stderr).contains("ignoring TOKENLESS_STATS_DB"));
}

#[test]
fn stats_db_override_allows_trusted_home_outside_selected_data_dir() {
    let Some(fixture) = TempStatsDb::new() else {
        return;
    };
    let data = tempfile::tempdir().unwrap();
    let outside_db = fixture.dir.join("home-stats.db");
    let output = tokenless_bin()
        .env("TOKENLESS_DATA_DIR", data.path())
        .env("TOKENLESS_STATS_DB", &outside_db)
        .args(["stats", "summary"])
        .output()
        .unwrap();

    assert!(output.status.success());
    assert!(outside_db.is_file());
    assert!(!data.path().join("stats.db").exists());
    assert!(!String::from_utf8_lossy(&output.stderr).contains("ignoring TOKENLESS_STATS_DB"));
}

#[test]
fn compress_schema_from_stdin() {
    let schema = r#"{"function":{"name":"test","description":"A test function","parameters":{"type":"object","properties":{"x":{"type":"string","title":"Remove Me","examples":["ex1"]}}}}}"#;
    let output = tokenless_bin()
        .args(["compress-schema"])
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child.stdin.take().unwrap().write_all(schema.as_bytes())?;
            child.wait_with_output()
        })
        .unwrap();
    assert!(output.status.success(), "compress-schema should succeed");
    let result: serde_json::Value =
        serde_json::from_slice(&output.stdout).expect("output should be valid JSON");
    assert!(result["function"]["name"].is_string());
}

#[test]
fn compress_schema_from_file() {
    let dir = tempfile::tempdir().unwrap();
    let f = dir.path().join("schema.json");
    std::fs::write(
        &f,
        r#"{"function":{"name":"f","description":"desc","parameters":{"type":"object","properties":{}}}}"#,
    )
    .unwrap();
    let output = tokenless_bin()
        .args(["compress-schema", "--file", f.to_str().unwrap()])
        .output()
        .unwrap();
    assert!(output.status.success());
    let result: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(result["function"]["name"], "f");
}

/// Run a tokenless subcommand with `input` on stdin and capture its output.
/// Stats and SLS stay off so the assertions see only the emitted payload.
fn run_stdin_command(
    fixture: &TempDataDir,
    compression_enabled: &str,
    args: &[&str],
    input: &str,
) -> std::process::Output {
    fixture
        .command()
        .env("TOKENLESS_COMPRESSION_ENABLED", compression_enabled)
        .env("TOKENLESS_STATS_ENABLED", "0")
        .env("TOKENLESS_SLS_ENABLED", "0")
        .args(args)
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child.stdin.take().unwrap().write_all(input.as_bytes())?;
            child.wait_with_output()
        })
        .unwrap()
}

/// `compress-schema` shares the byte-exact stdout contract of `compress-toon`
/// and `retrieve`: the payload is emitted verbatim, so a passthrough run
/// reproduces the input byte-for-byte (no LF appended, none doubled) and an
/// encoded run emits exactly the candidate the stats recorder measures.
#[test]
fn compress_schema_stdout_is_byte_exact() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    let schema = r#"{"function":{"name":"test","description":"A test function","parameters":{"type":"object","properties":{"x":{"type":"string","title":"Remove Me","examples":["ex1"]}}}}}"#;

    // Dry-run passthrough emits the input unchanged; the trailing-LF variant
    // catches a doubled newline just as the bare variant catches an added one.
    for payload in [schema.to_string(), format!("{schema}\n")] {
        let output = run_stdin_command(&fixture, "0", &["compress-schema", "--no-stash"], &payload);
        assert!(
            output.status.success(),
            "compress-schema failed: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert_eq!(
            output.stdout,
            payload.as_bytes(),
            "dry-run compress-schema must reproduce the input byte-for-byte"
        );
    }

    // With compression on, stdout is exactly the emitted candidate: compact
    // JSON from the schema compressor, with no LF appended.
    let long_desc = "Run a shell command in the workspace. ".repeat(20);
    let schema = format!(
        r#"{{"function":{{"name":"test","description":"{long_desc}","parameters":{{"type":"object","properties":{{"x":{{"type":"string","title":"Remove Me","examples":["ex1"]}}}}}}}}}}"#
    );
    let output = run_stdin_command(&fixture, "1", &["compress-schema", "--no-stash"], &schema);
    assert!(
        output.status.success(),
        "compress-schema failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let value: serde_json::Value = serde_json::from_str(&schema).unwrap();
    let expected =
        serde_json::to_string(&tokenless_schema::SchemaCompressor::new().compress(&value)).unwrap();
    assert_ne!(
        expected, schema,
        "fixture must compress, otherwise the run is a passthrough"
    );
    assert_eq!(
        String::from_utf8(output.stdout).unwrap(),
        expected,
        "compress-schema stdout must equal the emitted candidate byte-for-byte"
    );
}

fn schema_with_numeric_constraint(number: &str) -> String {
    let description =
        serde_json::to_string(&"Numeric schema parameter contract details. ".repeat(40)).unwrap();
    let numeric_text = serde_json::to_string(
        r#"Literal "1e-400", 18446744073709551617 and 1.234567890123456789 after \\ escaped text"#,
    )
    .unwrap();
    format!(
        r#"{{"function":{{"name":"numeric_schema","description":{description},"parameters":{{"type":"object","properties":{{"amount":{{"type":"number","minimum":{number}}},"label":{{"type":"string","enum":[{numeric_text}]}}}}}}}}}}"#
    )
}

#[test]
fn compress_schema_inexact_numbers_pass_through_without_state_or_stats() {
    for number in ["18446744073709551617", "1.234567890123456789", "1e-400"] {
        let input = schema_with_numeric_constraint(number);
        for compression_enabled in ["1", "0"] {
            for no_stash in [false, true] {
                let fixture = TempDataDir::new().expect("create isolated data directory");
                let mut command = fixture.command();
                command
                    .env("TOKENLESS_COMPRESSION_ENABLED", compression_enabled)
                    .env("TOKENLESS_STATS_ENABLED", "1")
                    .env("TOKENLESS_SLS_ENABLED", "0");
                let args: &[&str] = if no_stash {
                    &["compress-schema", "--no-stash"]
                } else {
                    &["compress-schema"]
                };
                let output = spawn_with_stdin(&mut command, args, &input);
                assert!(
                    output.status.success(),
                    "number={number}, compression={compression_enabled}, no_stash={no_stash}: {}",
                    String::from_utf8_lossy(&output.stderr)
                );
                assert_eq!(
                    output.stdout,
                    input.as_bytes(),
                    "number={number}, compression={compression_enabled}, no_stash={no_stash}"
                );
                assert!(
                    !fixture.data_dir.join("stash.db").exists(),
                    "an inexact schema must not open the stash"
                );
                assert!(
                    !fixture.data_dir.join("stats.db").exists(),
                    "an inexact schema must not record actual or predicted savings"
                );
            }
        }
    }
}

#[test]
fn compress_schema_inexact_batch_only_compacts_formatting_without_stash() {
    let first = schema_with_numeric_constraint("1.25");
    let second = schema_with_numeric_constraint("1e-400");
    let input = format!("[\n    {first},\n    {second}\n]\n");
    let compact = format!("[{first},{second}]");
    assert!(estimate_tokens(&compact) < estimate_tokens(&input));
    for compression_enabled in ["1", "0"] {
        for no_stash in [false, true] {
            let fixture = TempDataDir::new().expect("create isolated data directory");
            let mut command = fixture.command();
            command
                .env("TOKENLESS_COMPRESSION_ENABLED", compression_enabled)
                .env("TOKENLESS_STATS_ENABLED", "1")
                .env("TOKENLESS_SLS_ENABLED", "0")
                .args([
                    "compress-schema",
                    "--batch",
                    "--session-id",
                    "schema-numeric-formatting",
                ]);
            if no_stash {
                command.arg("--no-stash");
            }
            let output = spawn_with_stdin(&mut command, &[], &input);
            assert!(
                output.status.success(),
                "compression={compression_enabled}, no_stash={no_stash}: {}",
                String::from_utf8_lossy(&output.stderr)
            );
            let expected = if compression_enabled == "1" {
                &compact
            } else {
                &input
            };
            assert_eq!(output.stdout, expected.as_bytes());
            assert!(!fixture.data_dir.join("stash.db").exists());
            let stats = fixture.data_dir.join("stats.db");
            assert!(stats.is_file());
            let records = StatsRecorder::new(stats)
                .unwrap()
                .records_by_session("schema-numeric-formatting", None)
                .unwrap();
            assert_eq!(records.len(), 1);
            assert_eq!(records[0].before_text.as_deref(), Some(input.as_str()));
            assert_eq!(records[0].after_text.as_deref(), Some(compact.as_str()));
            assert_eq!(records[0].after_tokens, estimate_tokens(&compact));
            assert_eq!(
                records[0].mode,
                if compression_enabled == "1" {
                    CompressionMode::Active
                } else {
                    CompressionMode::DryRun
                }
            );
        }
    }
}

#[test]
fn compress_schema_validates_json_and_batch_shape_before_numeric_passthrough() {
    let input = schema_with_numeric_constraint("1e-400");
    for (payload, code, message) in [
        (input.clone(), 1, "Expected a JSON array for --batch mode"),
        (format!("{input} trailing"), 2, "JSON parse error"),
    ] {
        let fixture = TempDataDir::new().expect("create isolated data directory");
        let output = run_stdin_command(&fixture, "1", &["compress-schema", "--batch"], &payload);
        assert_eq!(output.status.code(), Some(code));
        assert!(output.stdout.is_empty());
        assert!(
            String::from_utf8_lossy(&output.stderr).contains(message),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert!(!fixture.data_dir.join("stash.db").exists());
    }
}

#[test]
fn compress_schema_exact_numbers_and_quoted_numeric_text_still_compress() {
    for number in [
        "1.25",
        "1.2500",
        "18446744073709551615",
        "-9223372036854775808",
    ] {
        let fixture = TempDataDir::new().expect("create isolated data directory");
        let input = schema_with_numeric_constraint(number);
        let original: serde_json::Value = serde_json::from_str(&input).unwrap();
        let output = run_stdin_command(&fixture, "1", &["compress-schema"], &input);
        assert!(
            output.status.success(),
            "number={number}: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert!(output.stdout.len() < input.len(), "number={number}");
        let compressed: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(
            compressed["function"]["parameters"], original["function"]["parameters"],
            "number={number}"
        );
        let description = compressed["function"]["description"].as_str().unwrap();
        let hash = extract_hash(description).expect("compressed description has a recovery marker");
        let stash = fixture.data_dir.join("stash.db");
        assert!(stash.is_file());
        let store = SqliteStore::new(stash).unwrap();
        assert_eq!(
            store.retrieve(hash).unwrap().as_deref(),
            original["function"]["description"].as_str(),
            "number={number}"
        );
    }
}

#[test]
fn compress_schema_batch_mode() {
    let schemas = r#"[{"function":{"name":"a","parameters":{"type":"object","properties":{}}}},{"function":{"name":"b","parameters":{"type":"object","properties":{}}}}]"#;
    let output = tokenless_bin()
        .args(["compress-schema", "--batch"])
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child.stdin.take().unwrap().write_all(schemas.as_bytes())?;
            child.wait_with_output()
        })
        .unwrap();
    assert!(output.status.success());
    let result: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert!(result.is_array());
}

#[test]
fn compress_schema_batch_respects_description_limits_with_and_without_stash() {
    let fixture = TempDataDir::new().expect("create isolated data directory");
    let schemas: Vec<_> = [(175, 79), (176, 80), (256, 160), (3000, 1000)]
        .into_iter()
        .map(|(func_len, param_len)| {
            serde_json::json!({
                "function": {
                    "name": format!("lookup_{func_len}"),
                    "description": "A".repeat(func_len),
                    "parameters": {
                        "type": "object",
                        "properties": {"query": {"type": "string", "description": "B".repeat(param_len)}}
                    }
                }
            })
        })
        .collect();
    let input = serde_json::to_string(&schemas).unwrap();
    let compress = |args: &[&str]| -> Vec<serde_json::Value> {
        let output = run_stdin_command(&fixture, "1", args, &input);
        assert!(
            output.status.success(),
            "{args:?}: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        serde_json::from_slice(&output.stdout).unwrap()
    };

    let stash_db = fixture.data_dir.join("stash.db");
    let without_stash = compress(&["compress-schema", "--batch", "--no-stash"]);
    assert!(!stash_db.exists());
    let with_stash = compress(&["compress-schema", "--batch"]);
    for output in [&without_stash, &with_stash] {
        assert_eq!(output.len(), schemas.len());
        assert_eq!(output[..3], schemas[..3]);
    }

    let store = SqliteStore::new(stash_db).unwrap();
    assert_eq!(store.len(), 2);
    for (path, limit) in [
        ("/function/description", 256),
        ("/function/parameters/properties/query/description", 160),
    ] {
        let lossy = without_stash[3].pointer(path).unwrap().as_str().unwrap();
        assert!(lossy.chars().count() <= limit, "{path}");
        assert!(extract_hash(lossy).is_none(), "{path}");

        let reversible = with_stash[3].pointer(path).unwrap().as_str().unwrap();
        assert!(reversible.chars().count() <= limit, "{path}");
        let hash = extract_hash(reversible).expect("expected shell recovery instruction");
        assert_eq!(
            store.retrieve(hash).unwrap().as_deref(),
            schemas[3].pointer(path).and_then(serde_json::Value::as_str),
            "{path}"
        );
    }
}

#[test]
fn compress_schema_batch_gemini_function_declarations() {
    // copilot-shell BeforeModel hooks pass Gemini SDK tool entries
    // ({"functionDeclarations": [...]}). The batch path must compress the
    // nested declarations and keep the wrapper shape so the host can apply
    // the rewritten array unchanged.
    let long_desc = "Run a shell command in the workspace. ".repeat(20);
    let schemas = serde_json::json!([
        {
            "functionDeclarations": [
                {
                    "name": "shell",
                    "description": long_desc,
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string", "description": long_desc}
                        }
                    }
                }
            ]
        }
    ]);
    let input = serde_json::to_string(&schemas).unwrap();
    let output = tokenless_bin()
        .args(["compress-schema", "--batch"])
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child.stdin.take().unwrap().write_all(input.as_bytes())?;
            child.wait_with_output()
        })
        .unwrap();
    assert!(output.status.success(), "compress-schema should succeed");
    let result: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    let decls = &result[0]["functionDeclarations"];
    assert_eq!(decls[0]["name"], "shell");
    // Limits are char counts, not byte lengths (the stash marker carries a
    // multibyte ellipsis).
    assert!(decls[0]["description"].as_str().unwrap().chars().count() <= 256);
    let param_desc = decls[0]["parameters"]["properties"]["command"]["description"]
        .as_str()
        .unwrap();
    assert!(param_desc.chars().count() <= 160);
    assert!(
        output.stdout.len() < input.len(),
        "compressed output must be smaller than the input"
    );
}

#[test]
fn compress_schema_tools_request_container() {
    let input = serde_json::to_string_pretty(&serde_json::json!({
        "model": "example-model",
        "tools": [{
            "type": "function",
            "function": {
                "name": "lookup",
                "description": "A".repeat(2000),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "B".repeat(1000)
                        }
                    }
                }
            }
        }]
    }))
    .unwrap();
    let output = tokenless_bin()
        .env("TOKENLESS_COMPRESSION_ENABLED", "1")
        .env("TOKENLESS_STATS_ENABLED", "0")
        .args(["compress-schema", "--no-stash"])
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child.stdin.take().unwrap().write_all(input.as_bytes())?;
            child.wait_with_output()
        })
        .unwrap();

    assert!(
        output.status.success(),
        "compress-schema failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let result: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(result["model"], "example-model");
    assert!(
        result["tools"][0]["function"]["description"]
            .as_str()
            .unwrap()
            .chars()
            .count()
            <= 256
    );
    assert!(
        result["tools"][0]["function"]["parameters"]["properties"]["query"]["description"]
            .as_str()
            .unwrap()
            .chars()
            .count()
            <= 160
    );
}

#[test]
fn compress_response_from_stdin() {
    let response =
        r#"{"data":"value","debug":"remove","trace":"remove","empty_field":"","null_field":null}"#;
    let output = tokenless_bin()
        .args(["compress-response"])
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child.stdin.take().unwrap().write_all(response.as_bytes())?;
            child.wait_with_output()
        })
        .unwrap();
    assert!(output.status.success());
    let result: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(
        result,
        serde_json::from_str::<serde_json::Value>(response).unwrap()
    );
}

#[test]
fn compress_response_cli_matches_runtime_library() {
    let response = serde_json::to_string(&serde_json::json!({
        "items": (0..100).collect::<Vec<_>>(),
        "debug": "remove",
        "empty": null,
    }))
    .unwrap();
    let expected = compress_response_with_store(
        &response,
        &CompressOptions {
            truncate_arrays_at: Some(4),
            stash_enabled: false,
            ..CompressOptions::default()
        },
        true,
        None,
    )
    .unwrap();

    let output = tokenless_bin()
        .env("TOKENLESS_COMPRESSION_ENABLED", "1")
        .env("TOKENLESS_STATS_ENABLED", "0")
        .env("TOKENLESS_SLS_ENABLED", "0")
        .args([
            "compress-response",
            "--truncate-arrays-at",
            "4",
            "--no-stash",
        ])
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child.stdin.take().unwrap().write_all(response.as_bytes())?;
            child.wait_with_output()
        })
        .unwrap();

    assert!(output.status.success());
    // Exact equality with the runtime library output: no `trim_end()`, so an
    // appended trailing newline fails the comparison.
    assert_eq!(String::from_utf8(output.stdout).unwrap(), expected.output);
}

/// `compress-response` shares the byte-exact stdout contract of
/// `compress-toon` and `retrieve`: a passthrough run must reproduce the input
/// verbatim, so automation can detect the passthrough by comparing stdout with
/// the input payload. The runs here are dry-run with statistics off, so they
/// assert the emitted bytes only - equality with the recorded `after` text
/// holds in active mode alone (see the CLI reference).
#[test]
fn compress_response_stdout_is_byte_exact() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    let input = r#"{"data":"value","debug":"remove"}"#;
    // The trailing-LF variant catches a doubled newline just as the bare
    // variant catches an added one.
    for payload in [input.to_string(), format!("{input}\n")] {
        let output = run_stdin_command(
            &fixture,
            "0",
            &["compress-response", "--no-stash"],
            &payload,
        );
        assert!(
            output.status.success(),
            "compress-response failed: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert_eq!(
            output.stdout,
            payload.as_bytes(),
            "dry-run compress-response must reproduce the input byte-for-byte"
        );
    }
}

#[test]
fn compress_response_stats_use_unicode_aware_estimates() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    let response = serde_json::to_string(&serde_json::json!({
        "tail": "世界".repeat(300)
    }))
    .unwrap();
    let output = fixture
        .command()
        .env("TOKENLESS_COMPRESSION_ENABLED", "1")
        .env("TOKENLESS_STATS_ENABLED", "1")
        .env("TOKENLESS_SLS_ENABLED", "0")
        .args([
            "compress-response",
            "--truncate-strings-at",
            "120",
            "--no-stash",
            "--agent-id",
            "integration-agent",
            "--session-id",
            "unicode-session",
        ])
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child.stdin.take().unwrap().write_all(response.as_bytes())?;
            child.wait_with_output()
        })
        .unwrap();
    assert!(
        output.status.success(),
        "compress-response failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );

    let compressed = String::from_utf8(output.stdout).unwrap();
    let recorder = StatsRecorder::new(fixture.data_dir.join("stats.db")).unwrap();
    let records = recorder
        .records_by_session("unicode-session", None)
        .unwrap();
    assert_eq!(records.len(), 1);
    assert_eq!(records[0].before_tokens, estimate_tokens(&response));
    // The recorded `after` is measured on exactly the emitted bytes: no
    // compensating trim, so an LF the CLI appended but the recorder did not
    // measure fails here.
    assert_eq!(records[0].after_tokens, estimate_tokens(&compressed));
}

#[test]
fn dry_run_no_savings_keeps_the_no_savings_warning() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    let response = r#"{"value":1}"#;
    let output = fixture
        .command()
        .env("TOKENLESS_COMPRESSION_ENABLED", "0")
        .env("TOKENLESS_STATS_ENABLED", "0")
        .env("TOKENLESS_SLS_ENABLED", "0")
        .args(["compress-response", "--no-stash"])
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child.stdin.take().unwrap().write_all(response.as_bytes())?;
            child.wait_with_output()
        })
        .unwrap();
    assert!(output.status.success());
    assert_eq!(
        output.stdout,
        response.as_bytes(),
        "dry-run passthrough must reproduce the input byte-for-byte"
    );
    let stderr = String::from_utf8(output.stderr).unwrap();
    assert!(stderr.contains("response compression did not reduce size"));
    assert!(stderr.contains("dry-run mode"));
}

#[test]
fn compress_response_from_file() {
    let dir = tempfile::tempdir().unwrap();
    let f = dir.path().join("response.json");
    std::fs::write(&f, r#"{"key":"value","logs":"remove me"}"#).unwrap();
    let output = tokenless_bin()
        .args(["compress-response", "--file", f.to_str().unwrap()])
        .output()
        .unwrap();
    assert!(output.status.success());
    let result: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert!(result.get("key").is_some());
}

#[test]
fn compress_response_array_tail_preserve_max_does_not_abort() {
    // Regression: `--array-tail-preserve` is an unconstrained usize. Even
    // usize::MAX must not overflow the head+tail budget (panic in debug,
    // abort in release); the saturated budget keeps the whole array.
    let huge = usize::MAX.to_string();
    let output = tokenless_bin()
        .args([
            "compress-response",
            "--truncate-arrays-at",
            "1",
            "--array-tail-preserve",
            huge.as_str(),
            "--no-stash",
        ])
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child.stdin.take().unwrap().write_all(b"[1,2,3]\n")?;
            child.wait_with_output()
        })
        .unwrap();
    assert!(
        output.status.success(),
        "CLI aborted on large --array-tail-preserve: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let result: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(result, serde_json::json!([1, 2, 3]));
}

#[test]
fn compress_response_no_stash() {
    let response = r#"{"data":"value","debug":"remove"}"#;
    let output = tokenless_bin()
        .args(["compress-response", "--no-stash"])
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child.stdin.take().unwrap().write_all(response.as_bytes())?;
            child.wait_with_output()
        })
        .unwrap();
    assert!(output.status.success());
}

#[test]
fn no_stash_response_to_toon_roundtrip_is_decodable() {
    // Regression: `--no-stash` is a supported mode, and its plain truncation
    // marker used to lack a TOON quoting trigger, so the pipeline
    // compress-response --no-stash -> compress-toon -> decompress-toon exited
    // 2 at the mid-array marker while both compression commands reported
    // success. The marker now carries the `, not stashed` clause, which
    // forces TOON quoting, so the whole pipeline must round-trip and the
    // paired decoder must accept the TOON output.
    let bad: Vec<String> = (0..60)
        .map(|i| format!("result-{i}-{}", "x".repeat(80)))
        .collect();
    let good: Vec<serde_json::Value> = (0..5)
        .map(|i| serde_json::json!({ "identifier": i, "repeated_field_alpha": "alpha-value" }))
        .collect();
    let payload = serde_json::json!({
        "bad": bad,
        "good": good,
        "tool": "search",
        "status": "ok",
    });

    let run_stage = |args: &[&str], input: &[u8]| -> Vec<u8> {
        let output = tokenless_bin()
            .args(args)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .and_then(|mut child| {
                use std::io::Write;
                child.stdin.take().unwrap().write_all(input)?;
                child.wait_with_output()
            })
            .unwrap();
        assert!(
            output.status.success(),
            "{args:?} failed: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        output.stdout
    };

    let compressed = run_stage(
        &["compress-response", "--no-stash"],
        payload.to_string().as_bytes(),
    );
    let toon = run_stage(&["compress-toon"], &compressed);
    // The TOON candidate must actually be TOON (not a JSON fallback) for the
    // pipeline under test.
    let toon_text = String::from_utf8_lossy(&toon);
    assert!(
        toon_text.contains("more items truncated, not stashed"),
        "plain marker present in the TOON output"
    );
    let decompressed = run_stage(&["decompress-toon"], &toon);
    let decoded: serde_json::Value = serde_json::from_slice(&decompressed).unwrap();
    assert_eq!(decoded["tool"], "search", "root key survives the pipeline");
    assert_eq!(decoded["status"], "ok", "root key survives the pipeline");
    assert_eq!(
        decoded["bad"].as_array().map(Vec::len),
        Some(41),
        "32 head + marker + 8 tail preserved"
    );
    assert_eq!(decoded["good"].as_array().map(Vec::len), Some(5));
}

#[test]
fn stats_list_empty() {
    let output = tokenless_bin().args(["stats", "list"]).output().unwrap();
    // May succeed or fail depending on db state; should not panic
    let _ = output.status;
}

#[test]
fn stats_summary() {
    let output = tokenless_bin().args(["stats", "summary"]).output().unwrap();
    let _ = output.status;
}

#[test]
fn write_only_compression_reclaims_expired_stash_payloads() {
    use std::io::Write;
    use std::process::Stdio;

    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    let stash_db = fixture.data_dir.join("stash.db");
    let compress = |payload: &str| {
        let input = serde_json::json!({ "text": payload }).to_string();
        let mut child = fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .args(["compress-response", "--truncate-strings-at", "120"])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        child
            .stdin
            .take()
            .unwrap()
            .write_all(input.as_bytes())
            .unwrap();
        let output = child.wait_with_output().unwrap();
        assert!(
            output.status.success(),
            "compression failed: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        extract_hash(&String::from_utf8_lossy(&output.stdout))
            .expect("compression must emit a recovery instruction")
            .to_string()
    };

    let old_key = compress(&format!("old session {}", "x".repeat(1024)));
    let conn = rusqlite::Connection::open(&stash_db).unwrap();
    conn.execute("UPDATE stash SET expires_at = 0", []).unwrap();
    drop(conn);

    let current_payload = format!("current session {}", "y".repeat(1024));
    let current_key = compress(&current_payload);

    // A retrieve would purge the old row and conceal this regression. Inspect
    // durable state after two separate compression processes instead.
    let conn = rusqlite::Connection::open(&stash_db).unwrap();
    let rows: usize = conn
        .query_row("SELECT COUNT(*) FROM stash", [], |row| row.get(0))
        .unwrap();
    assert_eq!(
        rows, 1,
        "write-only compression retained the expired payload"
    );
    let (retained_key, retained): (String, String) = conn
        .query_row("SELECT hash, payload FROM stash", [], |row| {
            Ok((row.get(0)?, row.get(1)?))
        })
        .unwrap();
    assert_eq!(retained_key, current_key);
    assert_eq!(retained, current_payload);
    let store = SqliteStore::new(&stash_db).unwrap();
    assert_eq!(store.retrieve(&current_key).unwrap(), Some(current_payload));
    assert_eq!(store.retrieve(&old_key).unwrap(), None);
}

#[test]
fn retrieve_missing_hash() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    std::fs::create_dir_all(&fixture.data_dir).unwrap();
    drop(SqliteStore::new(fixture.data_dir.join("stash.db")).unwrap());
    let output = fixture
        .command()
        .args(["retrieve", "000000000000000000000000"])
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&output.stderr).contains("no stashed payload for hash"));
}

#[test]
fn retrieve_invalid_hash() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    let output = fixture
        .command()
        .args(["retrieve", "not-a-valid-hash"])
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&output.stderr).contains("invalid stash hash"));
    assert!(!fixture.data_dir.exists());
}

#[test]
fn retrieve_stdout_is_byte_exact_without_extra_trailing_newline() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    let stash_db = fixture.data_dir.join("stash.db");
    // Long string forces reversible truncation + stash. The stored payload is
    // this string value (not the whole JSON document) and has no trailing `\n`.
    let stashed_string = format!("HELLO_RETRIEVE_EXACT_{}", "X".repeat(200));
    let original = format!("{{\"s\":\"{stashed_string}\"}}");

    let compressed = fixture
        .command()
        // Force compression on so a caller/home config with
        // TOKENLESS_COMPRESSION_ENABLED=0 (or compression_enabled:false)
        // cannot dry-run this subprocess and skip the stash marker.
        .env("TOKENLESS_COMPRESSION_ENABLED", "1")
        .env("TOKENLESS_STATS_ENABLED", "0")
        .args([
            "compress-response",
            "--truncate-strings-at",
            "120",
            "--stash-db",
        ])
        .arg(&stash_db)
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child.stdin.take().unwrap().write_all(original.as_bytes())?;
            child.wait_with_output()
        })
        .unwrap();
    assert!(
        compressed.status.success(),
        "compress-response failed: {}",
        String::from_utf8_lossy(&compressed.stderr)
    );
    let compressed_text = String::from_utf8_lossy(&compressed.stdout);
    let marker = tokenless_ccr::extract_hash(&compressed_text)
        .expect("compressed output should contain a recovery instruction");

    let retrieved = fixture
        .command()
        .args(["retrieve", marker, "--stash-db"])
        .arg(&stash_db)
        .output()
        .unwrap();
    assert!(
        retrieved.status.success(),
        "retrieve failed: {}",
        String::from_utf8_lossy(&retrieved.stderr)
    );
    assert_eq!(
        retrieved.stdout.as_slice(),
        stashed_string.as_bytes(),
        "retrieve must restore the stashed payload byte-for-byte; \
         an extra trailing newline breaks end-to-end lossless recovery"
    );
}

#[test]
fn retrieve_records_events_and_summary_reports_attribution() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    let content = format!(
        r#"{{"records":[{}]}}"#,
        (0..200)
            .map(|i| format!(r#"{{"id":{i},"name":"row-{i}"}}"#))
            .collect::<Vec<_>>()
            .join(",")
    );
    let mut request: serde_json::Value = serde_json::from_str(&post_tool_request_json(
        &content,
        true,
        "retrieve-attribution",
    ))
    .unwrap();
    request["input"]["tool_name"] = serde_json::json!("Bash");
    request["input"]["content_origin"] = serde_json::json!("command_output");
    let output = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "1")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &request.to_string(),
    );
    assert!(output.status.success());
    let response: serde_json::Value =
        serde_json::from_str(String::from_utf8_lossy(&output.stdout).trim()).unwrap();
    let marker_text = response["result"]["output"].as_str().unwrap();
    let marker = tokenless_ccr::extract_hash(marker_text)
        .expect("array truncation should emit a recovery instruction");

    let hit = fixture
        .command()
        .env("TOKENLESS_STATS_ENABLED", "1")
        .args(["retrieve", marker])
        .output()
        .unwrap();
    assert!(hit.status.success());
    let miss = fixture
        .command()
        .env("TOKENLESS_STATS_ENABLED", "1")
        .args(["retrieve", "000000000000000000000000"])
        .output()
        .unwrap();
    assert!(!miss.status.success());

    let recorder = StatsRecorder::new(fixture.data_dir.join("stats.db")).unwrap();
    let totals = recorder.retrieve_totals().unwrap();
    assert_eq!(totals.hits, 1);
    assert_eq!(totals.misses, 1);
    assert!(totals.retrieved_tokens > 0);

    let summary = fixture
        .command()
        .env("TOKENLESS_STATS_ENABLED", "1")
        .args(["stats", "summary"])
        .output()
        .unwrap();
    assert!(summary.status.success());
    let text = String::from_utf8_lossy(&summary.stdout);
    assert!(text.contains("Attribution:"));
    assert!(text.contains("Retrieves:      1 hits / 1 misses / 0 errors"));
}

#[test]
fn compress_response_no_savings_rolls_back_orphan_stash() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    let stash_db = fixture.data_dir.join("stash.db");
    // Small array + aggressive truncate: marker overhead makes after_tokens
    // >= before_tokens, so CLI falls back to the original input.
    let original = r#"["a","b"]"#;

    let output = fixture
        .command()
        .env("TOKENLESS_COMPRESSION_ENABLED", "1")
        .env("TOKENLESS_STATS_ENABLED", "0")
        .args([
            "compress-response",
            "--truncate-arrays-at",
            "1",
            "--stash-db",
        ])
        .arg(&stash_db)
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child.stdin.take().unwrap().write_all(original.as_bytes())?;
            child.wait_with_output()
        })
        .unwrap();
    assert!(
        output.status.success(),
        "compress-response failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        stderr.contains("did not reduce size"),
        "expected no-savings path, stderr={stderr}"
    );
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(
        !stdout.contains("tokenless:"),
        "no-savings stdout must not expose markers: {stdout}"
    );
    // Discarded markers must not leave orphan rows in stash.db.
    let live = if stash_db.exists() {
        tokenless_ccr::SqliteStore::new(&stash_db)
            .map(|s| s.len())
            .unwrap_or(0)
    } else {
        0
    };
    assert_eq!(
        live,
        0,
        "no-savings discard must roll back stash writes; orphan rows remain in {}",
        stash_db.display()
    );
}

#[test]
fn compress_schema_no_savings_rolls_back_orphan_stash() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    // Description just over the default 256-char cap: truncation + stash
    // marker often yields after_tokens >= before_tokens (1-char savings
    // does not always change the estimate). Pad the function name so the
    // compact JSON length hits that equality.
    let mut hit_no_savings = false;
    for name in ["x", "xx", "xxx", "xxxx"] {
        // Each candidate owns its database so a prior savings-path marker
        // cannot make this candidate's orphan-row assertion fail.
        let stash_db = fixture.data_dir.join(format!("stash-{name}.db"));
        let schema = serde_json::json!({
            "function": {
                "name": name,
                "description": "A".repeat(257),
                "parameters": {"type": "object", "properties": {}}
            }
        });
        let original = serde_json::to_string(&schema).unwrap();
        let output = fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .args(["compress-schema", "--stash-db"])
            .arg(&stash_db)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .and_then(|mut child| {
                use std::io::Write;
                child.stdin.take().unwrap().write_all(original.as_bytes())?;
                child.wait_with_output()
            })
            .unwrap();
        assert!(
            output.status.success(),
            "compress-schema failed: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        let stderr = String::from_utf8_lossy(&output.stderr);
        if !stderr.contains("did not reduce size") {
            continue;
        }
        hit_no_savings = true;
        let stdout = String::from_utf8_lossy(&output.stdout);
        assert!(
            !stdout.contains("tokenless:"),
            "no-savings stdout must not expose markers: {stdout}"
        );
        let live = if stash_db.exists() {
            tokenless_ccr::SqliteStore::new(&stash_db)
                .map(|s| s.len())
                .unwrap_or(0)
        } else {
            0
        };
        assert_eq!(
            live,
            0,
            "no-savings discard must roll back stash writes; orphan rows remain in {}",
            stash_db.display()
        );
        break;
    }
    assert!(
        hit_no_savings,
        "failed to hit compress-schema no-savings path with a just-over-limit description"
    );
}

#[test]
fn no_args_shows_error() {
    let output = tokenless_bin().output().unwrap();
    assert!(!output.status.success());
}

#[test]
fn invalid_json_input() {
    let output = tokenless_bin()
        .args(["compress-schema"])
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child.stdin.take().unwrap().write_all(b"not valid json")?;
            child.wait_with_output()
        })
        .unwrap();
    assert!(!output.status.success());
}

#[test]
fn compress_schema_with_agent_id() {
    let schema = r#"{"function":{"name":"test","parameters":{"type":"object","properties":{}}}}"#;
    let output = tokenless_bin()
        .args(["compress-schema", "--agent-id", "test-agent"])
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child.stdin.take().unwrap().write_all(schema.as_bytes())?;
            child.wait_with_output()
        })
        .unwrap();
    assert!(output.status.success());
}

#[test]
fn compress_response_with_session_and_tool_ids() {
    let response = r#"{"data":"value"}"#;
    let output = tokenless_bin()
        .args([
            "compress-response",
            "--agent-id",
            "test",
            "--session-id",
            "s1",
            "--tool-use-id",
            "t1",
        ])
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child.stdin.take().unwrap().write_all(response.as_bytes())?;
            child.wait_with_output()
        })
        .unwrap();
    assert!(output.status.success());
}

#[test]
fn compress_toon_from_stdin() {
    let toon_input = r#"{"content":"some content","debug":"remove"}"#;
    let output = tokenless_bin()
        .args(["compress-toon"])
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child
                .stdin
                .take()
                .unwrap()
                .write_all(toon_input.as_bytes())?;
            child.wait_with_output()
        })
        .unwrap();
    // compress-toon may or may not succeed depending on input format
    let _ = output.status;
}

fn run_compress_toon(
    fixture: &TempDataDir,
    input: &str,
    compression_enabled: &str,
    session_id: &str,
    extra_args: &[&str],
) -> std::process::Output {
    fixture
        .command()
        .env("TOKENLESS_COMPRESSION_ENABLED", compression_enabled)
        .env("TOKENLESS_STATS_ENABLED", "1")
        .env("TOKENLESS_SLS_ENABLED", "0")
        .args([
            "compress-toon",
            "--agent-id",
            "integration-agent",
            "--session-id",
            session_id,
        ])
        .args(extra_args)
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child.stdin.take().unwrap().write_all(input.as_bytes())?;
            child.wait_with_output()
        })
        .unwrap()
}

/// CJK payload where bytes/4 and the character estimator disagree. Dry-run
/// stderr must publish the same predicted counts that `stats summary` stores.
#[test]
fn compress_toon_dry_run_predicted_tokens_match_recorded_stats_for_cjk() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    // Repeated far enough past the 500-character TOON minimum that the
    // shared gate does not intercept this estimator-focused fixture.
    let input = serde_json::to_string(&serde_json::json!({
        "msg": "你好世界".repeat(130)
    }))
    .unwrap();
    assert!(input.chars().count() >= MIN_TOON_CHARS);
    assert_ne!(
        estimate_tokens(&input),
        estimate_tokens_from_bytes(input.len()),
        "fixture must be a CJK case where the two estimators disagree"
    );

    let output = run_compress_toon(&fixture, &input, "0", "cjk-toon-dry-run", &[]);
    assert!(
        output.status.success(),
        "compress-toon dry-run failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(
        String::from_utf8(output.stdout).unwrap().trim_end(),
        input,
        "dry-run must emit the original JSON"
    );

    let stderr = String::from_utf8(output.stderr).unwrap();
    let recorder = StatsRecorder::new(fixture.data_dir.join("stats.db")).unwrap();
    let records = recorder
        .records_by_session("cjk-toon-dry-run", None)
        .unwrap();
    assert_eq!(records.len(), 1);
    let predicted = format!(
        "predicted {} -> {} est. tokens",
        records[0].before_tokens, records[0].after_tokens
    );
    assert!(
        stderr.contains(&predicted),
        "dry-run stderr must match recorded stats, got stderr={stderr:?} stats={}:{} predicted={predicted}",
        records[0].before_tokens,
        records[0].after_tokens
    );
    assert_eq!(records[0].before_tokens, estimate_tokens(&input));
}

/// ASCII JSON where both estimators agree still encodes to TOON when smaller.
#[test]
fn compress_toon_ascii_emits_toon_when_character_estimator_saves() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    // Filler pushes the fixture past the 500-character TOON minimum while
    // staying pure ASCII, so the two estimators still agree.
    let filler_input = format!(
        r#"{{"content":"some content","debug":"remove","filler":"{}"}}"#,
        "a".repeat(520)
    );
    let input = filler_input.as_str();
    assert!(input.chars().count() >= MIN_TOON_CHARS);
    assert_eq!(
        estimate_tokens(input),
        estimate_tokens_from_bytes(input.len()),
        "ascii fixture should keep the two estimators in agreement"
    );

    let output = run_compress_toon(&fixture, input, "1", "ascii-toon-active", &[]);
    assert!(
        output.status.success(),
        "compress-toon failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let stdout = String::from_utf8(output.stdout).unwrap();
    let emitted = stdout.trim_end();
    assert_ne!(emitted, input, "active TOON with savings must replace JSON");
    assert!(
        emitted.contains("content:") || emitted.starts_with("content:"),
        "expected TOON object encoding, got {emitted:?}"
    );

    let recorder = StatsRecorder::new(fixture.data_dir.join("stats.db")).unwrap();
    let records = recorder
        .records_by_session("ascii-toon-active", None)
        .unwrap();
    assert_eq!(records.len(), 1);
    assert_eq!(records[0].before_tokens, estimate_tokens(input));
    assert_eq!(records[0].after_tokens, estimate_tokens(emitted));
    assert!(records[0].after_tokens < records[0].before_tokens);
}

#[test]
fn compress_toon_cjk_active_emits_toon_and_records_character_tokens() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    let input = serde_json::to_string(&serde_json::json!({
        "msg": "你好世界".repeat(130)
    }))
    .unwrap();
    assert!(input.chars().count() >= MIN_TOON_CHARS);
    let output = run_compress_toon(&fixture, &input, "1", "cjk-toon-active", &[]);
    assert!(
        output.status.success(),
        "compress-toon failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let emitted = String::from_utf8(output.stdout).unwrap();
    let emitted = emitted.trim_end();
    assert_ne!(emitted, input);
    assert!(
        emitted.contains("msg:"),
        "expected TOON encoding, got {emitted:?}"
    );

    let recorder = StatsRecorder::new(fixture.data_dir.join("stats.db")).unwrap();
    let records = recorder
        .records_by_session("cjk-toon-active", None)
        .unwrap();
    assert_eq!(records.len(), 1);
    assert_eq!(records[0].before_tokens, estimate_tokens(&input));
    assert_eq!(records[0].after_tokens, estimate_tokens(emitted));
}

/// Parse failures keep the documented compress-command exit code 2 now
/// that errors flow through the runtime mapping.
#[test]
fn compress_toon_invalid_json_exits_with_code_2() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    // Validation runs before the minimum-length gate, so a short invalid
    // payload fails with exit code 2 under the default threshold instead
    // of passing through untouched.
    let output = run_compress_toon(&fixture, "not json", "1", "toon-invalid-json", &[]);
    assert_eq!(
        output.status.code(),
        Some(2),
        "invalid JSON under the default gate must exit 2, stderr={}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(String::from_utf8_lossy(&output.stderr).contains("JSON parse error"));

    // The same contract holds with the gate disabled.
    let output = run_compress_toon(
        &fixture,
        "not json",
        "1",
        "toon-invalid-json-gate-off",
        &["--min-toon-chars", "0"],
    );
    assert_eq!(
        output.status.code(),
        Some(2),
        "invalid JSON must exit 2 with the gate disabled, stderr={}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(String::from_utf8_lossy(&output.stderr).contains("JSON parse error"));
}

#[test]
fn env_check_without_spec() {
    let output = tokenless_bin().args(["env-check"]).output().unwrap();
    assert!(!output.status.success());
    assert!(String::from_utf8_lossy(&output.stderr).contains("Specify --tool <name> or --all"));
}

#[test]
fn env_check_is_hard_bypassed_even_with_legacy_opt_in() {
    let output = tokenless_bin()
        .args(["env-check", "--tool", "Shell", "--json"])
        .env("TOKENLESS_TOOL_READY_ENABLED", "1")
        .env(
            "TOKENLESS_TOOL_READY_SPEC",
            "/path/that/must/not/be-read-while-disabled",
        )
        .output()
        .unwrap();

    assert!(output.status.success());
    let result: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(result.as_object().unwrap().len(), 3);
    assert_eq!(result["tool"], "Shell");
    assert_eq!(result["status"], "UNKNOWN");
    assert_eq!(result["enabled"], false);
}

#[test]
fn config_show() {
    let output = tokenless_bin().args(["config", "show"]).output().unwrap();
    // Should show current config or defaults
    let _ = output.status;
}

#[test]
fn stats_show_single_nonexistent() {
    let output = tokenless_bin()
        .args(["stats", "show", "99999"])
        .output()
        .unwrap();
    // Should fail gracefully for nonexistent record
    let _ = output.status;
}

#[test]
fn stats_diff_record_json_contains_structured_hunks() {
    let db = match TempStatsDb::new() {
        Some(db) => db,
        None => return,
    };
    let output = db
        .command()
        .args(["stats", "diff", &db.record_id.to_string(), "--json"])
        .output()
        .unwrap();

    assert!(
        output.status.success(),
        "stderr: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(json["schema_version"], "1.0");
    assert_eq!(json["scope"]["kind"], "record");
    assert_eq!(json["chains"][0]["diff"]["available"], true);
    assert!(json["chains"][0]["diff"]["hunks"].is_array());
}

#[test]
fn stats_diff_session_omits_content_hunks() {
    let db = match TempStatsDb::new() {
        Some(db) => db,
        None => return,
    };
    let output = db
        .command()
        .args([
            "stats",
            "diff",
            "--session",
            "integration-session",
            "--json",
        ])
        .output()
        .unwrap();

    assert!(output.status.success());
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(json["scope"]["kind"], "session");
    assert!(json["chains"][0].get("diff").is_none());
}

#[test]
fn stats_diff_tool_use_renders_terminal_diff() {
    let db = match TempStatsDb::new() {
        Some(db) => db,
        None => return,
    };
    let output = db
        .command()
        .args([
            "stats",
            "diff",
            "--session",
            "integration-session",
            "--tool-use-id",
            "integration-tool",
            "--no-color",
        ])
        .output()
        .unwrap();

    assert!(output.status.success());
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(stdout.contains("Estimated tokens: 10 -> 5"));
    assert!(stdout.contains("-remove"));
    assert!(!stdout.contains("\u{1b}["));
}

#[test]
fn stats_diff_invalid_scope_and_missing_record_use_expected_exit_codes() {
    let invalid = tokenless_bin()
        .args(["stats", "diff", "42", "--session", "session"])
        .output()
        .unwrap();
    assert_eq!(invalid.status.code(), Some(2));

    let db = match TempStatsDb::new() {
        Some(db) => db,
        None => return,
    };
    let missing = db
        .command()
        .args(["stats", "diff", "999999"])
        .output()
        .unwrap();
    assert_eq!(missing.status.code(), Some(1));
}

fn write_checklist_spec(dir: &std::path::Path) -> std::path::PathBuf {
    // Config file that reliably exists for the config-file check.
    let config_path = dir.join("present.conf");
    std::fs::write(&config_path, "").unwrap();
    let spec = serde_json::json!({
        "_comment": "comment keys must be skipped",
        "Write": {
            "required": ["nonexistent_binary_xyz_98"],
            "recommended": [],
            "config_files": [],
            "permissions": [],
            "network": []
        },
        "Shell": {
            "required": ["bash"],
            "recommended": [],
            "config_files": [],
            "permissions": [],
            "network": []
        },
        "WebFetch": {
            "required": [],
            "recommended": ["nonexistent_binary_xyz_99"],
            "config_files": [],
            "permissions": [],
            "network": ["lan_probe"]
        },
        "Read": {
            "required": ["bash"],
            "recommended": [],
            "config_files": [config_path],
            "permissions": ["exec_shell"],
            "network": []
        }
    });
    let spec_path = dir.join("checklist-spec.json");
    std::fs::write(&spec_path, spec.to_string()).unwrap();
    spec_path
}

#[test]
fn env_check_checklist_json_is_hard_bypassed() {
    let dir = tempfile::tempdir().unwrap();
    let spec_path = write_checklist_spec(dir.path());

    let output = tokenless_bin()
        .args(["env-check", "--checklist", "--json"])
        .env("TOKENLESS_TOOL_READY_ENABLED", "1")
        .env("TOKENLESS_TOOL_READY_SPEC", &spec_path)
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "env-check --checklist --json should succeed; stderr: {}",
        String::from_utf8_lossy(&output.stderr)
    );

    let value: serde_json::Value = serde_json::from_slice(&output.stdout)
        .expect("--checklist --json must print one JSON object on stdout");
    assert_eq!(value.as_object().unwrap().len(), 3);
    assert_eq!(value["tool"], "checklist");
    assert_eq!(value["status"], "UNKNOWN");
    assert_eq!(value["enabled"], false);
    assert!(value.get("tools").is_none());
    assert!(value.get("summary").is_none());
}

#[test]
fn env_check_hard_bypass_json_is_stable_across_processes() {
    let dir = tempfile::tempdir().unwrap();
    let spec_path = write_checklist_spec(dir.path());

    let mut outputs = Vec::new();
    for _ in 0..8 {
        let output = tokenless_bin()
            .args(["env-check", "--checklist", "--json"])
            .env("TOKENLESS_TOOL_READY_ENABLED", "1")
            .env("TOKENLESS_TOOL_READY_SPEC", &spec_path)
            .output()
            .unwrap();
        assert!(output.status.success());
        outputs.push(output.stdout);
    }

    for (index, stdout) in outputs.iter().enumerate().skip(1) {
        assert_eq!(
            stdout,
            &outputs[0],
            "hard-bypass JSON must be byte-identical across processes (run {})",
            index + 1
        );
    }
}

#[test]
fn stats_summary_compare_rejects_missing_sessions() {
    let db = match TempStatsDb::new() {
        Some(db) => db,
        None => return,
    };
    let output = db
        .command()
        .args(["stats", "summary", "--compare", "missing-a", "missing-b"])
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(stderr.contains("No records found"));
    assert!(stderr.contains("missing-a"));
    assert!(stderr.contains("missing-b"));
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(!stdout.contains("Tokenless Comparison Report"));
    assert!(!stdout.contains("saved_percent"));
}

#[test]
fn stats_summary_compare_json_rejects_one_missing_side() {
    let db = match TempStatsDb::new() {
        Some(db) => db,
        None => return,
    };
    let output = db
        .command()
        .args([
            "stats",
            "summary",
            "--json",
            "--compare",
            "missing-baseline",
            "integration-session",
        ])
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(stderr.contains("baseline session \"missing-baseline\""));
    assert!(!stderr.contains("tokenless session"));
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(!stdout.contains("saved_percent"));
}

#[test]
fn stats_summary_compare_reports_populated_sessions() {
    let db = match TempStatsDb::new() {
        Some(db) => db,
        None => return,
    };
    let recorder = StatsRecorder::new(&db.path).unwrap();
    recorder
        .record(
            &StatsRecord::new(
                OperationType::CompressResponse,
                "integration-agent".to_string(),
                1600,
                400,
                800,
                200,
            )
            .with_session_id("baseline-run")
            .with_mode(CompressionMode::DryRun),
        )
        .unwrap();
    recorder
        .record(
            &StatsRecord::new(
                OperationType::CompressResponse,
                "integration-agent".to_string(),
                1600,
                400,
                800,
                200,
            )
            .with_session_id("active-run")
            .with_mode(CompressionMode::Active),
        )
        .unwrap();

    let text = db
        .command()
        .args([
            "stats",
            "summary",
            "--compare",
            "baseline-run",
            "active-run",
        ])
        .output()
        .unwrap();
    assert!(
        text.status.success(),
        "compare populated sessions; stderr: {}",
        String::from_utf8_lossy(&text.stderr)
    );
    let stdout = String::from_utf8_lossy(&text.stdout);
    assert!(stdout.contains("Tokenless Comparison Report"));
    assert!(stdout.contains("TOTAL"));

    let json = db
        .command()
        .args([
            "stats",
            "summary",
            "--json",
            "--compare",
            "baseline-run",
            "active-run",
        ])
        .output()
        .unwrap();
    assert!(json.status.success());
    let parsed: serde_json::Value = serde_json::from_slice(&json.stdout).unwrap();
    assert_eq!(parsed["baseline_tokens"], 400);
    assert_eq!(parsed["tokenless_tokens"], 200);
    assert_eq!(parsed["saved_tokens"], 200);
}

#[test]
fn stats_summary_compare_rejects_zero_limit() {
    let db = match TempStatsDb::new() {
        Some(db) => db,
        None => return,
    };
    let recorder = StatsRecorder::new(&db.path).unwrap();
    recorder
        .record(
            &StatsRecord::new(
                OperationType::CompressResponse,
                "integration-agent".to_string(),
                1600,
                400,
                800,
                200,
            )
            .with_session_id("baseline-run")
            .with_mode(CompressionMode::DryRun),
        )
        .unwrap();
    recorder
        .record(
            &StatsRecord::new(
                OperationType::CompressResponse,
                "integration-agent".to_string(),
                1600,
                400,
                800,
                200,
            )
            .with_session_id("active-run")
            .with_mode(CompressionMode::Active),
        )
        .unwrap();

    let output = db
        .command()
        .args([
            "stats",
            "summary",
            "--limit",
            "0",
            "--compare",
            "baseline-run",
            "active-run",
        ])
        .output()
        .unwrap();
    assert_ne!(output.status.code(), Some(0));
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        stderr.contains("greater than zero"),
        "zero limit must fail at parse time; stderr: {stderr}"
    );
    assert!(
        !stderr.contains("No records found"),
        "populated sessions with --limit 0 must not look missing; stderr: {stderr}"
    );
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(!stdout.contains("Tokenless Comparison Report"));
    assert!(!stdout.contains("saved_percent"));
}

// ---- Protocol v2 `compress` lifecycle transport ----

fn spawn_with_stdin(
    command: &mut Command,
    args: &[&str],
    stdin_text: &str,
) -> std::process::Output {
    command
        .args(args)
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut child| {
            use std::io::Write as _;
            child
                .stdin
                .take()
                .unwrap()
                .write_all(stdin_text.as_bytes())?;
            child.wait_with_output()
        })
        .unwrap()
}

#[test]
fn locked_stats_do_not_change_compression_or_retrieval() {
    let fixture = TempDataDir::new().expect("create isolated data directory");
    std::fs::create_dir_all(&fixture.data_dir).unwrap();
    let stats_db = fixture.data_dir.join("stats.db");
    let recorder = StatsRecorder::new(&stats_db).unwrap();
    let payload = "original payload\nwith no trailing newline";
    let stash = SqliteStore::new(fixture.data_dir.join("stash.db")).unwrap();
    let hash = stash.stash(payload).unwrap().key;
    let retrieve_request = serde_json::json!({
        "protocol_version": 2,
        "operation": "retrieve",
        "attribution": {"agent_id": "integration-agent"},
        "input": {"hash_or_marker": hash, "visible_markers": [hash]}
    })
    .to_string();
    let cases = [
        (
            vec!["compress-schema"],
            r#"{"function":{"name":"test","parameters":{"type":"object","properties":{"value":{"type":"string","title":"Remove Me","examples":["example"]}}}}}"#.to_string(),
        ),
        (
            vec!["compress"],
            post_tool_request_json(&debug_laden_content(), false, "locked-stats"),
        ),
        (vec!["retrieve", hash.as_str()], String::new()),
        (vec!["compress"], retrieve_request),
    ];

    for (args, input) in cases {
        let mut command = fixture.command();
        command
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "1")
            .env("TOKENLESS_SLS_ENABLED", "0");
        let baseline = spawn_with_stdin(&mut command, &args, &input);
        assert!(baseline.status.success(), "{baseline:?}");
        assert!(baseline.stderr.is_empty(), "{baseline:?}");
        assert!(!baseline.stdout.is_empty());
        if args[0] == "retrieve" {
            assert_eq!(baseline.stdout, payload.as_bytes());
        }

        // Hold the writer lock before starting the child, and release it only
        // after the child exits; no sleep-based lock acquisition race.
        let conn = rusqlite::Connection::open(&stats_db).unwrap();
        conn.execute_batch("BEGIN EXCLUSIVE").unwrap();
        let before: (i64, i64) = conn
            .query_row(
                "SELECT (SELECT COUNT(*) FROM stats), (SELECT COUNT(*) FROM retrieve_events)",
                [],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        for enabled in ["1", "0"] {
            let output = spawn_with_stdin(
                fixture
                    .command()
                    .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                    .env("TOKENLESS_STATS_ENABLED", enabled)
                    .env("TOKENLESS_SLS_ENABLED", "0")
                    .env("TOKENLESS_STATS_BUSY_TIMEOUT_MS", "200"),
                &args,
                &input,
            );
            assert_eq!(output.status.code(), Some(0), "{args:?}: {output:?}");
            assert_eq!(output.stdout, baseline.stdout, "{args:?}");
            let stderr = String::from_utf8(output.stderr).unwrap();
            if enabled == "1" && args[0] != "retrieve" {
                assert_eq!(
                    stderr.matches("[tokenless-stats] WARNING:").count(),
                    1,
                    "{args:?}: {stderr}"
                );
                assert!(stderr.contains("database is locked"), "{args:?}: {stderr}");
            } else {
                assert!(stderr.is_empty(), "{args:?}: {stderr}");
            }
        }
        conn.execute_batch("ROLLBACK").unwrap();
        let after: (i64, i64) = conn
            .query_row(
                "SELECT (SELECT COUNT(*) FROM stats), (SELECT COUNT(*) FROM retrieve_events)",
                [],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        assert_eq!(after, before, "failed or disabled stats must not add rows");
    }
    assert!(recorder.retrieve_totals().unwrap().hits >= 2);
}

fn post_tool_request_json(content: &str, recovery_available: bool, session_id: &str) -> String {
    serde_json::json!({
        "protocol_version": 2,
        "operation": "post_tool",
        "attribution": {
            "agent_id": "integration-agent",
            "session_id": session_id,
            "tool_use_id": "call-1"
        },
        "input": {
            "result_kind": "tool",
            "tool_name": "WebFetch",
            "content": content,
            "status": "success",
            "content_origin": "api_response",
            "output_optimization": "none",
            "capabilities": {
                "replace_output": true,
                "recovery": {"kind": if recovery_available { "shell" } else { "none" }},
                "replace_with_text": false
            }
        }
    })
    .to_string()
}

fn debug_laden_content() -> String {
    serde_json::to_string_pretty(&serde_json::json!({
        "url": "https://registry.example.com/packages",
        "status": 200,
        "debug": "cache=miss upstream=registry-04 trace=9f2e11c0 backend_latency_ms=184 retries=0",
        "results": (0..8).map(|i| serde_json::json!({
            "name": format!("pkg-{i}"),
            "version": "1.0.0",
            "license": null,
            "homepage": "",
        })).collect::<Vec<_>>(),
        "count": 8,
    }))
    .unwrap()
}

#[test]
fn compress_post_tool_uses_the_v2_result_envelope() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    let content = debug_laden_content();
    let output = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &post_tool_request_json(&content, false, "v2-post-tool"),
    );
    assert!(
        output.status.success(),
        "compress failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["protocol_version"], 2);
    assert_eq!(response["operation"], "post_tool");
    assert_eq!(response["result"]["disposition"], "applied");
    assert_eq!(
        response["result"]["applied_operations"],
        serde_json::json!(["json_cleanup"])
    );
    assert_eq!(response["result"]["recoverability"], "lossless");
    assert_eq!(response["result"]["content_type"], "json");
    assert_eq!(
        serde_json::from_str::<serde_json::Value>(response["result"]["output"].as_str().unwrap())
            .unwrap(),
        serde_json::from_str::<serde_json::Value>(&content).unwrap()
    );
}

#[test]
fn compress_post_tool_dry_run_previews_record_reduction_without_stash_writes() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    let records = (0..200)
        .map(|index| {
            serde_json::json!({
                "id": index,
                "message": format!("record-{index}-{}", "x".repeat(80))
            })
        })
        .collect::<Vec<_>>();
    let content = serde_json::to_string(&records).unwrap();
    let output = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "0")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &post_tool_request_json(&content, true, "record-dry-run"),
    );

    assert!(
        output.status.success(),
        "compress failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["result"]["disposition"], "dry_run");
    assert_eq!(response["result"]["output"], content);
    assert!(
        response["result"]["after_tokens"].as_u64().unwrap()
            < response["result"]["before_tokens"].as_u64().unwrap()
    );

    let store = SqliteStore::new(fixture.data_dir.join("stash.db")).unwrap();
    assert_eq!(store.len(), 0);
}

fn build_log_request(content: &str, status: &str, session_id: &str) -> String {
    serde_json::json!({
        "protocol_version": 2,
        "operation": "post_tool",
        "attribution": {
            "agent_id": "integration-agent",
            "session_id": session_id,
            "tool_use_id": "call-1"
        },
        "input": {
            "result_kind": "tool",
            "tool_name": "Bash",
            "content": content,
            "status": status,
            "content_origin": "command_output",
            "output_optimization": "none",
            "capabilities": {
                "replace_output": true,
                "recovery": {"kind": "shell"},
                "replace_with_text": true
            }
        }
    })
    .to_string()
}

#[test]
fn diff_defaults_on_and_round_trips_git_patch_and_original() {
    for (ending, quote_path) in [
        ("\n", "true"),
        ("\n", "false"),
        ("\r\n", "true"),
        ("\r\n", "false"),
    ] {
        let temp = tempfile::tempdir().unwrap();
        let git = |args: &[&str]| {
            let output = Command::new("git")
                .current_dir(temp.path())
                .env("GIT_CONFIG_GLOBAL", "/dev/null")
                .env("GIT_CONFIG_NOSYSTEM", "1")
                .args(args)
                .output()
                .unwrap();
            assert!(
                output.status.success(),
                "{}",
                String::from_utf8_lossy(&output.stderr)
            );
            String::from_utf8(output.stdout).unwrap()
        };
        git(&["init", "-q"]);
        git(&["config", "core.autocrlf", "false"]);
        git(&["config", "core.quotePath", quote_path]);
        let paths: Vec<std::path::PathBuf> = [
            "f",
            "user settings.py",
            "trailing ",
            "dir b/name",
            "中文.py",
            "quote\".py",
            "slash\\.py",
            "tab\t.py",
            "newline\n.py",
            "controls\x07\x08\x0b\x0c\r.py",
        ]
        .into_iter()
        .map(Into::into)
        .collect();
        #[cfg(windows)]
        let paths: Vec<std::path::PathBuf> = paths
            .into_iter()
            .filter(|path| {
                !path.to_string_lossy().ends_with(' ')
                    && !path
                        .to_string_lossy()
                        .chars()
                        .any(|ch| ch.is_control() || ch == '"' || ch == '\\')
            })
            .collect();
        // With quotePath=false these bytes are emitted raw, outside the
        // text input accepted by the compression API. macOS APFS/HFS+ rejects
        // invalid UTF-8 filenames at the VFS layer (EPERM/EILSEQ).
        #[cfg(all(unix, not(target_os = "macos")))]
        let paths = {
            use std::os::unix::ffi::OsStringExt;
            let mut paths = paths;
            if quote_path == "true" {
                paths.push(std::ffi::OsString::from_vec(b"non-utf8-\xff.py".to_vec()).into());
            }
            paths
        };
        let original: String = (0..24)
            .map(|i| format!("line {i:02}: {}{ending}", "unchanged context ".repeat(4)))
            .collect();
        let modified = original.replace("line 12:", "changed:");
        for path in &paths {
            let path = temp.path().join(path);
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(path, &original).unwrap();
        }
        git(&["add", "."]);
        let base = git(&["write-tree"]);
        for path in &paths {
            std::fs::write(temp.path().join(path), &modified).unwrap();
        }
        let diff = git(&[
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "-U10",
        ]);
        git(&["add", "."]);
        let target = git(&["write-tree"]);
        git(&["read-tree", base.trim()]);
        for path in &paths {
            std::fs::write(temp.path().join(path), &original).unwrap();
        }
        git(&["update-index", "--refresh"]);

        let state = temp.path().join("data");
        for enabled in [
            None,
            Some(""),
            Some("0"),
            Some("false"),
            Some("1"),
            Some("TRUE"),
            Some("yes"),
        ] {
            let mut command = tokenless_bin();
            command
                .env("TOKENLESS_DATA_DIR", &state)
                .env_remove("TOKENLESS_STATS_DB")
                .env_remove("TOKENLESS_STASH_DB")
                .env_remove("TOKENLESS_DIFF_COMPRESSION_ENABLED")
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0");
            if let Some(value) = enabled {
                command.env("TOKENLESS_DIFF_COMPRESSION_ENABLED", value);
            }
            let output = spawn_with_stdin(
                &mut command,
                &["compress"],
                &build_log_request(&diff, "success", "diff-integration"),
            );
            assert!(
                output.status.success(),
                "{}",
                String::from_utf8_lossy(&output.stderr)
            );
            let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
            let result = &response["result"];
            if matches!(enabled, Some("0" | "false")) {
                assert_eq!(result["disposition"], "passthrough");
                assert_eq!(result["output"], diff);
                assert_eq!(result["stash_keys"], serde_json::json!([]));
                continue;
            }
            assert_eq!(
                result["applied_operations"],
                serde_json::json!(["diff_reduction"])
            );
            assert_eq!(result["recoverability"], "retrievable");
            let compressed = result["output"].as_str().unwrap();
            assert!(compressed.len() < diff.len());
            let hash = result["stash_keys"][0].as_str().unwrap();
            let retrieved = tokenless_bin()
                .env("TOKENLESS_DATA_DIR", &state)
                .env_remove("TOKENLESS_STASH_DB")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0")
                .args(["retrieve", hash])
                .output()
                .unwrap();
            assert!(retrieved.status.success());
            assert_eq!(retrieved.stdout, diff.as_bytes());

            let patch = &compressed[compressed.find("diff --git ").unwrap()..];
            let patch = patch.strip_suffix("\n[End diff]").unwrap();
            let original_sections: Vec<_> = diff.split("diff --git ").skip(1).collect();
            let compressed_sections: Vec<_> = patch.split("diff --git ").skip(1).collect();
            assert_eq!(original_sections.len(), paths.len());
            assert_eq!(compressed_sections.len(), paths.len());
            for (original, compressed) in original_sections.iter().zip(&compressed_sections) {
                assert!(compressed.len() < original.len(), "{compressed}");
                assert_eq!(original.split("@@ ").next(), compressed.split("@@ ").next());
                let changes = |section: &str| {
                    section
                        .split_once("@@ ")
                        .unwrap()
                        .1
                        .split_inclusive('\n')
                        .skip(1)
                        .filter(|line| line.starts_with(['+', '-']))
                        .collect::<String>()
                };
                assert_eq!(changes(original), changes(compressed));
            }
            let patch_path = temp.path().join("candidate.patch");
            std::fs::write(&patch_path, patch).unwrap();
            git(&[
                "apply",
                "--index",
                "--whitespace=nowarn",
                patch_path.to_str().unwrap(),
            ]);
            assert_eq!(git(&["write-tree"]), target);
            for path in &paths {
                assert_eq!(
                    std::fs::read(temp.path().join(path)).unwrap(),
                    modified.as_bytes()
                );
            }
            git(&["read-tree", base.trim()]);
            for path in &paths {
                std::fs::write(temp.path().join(path), &original).unwrap();
            }
            git(&["update-index", "--refresh"]);
        }
    }
}

#[test]
fn mixed_region_storage_failure_rolls_back_other_regions_in_either_order() {
    // The small region attempts a one-element tail write but keeps its
    // original representation. The large region successfully truncates.
    let small = serde_json::to_string(&vec![0; 137]).unwrap();
    let large = serde_json::to_string(&(0..2000).collect::<Vec<_>>()).unwrap();
    for small_first in [true, false] {
        for fail_small in [false, true] {
            let fixture = TempDataDir::new().unwrap();
            std::fs::create_dir_all(&fixture.data_dir).unwrap();
            let stash_db = fixture.data_dir.join("stash.db");
            drop(SqliteStore::new(&stash_db).unwrap());
            if fail_small {
                rusqlite::Connection::open(&stash_db)
                    .unwrap()
                    .execute_batch(
                        "CREATE TRIGGER fail_small_array BEFORE INSERT ON stash
                         WHEN NEW.payload = '[0]'
                         BEGIN SELECT RAISE(FAIL, 'injected region write failure'); END;",
                    )
                    .unwrap();
            }
            let (first, second) = if small_first {
                (&small, &large)
            } else {
                (&large, &small)
            };
            let content = format!("before\n{first}\nbetween\n{second}\nafter\n");
            let output = spawn_with_stdin(
                fixture
                    .command()
                    .env("TOKENLESS_MIXED_CONTENT_ENABLED", "1")
                    .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                    .env("TOKENLESS_STATS_ENABLED", "0")
                    .env("TOKENLESS_SLS_ENABLED", "0"),
                &["compress"],
                &build_log_request(&content, "success", "mixed-partial-failure"),
            );
            let store = SqliteStore::new(&stash_db).unwrap();
            if fail_small {
                assert_eq!(output.status.code(), Some(1));
                assert!(output.stdout.is_empty());
                assert!(
                    String::from_utf8_lossy(&output.stderr)
                        .contains("1 stash write operation(s) failed")
                );
                assert_eq!(store.len(), 0, "small_first={small_first}");
            } else {
                assert!(output.status.success(), "{:?}", output);
                let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
                let result = &response["result"];
                assert_eq!(result["disposition"], "applied");
                let keys = result["stash_keys"].as_array().unwrap();
                assert_eq!(keys.len(), 1);
                assert_eq!(store.len(), 1);
                assert!(store.retrieve(keys[0].as_str().unwrap()).unwrap().is_some());
            }
        }
    }
}

#[test]
fn mixed_region_after_a_protected_fence_respects_the_line_window() {
    let table = (0..40)
        .map(|index| format!("{index},record-{index}-{}", "payload ".repeat(8)))
        .collect::<Vec<_>>()
        .join("\r\n");
    for prefix_lines in [199, 200, 207] {
        let fixture = TempDataDir::new().unwrap();
        let prefix = format!("```python\n{}```\n", "pass\n".repeat(prefix_lines - 2));
        let content = format!("{prefix}```csv\n{table}\r\n```\n");
        let output = spawn_with_stdin(
            fixture
                .command()
                .env("TOKENLESS_MIXED_CONTENT_ENABLED", "1")
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0"),
            &["compress"],
            &build_log_request(&content, "success", "mixed-line-window"),
        );
        assert!(output.status.success(), "{:?}", output);
        let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        let result = &response["result"];
        if prefix_lines < 200 {
            assert_eq!(result["disposition"], "applied");
            assert_eq!(
                result["applied_operations"],
                serde_json::json!(["tabular_compaction"])
            );
            assert!(result["output"].as_str().unwrap().starts_with(&prefix));
        } else {
            assert_eq!(result["disposition"], "passthrough");
            assert_eq!(result["output"], content);
        }
    }
}

#[test]
fn mixed_content_compression_follows_its_opt_in_switch() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    let table = (0..40)
        .map(|index| format!("{index},record-{index}-{}", "payload ".repeat(8)))
        .collect::<Vec<_>>()
        .join("\r\n");
    let body = serde_json::to_string_pretty(
        &(0..40)
            .map(|index| {
                serde_json::json!({
                    "id": index,
                    "message": format!("record-{index}-{}", "x".repeat(60)),
                })
            })
            .collect::<Vec<_>>(),
    )
    .unwrap();
    let content = format!("HEAD /api/items HTTP/1.1\n\n{body}\n\n```csv\n{table}\n```\n\ndone\n");
    for enabled in [None, Some("0"), Some("1"), Some("TRUE"), Some("yes")] {
        let mut command = tokenless_bin();
        command
            .env("TOKENLESS_DATA_DIR", fixture.data_dir.join("mixed"))
            .env_remove("TOKENLESS_STATS_DB")
            .env_remove("TOKENLESS_STASH_DB")
            .env_remove("TOKENLESS_MIXED_CONTENT_ENABLED")
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0");
        if let Some(value) = enabled {
            command.env("TOKENLESS_MIXED_CONTENT_ENABLED", value);
        }
        let output = spawn_with_stdin(
            &mut command,
            &["compress"],
            &build_log_request(&content, "success", "mixed-integration"),
        );
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        let result = &response["result"];
        if enabled.is_none() || enabled == Some("0") {
            assert_eq!(result["disposition"], "passthrough");
            assert_eq!(result["output"], content);
            assert_eq!(result["stash_keys"], serde_json::json!([]));
            continue;
        }
        assert_eq!(result["disposition"], "applied");
        // Both regions route: the JSON region may select TOON or cleanup
        // (policy-dependent), but the tabular region always compacts.
        let operations = result["applied_operations"].as_array().unwrap();
        assert!(
            operations.contains(&serde_json::json!("tabular_compaction")),
            "{operations:?}"
        );
        assert!(
            operations
                .iter()
                .any(|op| ["toon", "json_cleanup"].contains(&op.as_str().unwrap())),
            "{operations:?}"
        );
        let compressed = result["output"].as_str().unwrap();
        assert!(compressed.len() < content.len());
        // Surrounding prose is byte-for-byte.
        assert!(compressed.starts_with("HEAD /api/items HTTP/1.1\n\n"));
        assert!(compressed.ends_with("\n\ndone\n"));
        // The fence label survives untouched.
        assert!(compressed.contains("```csv\n"));
    }
}

#[test]
fn compress_post_tool_reduces_and_restores_build_logs() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    let mut content = "$ cargo build\n".to_owned();
    for index in 0..30 {
        content.push_str(&format!(
            "Compiling package-{index:03} v0.1.{index} with extended progress output\n"
        ));
    }
    content.push_str("Finished `dev` profile [unoptimized] target(s) in 1.2s\n");
    let output = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &build_log_request(&content, "success", "build-log"),
    );
    assert!(
        output.status.success(),
        "compress failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["result"]["disposition"], "applied");
    assert_eq!(response["result"]["content_type"], "build_log");
    assert_eq!(
        response["result"]["applied_operations"],
        serde_json::json!(["build_log_reduction"])
    );
    assert_eq!(response["result"]["recoverability"], "retrievable");
    let compressed = response["result"]["output"].as_str().unwrap();
    let hash = extract_hash(compressed).unwrap();
    let retrieve = fixture
        .command()
        .env("TOKENLESS_STATS_ENABLED", "0")
        .args(["retrieve", hash])
        .output()
        .unwrap();
    assert!(retrieve.status.success());
    assert!(
        String::from_utf8(retrieve.stdout)
            .unwrap()
            .contains("package-015")
    );
}

#[test]
fn compress_post_tool_unittest_logs_preserve_summary_and_recover_original() {
    let fixture = TempDataDir::new().unwrap();
    let mut content = (0..83)
        .map(|index| format!("test_case_{index:03} (__main__.ExampleTests) ... ok\n"))
        .collect::<String>();
    content.push_str(
        "\n----------------------------------------------------------------------\nRan 83 tests in 0.295s\n\nOK\n",
    );
    for (status, recovery, disposition) in [
        ("success", "shell", "applied"),
        ("success", "none", "no_savings"),
        ("error", "shell", "tool_error"),
    ] {
        let mut request: serde_json::Value =
            serde_json::from_str(&build_log_request(&content, status, "unittest-log")).unwrap();
        request["input"]["capabilities"]["recovery"]["kind"] = recovery.into();
        request["input"]["command"] = "python -m unittest -v".into();
        let output = spawn_with_stdin(
            fixture
                .command()
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0"),
            &["compress"],
            &request.to_string(),
        );
        assert!(output.status.success(), "{:?}", output);
        let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        let result = &response["result"];
        assert_eq!(result["content_type"], "build_log");
        assert_eq!(result["disposition"], disposition);
        if disposition != "applied" {
            assert_eq!(result["output"], content);
            assert_eq!(result["applied_operations"], serde_json::json!([]));
            continue;
        }
        assert_eq!(result["recoverability"], "retrievable");
        assert_eq!(
            result["applied_operations"],
            serde_json::json!(["build_log_reduction"])
        );
        assert!(
            result["after_tokens"].as_u64().unwrap() < result["before_tokens"].as_u64().unwrap()
        );
        let compressed = result["output"].as_str().unwrap();
        assert!(compressed.ends_with("Ran 83 tests in 0.295s\n\nOK\n"));
        let hash = extract_hash(compressed).unwrap();
        let retrieve = fixture.command().args(["retrieve", hash]).output().unwrap();
        assert!(retrieve.status.success());
        let marker = compressed.lines().find(|line| line.contains(hash)).unwrap();
        assert_eq!(
            compressed.replace(
                &format!("{marker}\n"),
                &String::from_utf8(retrieve.stdout).unwrap(),
            ),
            content
        );
    }
}

#[test]
fn compress_post_tool_error_build_log_without_exit_code_stays_original() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    let mut content = "$ cargo build\n".to_owned();
    for index in 0..30 {
        content.push_str(&format!(
            "Compiling package-{index:03} v0.1.{index} with extended progress output\n"
        ));
    }
    content.push_str("error: linker command not found\n");
    let output = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &build_log_request(&content, "error", "build-log-error"),
    );
    assert!(
        output.status.success(),
        "compress failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["result"]["disposition"], "tool_error");
    assert_eq!(response["result"]["content_type"], "build_log");
    assert_eq!(response["result"]["output"], content);
    assert_eq!(
        response["result"]["applied_operations"],
        serde_json::json!([])
    );
    assert!(response["result"].get("additional_context").is_none());
}

#[test]
fn pnpm_post_tool_compacts_layout_and_recovers_progress_through_protocol() {
    let input =
        include_str!("../../tokenless-compressors/tests/fixtures/build_logs/pnpm_install_live.txt");
    for (recovery, after_tokens) in [
        (serde_json::json!({"kind": "none"}), 256),
        (serde_json::json!({"kind": "shell"}), 184),
        (
            serde_json::json!({"kind": "tool", "name": "tokenless_retrieve"}),
            188,
        ),
    ] {
        let fixture = TempDataDir::new().expect("isolated CLI data directory");
        let mut request: serde_json::Value =
            serde_json::from_str(&build_log_request(input, "success", "pnpm-install")).unwrap();
        request["input"]["capabilities"]["recovery"] = recovery.clone();
        let output = spawn_with_stdin(
            fixture
                .command()
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0"),
            &["compress"],
            &request.to_string(),
        );
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(response["protocol_version"], 2);
        let result = &response["result"];
        assert_eq!(result["disposition"], "applied");
        assert_eq!(result["content_type"], "build_log");
        assert_eq!(result["before_tokens"], 332);
        assert_eq!(result["after_tokens"], after_tokens);
        if recovery["kind"] == "none" {
            assert_eq!(result["recoverability"], "lossless");
            assert_eq!(
                result["applied_operations"],
                serde_json::json!(["build_log_reduction"])
            );
            assert_eq!(result["stash_keys"], serde_json::json!([]));
            continue;
        }
        assert_eq!(result["recoverability"], "retrievable");
        assert_eq!(
            result["applied_operations"],
            serde_json::json!(["build_log_reduction"])
        );
        assert_eq!(result["stash_keys"].as_array().unwrap().len(), 1);
        let retrieve = serde_json::json!({
            "protocol_version": 2,
            "operation": "retrieve",
            "attribution": request["attribution"],
            "input": {
                "hash_or_marker": result["stash_keys"][0],
                "visible_markers": result["stash_keys"],
            },
        });
        let output = spawn_with_stdin(&mut fixture.command(), &["compress"], &retrieve.to_string());
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let recovered: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(
            recovered["result"]["payload"],
            input
                .split_inclusive('\n')
                .skip(12)
                .take(7)
                .collect::<String>()
        );
    }
}

#[test]
fn compress_before_model_and_retrieve_operations_are_dispatched() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    let request = serde_json::json!({
        "protocol_version": 2,
        "operation": "before_model",
        "attribution": {"agent_id": "integration-agent"},
        "input": {
            "tools": [{
                "type": "function",
                "function": {
                    "name": "read",
                    "description": "verbose description ".repeat(200),
                    "parameters": {"type": "object", "properties": {}}
                }
            }],
            "visible_context": {"messages": []},
            "capabilities": {
                "replace_tools": true,
                "recovery": {"kind": "tool", "name": "tokenless_retrieve"}
            }
        }
    });
    let output = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0"),
        &["compress"],
        &request.to_string(),
    );
    assert!(output.status.success());
    let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    let hash = response["result"]["visible_markers"][0]
        .as_str()
        .unwrap()
        .to_string();
    assert!(response["result"].get("retrieve_tool").is_none());

    let retrieve = serde_json::json!({
        "protocol_version": 2,
        "operation": "retrieve",
        "attribution": {"agent_id": "integration-agent"},
        "input": {
            "hash_or_marker": hash,
            "visible_markers": [hash]
        }
    });
    let output = spawn_with_stdin(
        fixture.command().env("TOKENLESS_STATS_ENABLED", "0"),
        &["compress"],
        &retrieve.to_string(),
    );
    assert!(output.status.success());
    let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["operation"], "retrieve");
    assert!(
        response["result"]["payload"]
            .as_str()
            .unwrap()
            .contains("verbose description")
    );
}

#[test]
#[cfg(unix)]
fn compress_pre_tool_runs_rewrites_through_the_embedded_rtk() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    // A stray `rtk` on PATH must play no part: RTK is linked into tokenless.
    let bin_dir = tempfile::tempdir().unwrap();
    let stray = bin_dir.path().join("rtk");
    std::fs::write(&stray, "#!/bin/sh\nexit 97\n").unwrap();
    {
        use std::os::unix::fs::PermissionsExt as _;
        let mut permissions = std::fs::metadata(&stray).unwrap().permissions();
        permissions.set_mode(0o700);
        std::fs::set_permissions(&stray, permissions).unwrap();
    }
    let path = std::env::join_paths(std::iter::once(bin_dir.path().to_path_buf()).chain(
        std::env::split_paths(&std::env::var_os("PATH").unwrap_or_default()),
    ))
    .unwrap();
    // RTK reads permission rules and its own configuration from the home directory.
    let home = fixture.root.join("home");
    let workspace = fixture.root.join("workspace");
    std::fs::create_dir_all(&home).unwrap();
    std::fs::create_dir_all(&workspace).unwrap();
    std::fs::write(workspace.join("alpha.txt"), "").unwrap();
    let isolate = |command: &mut Command| {
        command
            .env("PATH", &path)
            .env("HOME", &home)
            .env("XDG_CONFIG_HOME", home.join(".config"))
            .env("XDG_DATA_HOME", home.join(".local/share"))
            .env("TOKENLESS_STATS_ENABLED", "0");
    };

    let request = serde_json::json!({
        "protocol_version": 2,
        "operation": "pre_tool",
        "attribution": {"agent_id": "integration-agent"},
        "input": {
            "tool_name": "Bash",
            "arguments": {"command": "ls", "timeout": 30},
            "command_field": "command",
            "capabilities": {
                "replace_arguments": true,
                "block_and_suggest": false
            }
        }
    });
    let mut compress = fixture.command();
    isolate(&mut compress);
    let output = spawn_with_stdin(&mut compress, &["compress"], &request.to_string());
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["result"]["action"], "replace_arguments");
    assert_eq!(response["result"]["output_optimization"], "rtk");
    assert_eq!(response["result"]["arguments"]["timeout"], 30);
    let rewritten = response["result"]["arguments"]["command"].as_str().unwrap();
    assert!(rewritten.ends_with(" rtk ls"), "{rewritten}");
    assert!(rewritten.contains("tokenless"), "{rewritten}");

    // The rewritten command is self-contained: this binary runs RTK's `ls`.
    let mut shell = Command::new("sh");
    isolate(&mut shell);
    let executed = shell
        .args(["-c", rewritten])
        .current_dir(&workspace)
        .output()
        .unwrap();
    assert!(
        executed.status.success(),
        "{}",
        String::from_utf8_lossy(&executed.stderr)
    );
    assert!(String::from_utf8_lossy(&executed.stdout).contains("alpha.txt"));
}

/// How the caller of a stalled rewrite runs `tokenless compress`.
#[cfg(unix)]
#[derive(Clone, Copy, PartialEq)]
enum StalledCaller {
    /// Shares its process group with the CLI, as the hook adapters do.
    SharedGroup,
    /// Starts the CLI in a group of its own, as AW and the Python SDK do.
    OwnGroup,
    /// Hands the CLI a full stderr pipe that it never reads.
    FullStderr,
    /// Makes the CLI the first command of a job-control pipeline: the CLI
    /// leads a group that also holds the command reading its output.
    Pipeline,
    /// Runs the rewrite child that `compress` starts, behind a full stderr pipe.
    ChildBehindFullStderr,
}

/// Returns a fixture whose `workspace` has no `.claude` ancestor, so RTK asks
/// `git` for the project root.
#[cfg(unix)]
fn fixture_without_claude_ancestor() -> TempDataDir {
    let fixtures = [TempDataDir::new(), TempDataDir::new_external()];
    for fixture in fixtures.into_iter().flatten() {
        let root = fixture.root.canonicalize().unwrap();
        if !root.ancestors().any(|dir| dir.join(".claude").exists()) {
            return fixture;
        }
    }
    panic!("every temporary root has a `.claude` ancestor; point TMPDIR elsewhere");
}

/// Returns `tokenless compress`, set up for a PreTool rewrite in a workspace
/// whose `git rev-parse` never answers, as on a hung mount, and the file that
/// the stub `git` writes its PID to. The fixture owns the workspace.
#[cfg(unix)]
fn compress_behind_stalled_git() -> (TempDataDir, std::process::Command, std::path::PathBuf) {
    use std::os::unix::fs::PermissionsExt as _;
    use std::process::Stdio;

    let fixture = fixture_without_claude_ancestor();
    let bin_dir = fixture.root.join("bin");
    let home = fixture.root.join("home");
    let workspace = fixture.root.join("workspace");
    for dir in [&bin_dir, &home, &workspace] {
        std::fs::create_dir_all(dir).unwrap();
    }
    let pid_file = fixture.root.join("git.pid");
    let git = bin_dir.join("git");
    std::fs::write(
        &git,
        format!(
            "#!/bin/sh\necho $$ > '{}'\nexec sleep 60\n",
            pid_file.display()
        ),
    )
    .unwrap();
    std::fs::set_permissions(&git, std::fs::Permissions::from_mode(0o700)).unwrap();
    let path = std::env::join_paths(
        std::iter::once(bin_dir.clone()).chain(std::env::split_paths(
            &std::env::var_os("PATH").unwrap_or_default(),
        )),
    )
    .unwrap();
    let mut compress = fixture.command();
    compress.arg("compress");
    compress
        .current_dir(&workspace)
        .env("PATH", &path)
        .env("HOME", &home)
        .env("XDG_CONFIG_HOME", home.join(".config"))
        .env("XDG_DATA_HOME", home.join(".local/share"))
        .env("TOKENLESS_STATS_ENABLED", "0")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    (fixture, compress, pid_file)
}

/// A PreTool request that RTK rewrites only after asking `git` for the project root.
#[cfg(unix)]
fn stalled_git_request() -> String {
    serde_json::json!({
        "protocol_version": 2,
        "operation": "pre_tool",
        "attribution": {"agent_id": "integration-agent"},
        "input": {
            "tool_name": "Bash",
            "arguments": {"command": "git status"},
            "command_field": "command",
            "capabilities": {"replace_arguments": true, "block_and_suggest": false}
        }
    })
    .to_string()
}

/// Runs a PreTool rewrite behind a stalled `git` and checks that the CLI ends
/// within its limit together with `git`.
#[cfg(unix)]
fn assert_stalled_rewrite_ends_with_git(caller: StalledCaller) {
    use std::io::{Read as _, Write as _};
    use std::os::unix::process::{CommandExt as _, ExitStatusExt as _};
    use std::process::Stdio;
    use std::time::{Duration, Instant};

    let (_fixture, mut compress, pid_file) = compress_behind_stalled_git();
    compress.env("TOKENLESS_REWRITE_TIMEOUT_MS", "1500");
    if caller == StalledCaller::ChildBehindFullStderr {
        compress.arg("--rewrite-child");
    }
    // AW, the SDK and a job-control shell start the CLI as a group leader, and
    // `compress` starts its rewrite child that way too.
    if matches!(
        caller,
        StalledCaller::OwnGroup | StalledCaller::Pipeline | StalledCaller::ChildBehindFullStderr
    ) {
        compress.process_group(0);
    }
    // Held open, so a write to the full pipe blocks instead of failing.
    let mut _stderr_reader = None;
    if matches!(
        caller,
        StalledCaller::FullStderr | StalledCaller::ChildBehindFullStderr
    ) {
        let (reader, writer) = full_pipe();
        _stderr_reader = Some(reader);
        compress.stderr(writer);
    }

    let started = Instant::now();
    let mut child = compress.spawn().unwrap();
    // A job-control shell starts the reader in the group of the pipeline's first command.
    let mut reader = (caller == StalledCaller::Pipeline).then(|| {
        std::process::Command::new("cat")
            .stdin(child.stdout.take().unwrap())
            .stdout(Stdio::null())
            .process_group(child.id() as i32)
            .spawn()
            .unwrap()
    });
    child
        .stdin
        .take()
        .unwrap()
        .write_all(stalled_git_request().as_bytes())
        .unwrap();
    // A regression can hang the CLI for good, so the test bounds its own wait.
    let status = loop {
        if let Some(status) = child.try_wait().unwrap() {
            break status;
        }
        if started.elapsed() > Duration::from_secs(20) {
            let _ = child.kill();
            panic!("tokenless compress still running after 20 s");
        }
        std::thread::sleep(Duration::from_millis(20));
    };
    let elapsed = started.elapsed();
    let mut stdout = Vec::new();
    if let Some(mut pipe) = child.stdout.take() {
        pipe.read_to_end(&mut stdout).unwrap();
    }
    let mut stderr = Vec::new();
    if let Some(mut pipe) = child.stderr.take() {
        pipe.read_to_end(&mut stderr).unwrap();
    }

    let stderr = String::from_utf8_lossy(&stderr);
    // A workspace below a `.claude` directory would pass without RTK running git.
    assert!(pid_file.exists(), "RTK never ran git: {stderr}");
    assert!(
        (Duration::from_millis(1500)..Duration::from_secs(5)).contains(&elapsed),
        "{elapsed:?}: {stderr}"
    );
    if caller == StalledCaller::ChildBehindFullStderr {
        // The child kills its whole group, itself included.
        assert_eq!(status.signal(), Some(libc::SIGKILL), "{stderr}");
    } else {
        assert_eq!(status.code(), Some(1), "{status:?}: {stderr}");
    }
    assert!(stdout.is_empty());
    if !matches!(
        caller,
        StalledCaller::FullStderr | StalledCaller::ChildBehindFullStderr
    ) {
        assert!(
            stderr.contains("Error: RTK rewrite timed out after 1500 ms"),
            "{stderr}"
        );
    }
    if let Some(reader) = &mut reader {
        // The reader shares the CLI's group and must see end of input, not a signal.
        let deadline = Instant::now() + Duration::from_secs(2);
        let reader_status = loop {
            if let Some(status) = reader.try_wait().unwrap() {
                break status;
            }
            if Instant::now() > deadline {
                let _ = reader.kill();
                panic!("the pipeline's reader did not see the end of its input");
            }
            std::thread::sleep(Duration::from_millis(20));
        };
        assert!(reader_status.success(), "{reader_status:?}");
    }
    let pid: libc::pid_t = std::fs::read_to_string(&pid_file)
        .unwrap()
        .trim()
        .parse()
        .unwrap();
    let deadline = Instant::now() + Duration::from_secs(2);
    while !process_gone(pid) {
        assert!(Instant::now() < deadline, "stalled git {pid} survived");
        std::thread::sleep(Duration::from_millis(20));
    }
}

/// Returns both ends of a blocking pipe whose buffer is already full.
#[cfg(unix)]
fn full_pipe() -> (std::io::PipeReader, std::io::PipeWriter) {
    use std::io::Write as _;
    use std::os::fd::AsRawFd as _;

    let (reader, mut writer) = std::io::pipe().unwrap();
    let fd = writer.as_raw_fd();
    // SAFETY: F_GETFL and F_SETFL only read and change the flags of this descriptor.
    let flags = unsafe { libc::fcntl(fd, libc::F_GETFL) };
    // SAFETY: as above.
    assert_eq!(
        unsafe { libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK) },
        0
    );
    loop {
        match writer.write(&[b'x'; 4096]) {
            Ok(_) => {}
            Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => break,
            Err(error) => panic!("cannot fill the pipe: {error}"),
        }
    }
    // SAFETY: as above.
    assert_eq!(unsafe { libc::fcntl(fd, libc::F_SETFL, flags) }, 0);
    (reader, writer)
}

/// Treats a zombie as gone: a container without an init process may never reap it.
#[cfg(unix)]
fn process_gone(pid: libc::pid_t) -> bool {
    if let Ok(stat) = std::fs::read_to_string(format!("/proc/{pid}/stat")) {
        return stat
            .rsplit_once(')')
            .is_some_and(|(_, rest)| matches!(rest.trim_start().chars().next(), Some('Z' | 'X')));
    }
    // SAFETY: signal 0 only checks that the process exists.
    unsafe { libc::kill(pid, 0) != 0 }
}

#[test]
#[cfg(unix)]
fn compress_pre_tool_ends_a_stalled_rewrite_in_the_callers_group() {
    // The test process survives only if the CLI spares the group it shared.
    assert_stalled_rewrite_ends_with_git(StalledCaller::SharedGroup);
}

#[test]
#[cfg(unix)]
fn compress_pre_tool_ends_a_stalled_rewrite_in_its_own_group() {
    assert_stalled_rewrite_ends_with_git(StalledCaller::OwnGroup);
}

#[test]
#[cfg(unix)]
fn compress_pre_tool_ends_a_stalled_rewrite_behind_a_full_stderr() {
    assert_stalled_rewrite_ends_with_git(StalledCaller::FullStderr);
}

#[test]
#[cfg(unix)]
fn compress_pre_tool_ends_a_stalled_rewrite_but_not_the_rest_of_its_pipeline() {
    assert_stalled_rewrite_ends_with_git(StalledCaller::Pipeline);
}

#[test]
#[cfg(unix)]
fn rewrite_child_ends_a_stalled_rewrite_behind_a_full_stderr() {
    assert_stalled_rewrite_ends_with_git(StalledCaller::ChildBehindFullStderr);
}

#[test]
#[cfg(unix)]
fn rewrite_child_runs_no_rtk_outside_a_process_group_of_its_own() {
    use std::io::Write as _;
    use std::time::{Duration, Instant};

    // Started directly, the child shares this test's group, which a timeout
    // could not end without ending the test as well.
    let (_fixture, mut compress, pid_file) = compress_behind_stalled_git();
    compress.arg("--rewrite-child");
    let started = Instant::now();
    let mut child = compress.spawn().unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(stalled_git_request().as_bytes())
        .unwrap();
    let output = child.wait_with_output().unwrap();
    let stderr = String::from_utf8_lossy(&output.stderr);
    if let Ok(pid) = std::fs::read_to_string(&pid_file) {
        // SAFETY: the stub only sleeps; ending it early affects nothing else.
        unsafe { libc::kill(pid.trim().parse().unwrap(), libc::SIGKILL) };
        panic!("RTK ran git without owning the processes it starts: {stderr}");
    }
    assert_eq!(output.status.code(), Some(1), "{stderr}");
    assert!(output.stdout.is_empty());
    assert!(
        stderr.contains("cannot bound the RTK rewrite: `compress --rewrite-child` runs only"),
        "{stderr}"
    );
    assert!(started.elapsed() < Duration::from_secs(5), "{stderr}");
}

/// Returns the PID of the rewrite child that `compress` started.
#[cfg(target_os = "linux")]
fn rewrite_child_of(compress: u32) -> libc::pid_t {
    use std::time::{Duration, Instant};

    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        for entry in std::fs::read_dir("/proc").unwrap().flatten() {
            let Ok(stat) = std::fs::read_to_string(entry.path().join("stat")) else {
                continue;
            };
            // The parent PID is the second field after the parenthesized name.
            let parent = stat
                .rsplit_once(')')
                .and_then(|(_, rest)| rest.split_whitespace().nth(1))
                .and_then(|parent| parent.parse::<u32>().ok());
            if parent == Some(compress) {
                return entry.file_name().to_str().unwrap().parse().unwrap();
            }
        }
        assert!(
            Instant::now() < deadline,
            "compress started no rewrite child"
        );
        std::thread::sleep(Duration::from_millis(10));
    }
}

#[test]
#[cfg(target_os = "linux")]
fn killing_compress_leaves_no_rewrite_child_waiting_on_a_locked_stats_database() {
    use std::io::Write as _;
    use std::os::unix::process::CommandExt as _;
    use std::time::{Duration, Instant};

    let (fixture, mut compress, pid_file) = compress_behind_stalled_git();
    // Opening the stats recorder waits up to 5 s for this lock before the
    // rewrite starts, and RTK then waits on the stalled `git`.
    std::fs::create_dir_all(&fixture.data_dir).unwrap();
    let lock = rusqlite::Connection::open(fixture.data_dir.join("stats.db")).unwrap();
    lock.execute_batch("CREATE TABLE held (x); BEGIN EXCLUSIVE;")
        .unwrap();
    compress
        .env("TOKENLESS_STATS_ENABLED", "1")
        .env("TOKENLESS_REWRITE_TIMEOUT_MS", "1500")
        .process_group(0);
    let started = Instant::now();
    let mut outer = compress.spawn().unwrap();
    outer
        .stdin
        .take()
        .unwrap()
        .write_all(stalled_git_request().as_bytes())
        .unwrap();
    let child = rewrite_child_of(outer.id());
    // Past reading its request, the child waits on the lock.
    std::thread::sleep(Duration::from_millis(300));
    // As the SDK and AW do at their limits, end only the group of `compress`.
    // SAFETY: `compress` leads its own group, which holds nothing of the test's.
    unsafe { libc::killpg(outer.id() as libc::pid_t, libc::SIGKILL) };
    outer.wait().unwrap();
    let deadline = started + Duration::from_secs(4);
    while !process_gone(child) {
        if Instant::now() > deadline {
            // SAFETY: the child leads its own group, which the test started.
            unsafe { libc::killpg(child, libc::SIGKILL) };
            panic!("rewrite child {child} outlived its deadline after compress was killed");
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    if let Ok(pid) = std::fs::read_to_string(&pid_file) {
        let pid: libc::pid_t = pid.trim().parse().unwrap();
        assert!(
            process_gone(pid),
            "stalled git {pid} survived its rewrite child"
        );
    }
    drop(lock);
}

#[test]
#[cfg(unix)]
fn rewrite_child_ends_at_its_deadline_while_its_response_cannot_be_written() {
    use std::io::{Read as _, Write as _};
    use std::os::unix::process::{CommandExt as _, ExitStatusExt as _};
    use std::time::{Duration, Instant};

    let (fixture, mut compress, _pid_file) = compress_behind_stalled_git();
    // RTK takes the `.claude` directory as the project root without asking
    // `git`, so the rewrite returns at once and the response write blocks.
    std::fs::create_dir(fixture.root.join("workspace/.claude")).unwrap();
    // Held open, so the write blocks instead of failing.
    let (_stdout_reader, writer) = full_pipe();
    compress
        .arg("--rewrite-child")
        .env("TOKENLESS_REWRITE_TIMEOUT_MS", "1500")
        .process_group(0)
        .stdout(writer);
    let started = Instant::now();
    let mut child = compress.spawn().unwrap();
    drop(compress);
    child
        .stdin
        .take()
        .unwrap()
        .write_all(stalled_git_request().as_bytes())
        .unwrap();
    let status = loop {
        if let Some(status) = child.try_wait().unwrap() {
            break status;
        }
        if started.elapsed() > Duration::from_secs(10) {
            let _ = child.kill();
            panic!("the rewrite child still blocks writing its response after 10 s");
        }
        std::thread::sleep(Duration::from_millis(20));
    };
    let elapsed = started.elapsed();
    let mut stderr = String::new();
    child
        .stderr
        .take()
        .unwrap()
        .read_to_string(&mut stderr)
        .unwrap();
    assert_eq!(status.signal(), Some(libc::SIGKILL), "{status:?}: {stderr}");
    assert!(
        (Duration::from_millis(1500)..Duration::from_secs(5)).contains(&elapsed),
        "{elapsed:?}: {stderr}"
    );
    assert!(
        stderr.contains("Error: RTK rewrite timed out after 1500 ms"),
        "{stderr}"
    );
}

#[test]
fn rtk_subcommand_forwards_help_and_version_flags() {
    let output = tokenless_bin().args(["rtk", "--version"]).output().unwrap();
    assert!(output.status.success());
    assert!(String::from_utf8_lossy(&output.stdout).starts_with("rtk "));

    // Usage names the embedding command, so pasted hints stay runnable.
    let output = tokenless_bin().args(["rtk", "--help"]).output().unwrap();
    assert!(output.status.success());
    assert!(String::from_utf8_lossy(&output.stdout).contains("Usage: tokenless rtk"));
}

#[test]
fn rtk_subcommand_consumes_the_option_terminator_before_the_command() {
    // The marker is consumed instead of forwarded: RTK would execute it as a
    // program and exit 127.
    let output = tokenless_bin()
        .args(["rtk", "--", "--version"])
        .output()
        .unwrap();
    assert!(output.status.success(), "{output:?}");
    assert!(String::from_utf8_lossy(&output.stdout).starts_with("rtk "));

    let output = tokenless_bin()
        .args(["rtk", "--", "--help"])
        .output()
        .unwrap();
    assert!(output.status.success(), "{output:?}");
    assert!(String::from_utf8_lossy(&output.stdout).contains("Usage: tokenless rtk"));

    // A delimiter with no command is not a program: RTK reports the same
    // missing-command error as an empty command line.
    let bare = tokenless_bin().args(["rtk"]).output().unwrap();
    let marked = tokenless_bin().args(["rtk", "--"]).output().unwrap();
    assert_eq!(marked.status.code(), bare.status.code());
    assert_eq!(marked.stderr, bare.stderr);

    // The delimiter no longer blocks RTK's fallback: an unknown program fails
    // the same way with and without it.
    let missing = format!("tokenless-missing-{}", std::process::id());
    let bare = tokenless_bin()
        .args(["rtk", missing.as_str()])
        .output()
        .unwrap();
    let marked = tokenless_bin()
        .args(["rtk", "--", missing.as_str()])
        .output()
        .unwrap();
    assert!(!bare.status.success(), "{bare:?}");
    assert_eq!(marked.status.code(), bare.status.code());
    assert_eq!(marked.stderr, bare.stderr);
}

#[test]
#[cfg(unix)]
fn rtk_subcommand_runs_the_same_command_with_and_without_the_marker() {
    let dir = tempfile::tempdir().unwrap();
    std::fs::create_dir(dir.path().join("nested")).unwrap();
    std::fs::write(dir.path().join("note.txt"), "x").unwrap();

    // `--` selects the same command as naming it directly.
    let direct = tokenless_bin()
        .args(["rtk", "ls"])
        .arg(dir.path())
        .output()
        .unwrap();
    let marked = tokenless_bin()
        .args(["rtk", "--", "ls"])
        .arg(dir.path())
        .output()
        .unwrap();
    assert!(direct.status.success(), "{direct:?}");
    assert_eq!(marked.status.code(), direct.status.code(), "{marked:?}");
    assert_eq!(marked.stdout, direct.stdout);
    assert!(!marked.stdout.is_empty());

    // The delimiter may follow RTK's pre-command options.
    let output = tokenless_bin()
        .args(["rtk", "-v", "--", "ls"])
        .arg(dir.path())
        .output()
        .unwrap();
    assert!(output.status.success(), "{output:?}");
    assert_eq!(output.stdout, direct.stdout);

    // A delimiter after the command belongs to the command.
    let output = tokenless_bin()
        .args(["rtk", "run", "--", "echo", "hi"])
        .output()
        .unwrap();
    assert!(output.status.success(), "{output:?}");
    assert_eq!(String::from_utf8_lossy(&output.stdout), "hi\n");
}

#[test]
fn compress_exit_contract_rejects_v1_and_operation_failures() {
    let v1 = r#"{"protocol_version":1,"content":"x","agent_id":"a","seam":"post_tool"}"#;
    let output = spawn_with_stdin(&mut tokenless_bin(), &["compress"], v1);
    assert_eq!(output.status.code(), Some(2));
    assert!(output.stdout.is_empty());

    for version in [1, 3] {
        let mut request: serde_json::Value = serde_json::from_str(&post_tool_request_json(
            "original output",
            false,
            "version-mismatch",
        ))
        .unwrap();
        request["protocol_version"] = serde_json::json!(version);
        let output = spawn_with_stdin(&mut tokenless_bin(), &["compress"], &request.to_string());
        assert_eq!(output.status.code(), Some(2));
        assert!(output.stdout.is_empty());
        assert!(
            String::from_utf8_lossy(&output.stderr)
                .contains(&format!("unsupported protocol_version {version}"))
        );
    }

    let unauthorized = serde_json::json!({
        "protocol_version": 2,
        "operation": "retrieve",
        "attribution": {"agent_id": "integration-agent"},
        "input": {
            "hash_or_marker": "0123456789abcdef01234567",
            "visible_markers": []
        }
    });
    let output = spawn_with_stdin(
        &mut tokenless_bin(),
        &["compress"],
        &unauthorized.to_string(),
    );
    assert_eq!(output.status.code(), Some(1));
    assert!(output.stdout.is_empty());

    let post_tool = post_tool_request_json(
        &serde_json::json!({"records": [{"value": "x".repeat(2000)}]}).to_string(),
        true,
        "database-error",
    );
    let output = spawn_with_stdin(
        tokenless_bin()
            .env("TOKENLESS_DATA_DIR", "relative/data")
            .env("TOKENLESS_STATS_ENABLED", "0"),
        &["compress"],
        &post_tool,
    );
    assert_eq!(output.status.code(), Some(1));
    assert!(output.stdout.is_empty());
}

#[test]
fn mcp_command_is_absent() {
    let output = tokenless_bin().args(["mcp", "serve"]).output().unwrap();
    assert_ne!(output.status.code(), Some(0));
    assert!(String::from_utf8_lossy(&output.stderr).contains("unrecognized subcommand"));
}

/// Regression for GH-2838: a short payload with real token savings must
/// pass through unchanged by default, matching the adapter hooks' shared
/// 500-character minimum instead of being TOON-encoded.
#[test]
fn compress_toon_short_payload_passes_through_by_default() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    let input = r#"{"a":"short"}"#;
    assert!(input.chars().count() < MIN_TOON_CHARS);

    let output = run_compress_toon(&fixture, input, "1", "toon-min-skip", &[]);
    assert!(
        output.status.success(),
        "compress-toon failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    // Byte-for-byte contract: stdout must equal the input payload with no
    // bytes added or stripped (in particular no appended trailing LF), so
    // automation can detect passthrough by comparing stdout with the input.
    let emitted = String::from_utf8(output.stdout).unwrap();
    assert_eq!(
        emitted, input,
        "payloads under the minimum must pass through byte-for-byte"
    );
    // Legitimate trailing whitespace must survive the gate too: a trailing
    // LF in the input must neither be stripped nor doubled.
    let input_lf = format!("{input}\n");
    let output = run_compress_toon(&fixture, &input_lf, "1", "toon-min-skip-lf", &[]);
    assert!(
        output.status.success(),
        "compress-toon failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let emitted = String::from_utf8(output.stdout).unwrap();
    assert_eq!(
        emitted, input_lf,
        "passthrough must preserve a trailing newline byte-for-byte"
    );

    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        stderr.contains("TOON minimum") && stderr.contains("skipping encoding"),
        "expected the minimum-length skip note on stderr, got {stderr:?}"
    );

    // Skipped payloads record no stats, same as no-savings runs; the
    // recorder database is never created when nothing was recorded.
    let stats_db = fixture.data_dir.join("stats.db");
    if stats_db.exists() {
        let recorder = StatsRecorder::new(stats_db).unwrap();
        let records = recorder.records_by_session("toon-min-skip", None).unwrap();
        assert!(records.is_empty());
    }
}

/// `--min-toon-chars 0` restores the pre-gate behavior for callers that
/// explicitly want short payloads encoded.
#[test]
fn compress_toon_min_chars_zero_encodes_short_payload() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    let input = r#"{"a":"short"}"#;

    let output = run_compress_toon(
        &fixture,
        input,
        "1",
        "toon-min-force",
        &["--min-toon-chars", "0"],
    );
    assert!(
        output.status.success(),
        "compress-toon --min-toon-chars 0 failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    // Encoded output is emitted byte-for-byte as well: the TOON text is
    // already trimmed by the runtime, so no trailing LF is appended.
    let emitted = String::from_utf8(output.stdout).unwrap();
    assert_ne!(emitted, input, "min-chars 0 must encode a saving payload");
    assert_eq!(emitted, "a: short", "expected TOON object encoding");
}

/// 40 uniform records keyed by ID. TOON spec v4.4 encodes this shape as a
/// keyed tabular map, which is shorter than compact JSON; 0.5.0 expanded every
/// entry into an indented block and never reached the encoder.
fn keyed_record_map(ratio: &str) -> String {
    let entries = (0..40)
        .map(|index| {
            let ratio = if index == 3 { ratio } else { "0.5" };
            format!(r#""u{index}":{{"name":"user{index}","active":true,"ratio":{ratio}}}"#)
        })
        .collect::<Vec<_>>()
        .join(",");
    format!(r#"{{"users":{{{entries}}}}}"#)
}

/// TOON's numeric domain is narrower than JSON's. Spec v4.4 brought keyed
/// object maps inside the size gate, so the direct `compress-toon` entry has to
/// apply the same fidelity gate the PostTool JSON domain applies instead of
/// silently writing `1e-400` as the integer `0`.
#[test]
fn compress_toon_keeps_original_json_when_numbers_would_not_survive() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };

    // Control: the same shape without an offending literal is still encoded,
    // so the passthroughs below are the numeric gate and not a size accident.
    let clean = keyed_record_map("0.5");
    let output = run_compress_toon(&fixture, &clean, "1", "toon-numeric-clean", &[]);
    assert!(
        output.status.success(),
        "compress-toon failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let encoded = String::from_utf8(output.stdout).unwrap();
    assert!(
        encoded.starts_with("users[40:]{name,active,ratio}:"),
        "expected a keyed tabular map, got {encoded:?}"
    );

    // `1e-400` is caught by the literal scan; `-0.0` and `1e3` survive the
    // scan and are caught by the decode round trip, which sees the lost sign
    // and the float-to-integer type change.
    for ratio in ["1e-400", "-0.0", "1e3"] {
        let input = keyed_record_map(ratio);
        let output = run_compress_toon(&fixture, &input, "1", "toon-numeric-lossy", &[]);
        assert!(
            output.status.success(),
            "compress-toon failed for ratio {ratio}: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        let emitted = String::from_utf8(output.stdout).unwrap();
        assert_eq!(
            emitted, input,
            "ratio {ratio} must pass through byte-for-byte"
        );
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            stderr.contains("cannot retain") && stderr.contains("skipping encoding"),
            "expected the numeric skip note for ratio {ratio}, got {stderr:?}"
        );
    }

    // A declined payload books no savings, same as the length gate.
    let stats_db = fixture.data_dir.join("stats.db");
    if stats_db.exists() {
        let recorder = StatsRecorder::new(stats_db).unwrap();
        let records = recorder
            .records_by_session("toon-numeric-lossy", None)
            .unwrap();
        assert!(records.is_empty());
    }
}

/// Regression for GH-13451: `serde_json` can format an out-of-range integer's
/// f64 approximation with the same decimal value (`10^39` becomes `1e39`).
/// That spelling match must not allow the integer-to-float coercion through.
#[test]
fn compress_toon_rejects_out_of_range_integer_approximations() {
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };
    for literal in [
        "1000000000000000000000000000000000000000",
        "-1000000000000000000000000000000000000000",
        "18446744073709551616",
        "-9223372036854775809",
    ] {
        let input = format!("{{\"n\":{literal},\"pad\":\"{}\"}}\n", "q".repeat(600));
        let output = run_compress_toon(
            &fixture,
            &input,
            "1",
            "toon-large-integer-float-roundtrip",
            &["--min-toon-chars", "0"],
        );
        assert!(
            output.status.success(),
            "compress-toon failed for {literal}: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert_eq!(
            String::from_utf8(output.stdout).unwrap(),
            input,
            "out-of-range integer {literal} must pass through byte-for-byte"
        );
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            stderr.contains("TOON cannot retain this JSON payload exactly")
                && stderr.contains("skipping encoding"),
            "expected the fidelity diagnostic for {literal}, got {stderr:?}"
        );
    }

    // GH-13451 control: integers inside `u64` must still be encoded and decode
    // exactly, including values that need more than f64's 53-bit precision.
    let control_literal = "9007199254740993";
    let control_input = format!(
        "{{\"n\":{control_literal},\"pad\":\"{}\"}}\n",
        "q".repeat(600)
    );
    let output = run_compress_toon(
        &fixture,
        &control_input,
        "1",
        "toon-large-integer-control",
        &["--min-toon-chars", "0"],
    );
    assert!(
        output.status.success(),
        "compress-toon control failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let encoded = String::from_utf8(output.stdout).unwrap();
    assert_ne!(encoded, control_input, "control must exercise TOON");
    let output = spawn_with_stdin(&mut fixture.command(), &["decompress-toon"], &encoded);
    assert!(
        output.status.success(),
        "decompress-toon control failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let decoded: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(decoded["n"].as_u64(), Some(9_007_199_254_740_993));
}

/// Every advisory note on the `compress-toon` path is emitted after the payload
/// and through a write whose failure is discarded. `eprintln!` panics when the
/// write fails, so stderr redirected to a full filesystem used to turn a
/// documented "exit 0, original JSON on stdout" passthrough into exit code 101
/// with an empty stdout.
#[test]
fn compress_toon_passthrough_survives_an_unwritable_stderr() {
    // `/dev/full` accepts the write and then reports ENOSPC, which is what a
    // full log filesystem looks like to the process. Nothing portable
    // reproduces it, so hosts without the device skip the case.
    let dev_full = std::path::Path::new("/dev/full");
    if !dev_full.exists() {
        return;
    }
    let fixture = match TempDataDir::new() {
        Some(fixture) => fixture,
        None => return,
    };

    // One case per advisory note. Each payload is a documented passthrough, so
    // stdout has to reproduce it byte for byte whatever stderr does.
    struct Case {
        label: &'static str,
        input: String,
        args: &'static [&'static str],
        compression_enabled: &'static str,
    }
    let cases = [
        Case {
            label: "numeric gate",
            input: keyed_record_map("1e3"),
            args: &[],
            compression_enabled: "1",
        },
        Case {
            label: "length gate",
            input: r#"{"a":"short"}"#.to_owned(),
            args: &[],
            compression_enabled: "1",
        },
        Case {
            label: "no savings",
            input: "{}".to_owned(),
            args: &["--min-toon-chars", "0"],
            compression_enabled: "1",
        },
        Case {
            label: "dry run",
            input: keyed_record_map("0.5"),
            args: &[],
            compression_enabled: "0",
        },
    ];

    for case in cases {
        let stderr = std::fs::OpenOptions::new()
            .write(true)
            .open(dev_full)
            .unwrap();
        let output = fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", case.compression_enabled)
            .env("TOKENLESS_STATS_ENABLED", "1")
            .env("TOKENLESS_SLS_ENABLED", "0")
            .args([
                "compress-toon",
                "--agent-id",
                "integration-agent",
                "--session-id",
                "toon-unwritable-stderr",
            ])
            .args(case.args)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::from(stderr))
            .spawn()
            .and_then(|mut child| {
                use std::io::Write;
                child
                    .stdin
                    .take()
                    .unwrap()
                    .write_all(case.input.as_bytes())?;
                child.wait_with_output()
            })
            .unwrap();
        assert!(
            output.status.success(),
            "{}: an unwritable stderr must not fail compress-toon, got {:?}",
            case.label,
            output.status
        );
        assert_eq!(
            String::from_utf8(output.stdout).unwrap(),
            case.input,
            "{}: the payload must still reach stdout byte for byte",
            case.label
        );
    }

    // Control: with a writable stderr the notes are still there, so the cases
    // above prove the write is tolerated and not that it was dropped.
    let numeric = keyed_record_map("1e3");
    let output = run_compress_toon(&fixture, &numeric, "1", "toon-writable-stderr", &[]);
    assert!(output.status.success());
    assert!(
        String::from_utf8_lossy(&output.stderr).contains("cannot retain"),
        "the advisory note must still be printed when stderr is writable"
    );
}

#[test]
fn html_extraction_is_env_gated_and_recovers_the_original_page() {
    let temp = tempfile::tempdir().unwrap();
    let html = format!(
        "<!DOCTYPE html>\n<html><head><title>Guide</title>\
         <link rel=\"canonical\" href=\"https://example.com/guide\"><style>{}</style></head>\
         <body><nav><a href=\"/\">Home</a></nav><main><h1>Guide</h1>{}\
         <table><tr><th>Flag</th><th>Meaning</th></tr><tr><td>-v</td><td>verbose</td></tr></table>\
         <pre><code class=\"language-sh\">tokenless retrieve HASH</code></pre></main>\
         <footer>footer</footer><script>{}</script></body></html>",
        "p{margin:0}".repeat(40),
        (0..8)
            .map(|i| format!("<p>Section {i}: {}</p>", "explanatory prose ".repeat(10)))
            .collect::<String>(),
        "window.x = 1;".repeat(40)
    );
    let state = temp.path().join("data");
    // An empty value counts as unset and keeps the default; `on` is not a
    // recognised true value and disables rendering.
    for enabled in [
        None,
        Some(""),
        Some("0"),
        Some("false"),
        Some("on"),
        Some("1"),
        Some("TRUE"),
        Some("yes"),
    ] {
        let mut command = tokenless_bin();
        command
            .env("TOKENLESS_DATA_DIR", &state)
            .env_remove("TOKENLESS_STATS_DB")
            .env_remove("TOKENLESS_STASH_DB")
            .env_remove("TOKENLESS_HTML_EXTRACTION_ENABLED")
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0");
        if let Some(value) = enabled {
            command.env("TOKENLESS_HTML_EXTRACTION_ENABLED", value);
        }
        let output = spawn_with_stdin(
            &mut command,
            &["compress"],
            &build_log_request(&html, "success", "html-integration"),
        );
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        let result = &response["result"];
        assert_eq!(result["content_type"], "html");
        if matches!(enabled, Some("0") | Some("false") | Some("on")) {
            assert_eq!(result["disposition"], "passthrough");
            assert_eq!(result["output"], html);
            assert_eq!(result["stash_keys"], serde_json::json!([]));
            continue;
        }
        assert_eq!(result["disposition"], "applied");
        assert_eq!(
            result["applied_operations"],
            serde_json::json!(["html_extraction"])
        );
        assert_eq!(result["recoverability"], "retrievable");
        let rendered = result["output"].as_str().unwrap();
        assert!(rendered.len() < html.len());
        assert!(rendered.contains(
            "[HTML page rendered as Markdown; <main> only, 3 nodes outside it omitted; \
             removed 1 style. Retrieve original for the full page.]\nTitle: Guide\nURL: https://example.com/guide\n\
             # Guide\n\nSection 0: explanatory prose"
        ));
        assert!(rendered.contains("| Flag | Meaning |\n| --- | --- |\n| -v | verbose |"));
        assert!(rendered.contains("```sh\ntokenless retrieve HASH\n```"));
        assert!(!rendered.contains("Home") && !rendered.contains("window.x"));
        let hash = result["stash_keys"][0].as_str().unwrap();
        assert!(rendered.starts_with(&format!(
            "If needed, run in shell: tokenless retrieve {hash}\n"
        )));
        let retrieved = tokenless_bin()
            .env("TOKENLESS_DATA_DIR", &state)
            .env_remove("TOKENLESS_STASH_DB")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0")
            .args(["retrieve", hash])
            .output()
            .unwrap();
        assert!(retrieved.status.success());
        assert_eq!(retrieved.stdout, html.as_bytes());
    }
}

#[test]
fn html_long_code_block_is_compressed_and_recovers_the_original_page() {
    let fixture = TempDataDir::new().expect("isolated data directory");
    let run = "`".repeat(64 * 1024);
    let fence = "`".repeat(run.len() + 1);
    // Removing the script must save enough to accept the complete code block,
    // including its long fences, rather than merely returning a no-savings view.
    let html = format!(
        "<!DOCTYPE html><html><head><title>Code reference</title></head><body>\
         <p>This reference preserves code examples and their exact delimiters \
         so they can be used without changing their meaning.</p>\
         <pre><code class=\"language-sh\">a{run}b</code></pre>\
         <script>{}</script></body></html>",
        "var padding = 12345;".repeat(32 * 1024)
    );
    let mut request: serde_json::Value =
        serde_json::from_str(&build_log_request(&html, "success", "html-long-code")).unwrap();
    request["input"]["tool_name"] = "WebFetch".into();
    request["input"]["content_origin"] = "api_response".into();
    let output = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_HTML_EXTRACTION_ENABLED", "1")
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &request.to_string(),
    );
    assert!(output.status.success(), "{output:?}");
    let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    let result = &response["result"];
    assert_eq!(result["disposition"], "applied");
    assert_eq!(result["content_type"], "html");
    assert_eq!(
        result["applied_operations"],
        serde_json::json!(["html_extraction"])
    );
    assert_eq!(result["recoverability"], "retrievable");
    let rendered = result["output"].as_str().unwrap();
    assert!(rendered.contains(&format!("\n{fence}sh\na{run}b\n{fence}\n")));
    assert!(!rendered.contains("var padding"));
    assert!(rendered.len() < html.len());
    assert_eq!(result["stash_keys"].as_array().unwrap().len(), 1);
    let hash = result["stash_keys"][0].as_str().unwrap();
    let retrieved = fixture
        .command()
        .env("TOKENLESS_STATS_ENABLED", "0")
        .env("TOKENLESS_SLS_ENABLED", "0")
        .args(["retrieve", hash])
        .output()
        .unwrap();
    assert!(retrieved.status.success(), "{retrieved:?}");
    assert_eq!(retrieved.stdout, html.as_bytes());
}

#[test]
fn html_zero_rowspan_preserves_columns_and_recovers_the_page() {
    let temp = tempfile::tempdir().unwrap();
    let state = temp.path().join("data");
    let html = format!(
        "<!DOCTYPE html><html><head><title>Service inventory</title></head><body>\
         <p>This service inventory records deployment regions, service names, \
         and instance counts for the production environment.</p>\
         <table><thead><tr><th>Region</th><th>Service</th><th>Count</th></tr></thead>\
         <tbody><tr><td rowspan=\"0\">EU</td><td>api</td><td>10</td></tr>\
         <tr><td>worker</td><td>20</td></tr></tbody></table>\
         <script>{}</script></body></html>",
        "var padding = 12345; ".repeat(100)
    );
    let mut request: serde_json::Value =
        serde_json::from_str(&post_tool_request_json(&html, true, "html-zero-rowspan")).unwrap();
    request["input"]["capabilities"]["replace_with_text"] = true.into();
    let output = spawn_with_stdin(
        tokenless_bin()
            .env("TOKENLESS_DATA_DIR", &state)
            .env_remove("TOKENLESS_STATS_DB")
            .env_remove("TOKENLESS_STASH_DB")
            .env("TOKENLESS_HTML_EXTRACTION_ENABLED", "1")
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &request.to_string(),
    );
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    let result = &response["result"];
    assert_eq!(result["disposition"], "applied");
    assert_eq!(
        result["applied_operations"],
        serde_json::json!(["html_extraction"])
    );
    assert_eq!(result["recoverability"], "retrievable");
    let rendered = result["output"].as_str().unwrap();
    assert!(
        rendered.contains(
            "| Region | Service | Count |\n| --- | --- | --- |\n\
         | EU | api | 10 |\n|  | worker | 20 |"
        ),
        "{rendered}"
    );
    let hash = result["stash_keys"][0].as_str().unwrap();
    let retrieved = tokenless_bin()
        .env("TOKENLESS_DATA_DIR", &state)
        .env_remove("TOKENLESS_STASH_DB")
        .env("TOKENLESS_STATS_ENABLED", "0")
        .env("TOKENLESS_SLS_ENABLED", "0")
        .args(["retrieve", hash])
        .output()
        .unwrap();
    assert!(retrieved.status.success());
    assert_eq!(retrieved.stdout, html.as_bytes());
}

// ─────────────────────────────────────────────────────────────────────
// Fail-soft warnings must survive an unwritable stderr (fd 2 → /dev/full)
// ─────────────────────────────────────────────────────────────────────
// `eprintln!` panics when writing to stderr fails (a full filesystem
// behind redirected logs, a closed descriptor). Every warning emitted on
// a fail-soft path inside the stats, SLS and stash libraries must
// instead discard its own write error: the stats layer stays invisible
// to the compression and retrieval results.

/// Open /dev/full for a child's stderr: every write fails with ENOSPC,
/// the production shape of "stderr cannot be written".
#[cfg(target_os = "linux")]
fn dev_full() -> std::fs::File {
    std::fs::OpenOptions::new()
        .write(true)
        .open("/dev/full")
        .expect("open /dev/full")
}

#[test]
#[cfg(target_os = "linux")]
fn stats_open_warning_survives_an_unwritable_stderr() {
    let fixture = TempDataDir::new().expect("create isolated data directory");
    std::fs::create_dir_all(&fixture.data_dir).unwrap();
    std::fs::write(fixture.data_dir.join("stats.db"), "not a SQLite database").unwrap();
    let input_file = fixture.data_dir.join("response.json");
    std::fs::write(&input_file, COMPRESSIBLE_RESPONSE).unwrap();
    let baseline = fixture
        .command()
        .env("TOKENLESS_COMPRESSION_ENABLED", "1")
        .env("TOKENLESS_STATS_ENABLED", "0")
        .env("TOKENLESS_SLS_ENABLED", "0")
        .args(["compress-response", "--file"])
        .arg(&input_file)
        .output()
        .unwrap();
    assert!(baseline.status.success(), "{baseline:?}");

    let output = fixture
        .command()
        .env("TOKENLESS_COMPRESSION_ENABLED", "1")
        .env("TOKENLESS_STATS_ENABLED", "1")
        .env("TOKENLESS_SLS_ENABLED", "0")
        .args(["compress-response", "--file"])
        .arg(&input_file)
        .stderr(std::process::Stdio::from(dev_full()))
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(0), "{output:?}");
    assert_eq!(output.stdout, baseline.stdout);
}

/// A compressible response: compacting indentation yields token
/// savings, so the stats/SLS recording tail of the command runs.
#[cfg(target_os = "linux")]
const COMPRESSIBLE_RESPONSE: &str = r#"{
    "data": "value",
    "debug": "diagnostic context",
    "trace": "request trace",
    "empty_field": ""
}"#;

#[test]
#[cfg(target_os = "linux")]
fn invalid_sls_path_warning_survives_an_unwritable_stderr() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    let home = get_home_dir();
    assert!(!home.is_empty());
    // A path under the home directory is outside the /var/log/ and /tmp/
    // allow-list, so the SLS writer rejects it and warns on stderr.
    let rejected = std::path::Path::new(&home).join(".tokenless-sls-rejected.jsonl");
    let output = fixture
        .command()
        .env("TOKENLESS_COMPRESSION_ENABLED", "1")
        .env("TOKENLESS_STATS_ENABLED", "1")
        .env("TOKENLESS_SLS_ENABLED", "1")
        .env("TOKENLESS_SLS_PATH", &rejected)
        .args(["compress-response"])
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::from(dev_full()))
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child
                .stdin
                .take()
                .unwrap()
                .write_all(COMPRESSIBLE_RESPONSE.as_bytes())?;
            child.wait_with_output()
        })
        .unwrap();
    assert!(
        output.status.success(),
        "rejecting TOKENLESS_SLS_PATH must not kill the compression (exit {})",
        output.status.code().unwrap_or(-1)
    );
    let result: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert!(result.get("data").is_some());
}

#[test]
#[cfg(target_os = "linux")]
fn sls_write_error_warning_survives_an_unwritable_stderr() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    // An existing directory passes SLS path validation and the existence
    // check, but cannot be opened for append: the write-error warning.
    let directory = tempfile::tempdir().unwrap();
    let output = fixture
        .command()
        .env("TOKENLESS_COMPRESSION_ENABLED", "1")
        .env("TOKENLESS_STATS_ENABLED", "1")
        .env("TOKENLESS_SLS_ENABLED", "1")
        .env("TOKENLESS_SLS_PATH", directory.path())
        .args(["compress-response"])
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::from(dev_full()))
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child
                .stdin
                .take()
                .unwrap()
                .write_all(COMPRESSIBLE_RESPONSE.as_bytes())?;
            child.wait_with_output()
        })
        .unwrap();
    assert!(
        output.status.success(),
        "the SLS write-error warning must not kill the compression (exit {})",
        output.status.code().unwrap_or(-1)
    );
    let result: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert!(result.get("data").is_some());
}

#[test]
#[cfg(target_os = "linux")]
fn corrupt_stats_warnings_survive_an_unwritable_stderr() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    let stats_db = fixture.data_dir.join("stats.db");
    std::fs::create_dir_all(&fixture.data_dir).unwrap();
    // One valid row through the real recorder (this also creates the
    // schema the CLI's open-time migration expects):
    StatsRecorder::new(&stats_db)
        .unwrap()
        .record(&StatsRecord::new(
            OperationType::CompressResponse,
            "cli".to_string(),
            10,
            5,
            6,
            3,
        ))
        .unwrap();
    // A timestamp that does not parse exercises the now()-substitution
    // warning; an unknown operation makes a row itself corrupt and
    // exercises the skip warning.
    let conn = rusqlite::Connection::open(&stats_db).unwrap();
    conn.execute("UPDATE stats SET timestamp = 'not-a-timestamp'", [])
        .unwrap();
    conn.execute(
        "INSERT INTO stats (
            timestamp, timestamp_ns, operation, agent_id,
            before_chars, before_tokens, after_chars, after_tokens
        ) VALUES ('2026-01-01T00:00:00+00:00', 0, 'not-an-operation', 'cli', 10, 5, 6, 3)",
        [],
    )
    .unwrap();
    drop(conn);

    let mut command = fixture.command();
    command
        .env("TOKENLESS_STATS_DB", &stats_db)
        .args(["stats", "list"])
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::from(dev_full()));
    let output = command.output().unwrap();
    assert!(
        output.status.success(),
        "corrupt-row warnings must not kill `stats list` (exit {})",
        output.status.code().unwrap_or(-1)
    );
    let listing = String::from_utf8_lossy(&output.stdout);
    assert!(
        !listing.trim().is_empty(),
        "the recovered row must still be listed"
    );
}

#[cfg(unix)]
#[test]
fn retrieve_from_nonwritable_directory_after_last_writer_closes() {
    use std::os::unix::fs::PermissionsExt;

    // SAFETY: geteuid only reads the process's effective UID.
    if unsafe { libc::geteuid() } == 0 {
        return;
    }
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    std::fs::create_dir_all(&fixture.data_dir).unwrap();
    let stash = fixture.data_dir.join("stash.db");
    let writer = SqliteStore::new(&stash).unwrap();
    let payload = "read-only directory stash payload";
    let hash = writer.stash(payload).unwrap().key;
    drop(writer);

    let entries = || {
        let mut names: Vec<_> = std::fs::read_dir(&fixture.data_dir)
            .unwrap()
            .map(|entry| entry.unwrap().file_name().into_string().unwrap())
            .collect();
        names.sort_unstable();
        names
    };
    let retrieve = || {
        std::fs::set_permissions(&fixture.data_dir, std::fs::Permissions::from_mode(0o555))
            .unwrap();
        let output = fixture
            .command()
            .env("TOKENLESS_STATS_ENABLED", "0")
            .args(["retrieve", &hash])
            .output();
        std::fs::set_permissions(&fixture.data_dir, std::fs::Permissions::from_mode(0o700))
            .unwrap();
        output.unwrap()
    };

    // An older writer or an external SQLite connection leaves only the main DB.
    let legacy = rusqlite::Connection::open(&stash).unwrap();
    legacy
        .execute(
            "UPDATE stash SET payload = ? WHERE hash = ?",
            [payload, &hash],
        )
        .unwrap();
    drop(legacy);
    assert_eq!(entries(), ["stash.db"]);
    let output = retrieve();
    assert_eq!(output.status.code(), Some(1), "{output:?}");
    assert!(output.stdout.is_empty());
    assert_eq!(entries(), ["stash.db"]);

    // The updated writer retains the sidecars even for existing entries.
    drop(SqliteStore::new(&stash).unwrap());
    let original_entries = entries();
    assert_eq!(
        original_entries,
        ["stash.db", "stash.db-shm", "stash.db-wal"]
    );
    let original_stash = std::fs::read(&stash).unwrap();
    let output = retrieve();
    assert!(output.status.success(), "{output:?}");
    assert_eq!(output.stdout, payload.as_bytes());
    assert!(output.stderr.is_empty(), "{output:?}");
    assert_eq!(entries(), original_entries);
    assert_eq!(std::fs::read(&stash).unwrap(), original_stash);
}

#[cfg(unix)]
#[test]
fn protocol_retrieve_reads_only_visible_unexpired_entries_from_read_only_stash() {
    use std::os::unix::fs::PermissionsExt;

    let fixture = TempDataDir::new().expect("create isolated data directory");
    std::fs::create_dir_all(&fixture.data_dir).unwrap();
    let path = fixture.data_dir.join("stash.db");
    let payload = "read-only protocol payload";
    let store = SqliteStore::new(&path).unwrap();
    let hash = store.stash(payload).unwrap().key;
    let expired = "bbbbbbbbbbbbbbbbbbbbbbbb";
    rusqlite::Connection::open(&path)
        .unwrap()
        .execute(
            "INSERT INTO stash(hash, payload, expires_at) VALUES (?, 'expired', 0)",
            [expired],
        )
        .unwrap();
    drop(store);
    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o400)).unwrap();

    let retrieve = |key: &str, visible: &[&str]| {
        let request = serde_json::json!({
            "protocol_version": 2,
            "operation": "retrieve",
            "attribution": {"agent_id": "integration-agent"},
            "input": {"hash_or_marker": key, "visible_markers": visible}
        });
        spawn_with_stdin(
            fixture.command().env("TOKENLESS_STATS_ENABLED", "0"),
            &["compress"],
            &request.to_string(),
        )
    };
    let output = retrieve(&hash, &[&hash]);
    assert!(output.status.success(), "{output:?}");
    let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["result"]["payload"], payload);
    for (output, message) in [
        (retrieve(&hash, &[]), "not authorized by a visible marker"),
        (retrieve(expired, &[expired]), "no stashed payload"),
    ] {
        assert_eq!(output.status.code(), Some(1), "{output:?}");
        assert!(output.stdout.is_empty());
        assert!(String::from_utf8_lossy(&output.stderr).contains(message));
    }
    assert_eq!(path.metadata().unwrap().permissions().mode() & 0o777, 0o400);
}

#[test]
fn retrieve_leaves_the_stash_unchanged_when_stats_are_unavailable() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    let stash_db = fixture.data_dir.join("stash.db");
    let stats_db = fixture.data_dir.join("stats.db");
    std::fs::create_dir_all(&fixture.data_dir).unwrap();
    std::fs::write(&stats_db, b"invalid SQLite file").unwrap();
    let payload = "read-only stash payload";
    let store = SqliteStore::new(&stash_db).unwrap();
    let hash = store.stash(payload).unwrap().key;
    let conn = rusqlite::Connection::open(&stash_db).unwrap();
    conn.execute(
        "INSERT INTO stash(hash, payload, expires_at)
         VALUES ('bbbbbbbbbbbbbbbbbbbbbbbb', 'expired-payload', 0)",
        [],
    )
    .unwrap();
    drop(conn);
    drop(store);
    let original_stash = std::fs::read(&stash_db).unwrap();

    let output = fixture
        .command()
        .env("TOKENLESS_STATS_ENABLED", "1")
        .args(["retrieve", &hash])
        .output()
        .unwrap();
    assert!(output.status.success(), "{output:?}");
    assert_eq!(output.stdout.as_slice(), payload.as_bytes());
    assert!(output.stderr.is_empty(), "{output:?}");
    assert_eq!(std::fs::read(&stash_db).unwrap(), original_stash);
}

#[test]
fn retrieve_with_rejected_stats_override_keeps_captured_output_clean() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    std::fs::create_dir_all(&fixture.data_dir).unwrap();
    let writer = SqliteStore::new(fixture.data_dir.join("stash.db")).unwrap();
    let payload = "payload despite a rejected stats override";
    let hash = writer.stash(payload).unwrap().key;
    drop(writer);

    let output = fixture
        .command()
        .env("TOKENLESS_STATS_ENABLED", "1")
        .env("TOKENLESS_STATS_DB", "relative-stats.db")
        .args(["retrieve", &hash])
        .output()
        .unwrap();
    assert!(output.status.success(), "{output:?}");
    assert_eq!(output.stdout, payload.as_bytes());
    assert!(output.stderr.is_empty(), "{output:?}");
    assert!(fixture.data_dir.join("stats.db").is_file());
}

// ─────────────────────────────────────────────────────────────────────
// A fatal error must keep the exit code `run()` chose (fd 2 → /dev/full)
// ─────────────────────────────────────────────────────────────────────
// The status is the machine-readable verdict a caller reads - 2 for
// rejected input, 1 for an operation failure - and the `Error:` line is
// only its detail. `eprintln!` panics when stderr cannot be written, and
// a panic on the fatal path replaced that verdict with 101.

/// Run `tokenless compress` on `input` with the given extra environment
/// and fd 2 bound to `stderr`, returning the exit code and stderr bytes.
#[cfg(target_os = "linux")]
fn compress_with_stderr(
    input: &[u8],
    env: &[(&str, &str)],
    stderr: std::process::Stdio,
) -> (Option<i32>, Vec<u8>) {
    let mut command = tokenless_bin();
    command
        .env("TOKENLESS_STATS_ENABLED", "0")
        .env("TOKENLESS_SLS_ENABLED", "0")
        .arg("compress")
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(stderr);
    for (key, value) in env {
        command.env(key, value);
    }
    let output = command
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child.stdin.take().unwrap().write_all(input)?;
            child.wait_with_output()
        })
        .unwrap();
    (output.status.code(), output.stderr)
}

/// Rejected input answers 2 whether or not the detail reaches the caller:
/// an unsupported protocol version carries no content to echo, so `run()`
/// rejects it before any compression work.
#[test]
#[cfg(target_os = "linux")]
fn rejected_input_keeps_its_exit_code_with_an_unwritable_stderr() {
    let input =
        br#"{"protocol_version":1,"content":"x","agent_id":"a","seam":"post_tool"}"#.as_slice();

    let (writable_code, writable_stderr) =
        compress_with_stderr(input, &[], std::process::Stdio::piped());
    assert_eq!(writable_code, Some(2), "documented rejected-input code");
    assert!(
        writable_stderr.starts_with(b"Error: "),
        "the detail is still printed when stderr accepts it: {}",
        String::from_utf8_lossy(&writable_stderr)
    );

    let (unwritable_code, _) =
        compress_with_stderr(input, &[], std::process::Stdio::from(dev_full()));
    assert_eq!(
        unwritable_code, writable_code,
        "an unwritable stderr must not replace the exit code with 101"
    );
}

/// An operation failure answers 1 on the same shape: a retrieve needs the
/// stash and a relative `TOKENLESS_DATA_DIR` is not a trusted state root.
#[test]
#[cfg(target_os = "linux")]
fn operation_failure_keeps_its_exit_code_with_an_unwritable_stderr() {
    let input = br#"{"protocol_version":2,"operation":"retrieve","attribution":{"agent_id":"a"},"input":{"hash_or_marker":"0123456789abcdef01234567","visible_markers":[]}}"#.as_slice();
    let env = [("TOKENLESS_DATA_DIR", "relative/data")];

    let (writable_code, writable_stderr) =
        compress_with_stderr(input, &env, std::process::Stdio::piped());
    assert_eq!(writable_code, Some(1), "documented operation-failure code");
    assert!(
        writable_stderr.starts_with(b"Error: "),
        "the detail is still printed when stderr accepts it: {}",
        String::from_utf8_lossy(&writable_stderr)
    );

    let (unwritable_code, _) =
        compress_with_stderr(input, &env, std::process::Stdio::from(dev_full()));
    assert_eq!(
        unwritable_code, writable_code,
        "an unwritable stderr must not replace the exit code with 101"
    );
}

// ─────────────────────────────────────────────────────────────────────
// Success-path stdout writes must not panic when the write fails
// ─────────────────────────────────────────────────────────────────────
// `println!`/`print!` panic on a write error, so a command whose work was
// already done answered 101 with a panic message on stderr instead of the
// status it had earned - a full filesystem behind a redirect, or a consumer
// that stopped reading (`tokenless stats list | head -1`). The policy is the
// one ktuner settled for the same shape: a broken pipe means the consumer
// left while the work was finished, so the command ends gracefully and keeps
// its exit code; any other write error is an operation failure (code 1)
// reported through the CLI's normal error channel.

/// A child's stdout whose read end is already closed: every write answers
/// EPIPE, the deterministic shape of a consumer that stopped reading.
#[cfg(target_os = "linux")]
fn closed_pipe_stdout() -> std::process::Stdio {
    use std::os::unix::io::FromRawFd;
    let mut fds = [0i32; 2];
    assert_eq!(unsafe { libc::pipe(fds.as_mut_ptr()) }, 0, "pipe");
    assert_eq!(unsafe { libc::close(fds[0]) }, 0, "close the read end");
    unsafe { std::process::Stdio::from_raw_fd(fds[1]) }
}

/// The listing command: a success path whose whole job is one stdout write.
#[test]
#[cfg(target_os = "linux")]
fn stats_list_ends_gracefully_when_the_consumer_stopped_reading() {
    let Some(fixture) = TempStatsDb::new() else {
        return;
    };
    let output = fixture
        .command()
        .env("TOKENLESS_SLS_ENABLED", "0")
        .args(["stats", "list"])
        .stdout(closed_pipe_stdout())
        .stderr(std::process::Stdio::piped())
        .output()
        .unwrap();
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert_eq!(
        output.status.code(),
        Some(0),
        "a broken pipe is a pipeline condition, not a failure: {stderr}"
    );
    assert!(!stderr.contains("panicked"), "{stderr}");
}

/// A full filesystem behind a redirect is not a pipeline condition: the
/// command reports an operation failure through the normal error channel.
#[test]
#[cfg(target_os = "linux")]
fn stats_list_maps_an_unwritable_stdout_to_an_operation_error() {
    let Some(fixture) = TempStatsDb::new() else {
        return;
    };
    let output = fixture
        .command()
        .env("TOKENLESS_SLS_ENABLED", "0")
        .args(["stats", "list"])
        .stdout(std::process::Stdio::from(dev_full()))
        .stderr(std::process::Stdio::piped())
        .output()
        .unwrap();
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert_eq!(output.status.code(), Some(1), "{stderr}");
    assert!(
        stderr.starts_with("Error: Failed to write output:"),
        "{stderr}"
    );
    assert!(!stderr.contains("panicked"), "{stderr}");
}

/// The payload path: a healthy run emits the compressed output byte-exact (the
/// writer appends no LF any more), and an unwritable stdout becomes an
/// operation error instead of a panic.
#[test]
#[cfg(target_os = "linux")]
fn compress_response_maps_an_unwritable_stdout_to_an_operation_error() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    let run = |stdout: std::process::Stdio| {
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0")
            .arg("compress-response")
            .stdin(std::process::Stdio::piped())
            .stdout(stdout)
            .stderr(std::process::Stdio::piped())
            .spawn()
            .and_then(|mut child| {
                use std::io::Write;
                child
                    .stdin
                    .take()
                    .unwrap()
                    .write_all(COMPRESSIBLE_RESPONSE.as_bytes())?;
                child.wait_with_output()
            })
            .unwrap()
    };

    // Control: the healthy run wrote its payload through the same writer the
    // unwritable run below exercises. `compress-response` is byte-exact, so the
    // single trailing LF `println!` used to append is part of what this checks
    // is gone - the assertion follows the emitted bytes, not the old newline.
    let healthy = run(std::process::Stdio::piped());
    assert!(healthy.status.success(), "{healthy:?}");
    assert!(!healthy.stdout.is_empty(), "no payload was written");
    assert!(
        !healthy.stdout.ends_with(b"\n"),
        "the payload is emitted byte-exact, so the writer appends no LF: {}",
        String::from_utf8_lossy(&healthy.stdout)
    );

    let full = run(std::process::Stdio::from(dev_full()));
    let stderr = String::from_utf8_lossy(&full.stderr);
    assert_eq!(full.status.code(), Some(1), "{stderr}");
    assert!(
        stderr.starts_with("Error: Failed to write output:"),
        "{stderr}"
    );
    assert!(!stderr.contains("panicked"), "{stderr}");
}

/// A prompt is a stdout write too: it must reach the terminal ahead of the
/// stdin read that follows it, and its failure must not leave the command
/// blocked on input nobody will answer.
#[test]
#[cfg(target_os = "linux")]
fn stats_clear_prompt_maps_an_unwritable_stdout_to_an_operation_error() {
    let Some(fixture) = TempStatsDb::new() else {
        return;
    };
    let output = fixture
        .command()
        .env("TOKENLESS_SLS_ENABLED", "0")
        .args(["stats", "clear"])
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::from(dev_full()))
        .stderr(std::process::Stdio::piped())
        .output()
        .unwrap();
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert_eq!(output.status.code(), Some(1), "{stderr}");
    assert!(!stderr.contains("panicked"), "{stderr}");
}

/// The EPIPE shape of the same prompt, and the reason it is not covered by the
/// graceful broken-pipe policy: a consumer that stopped reading means the
/// destructive question was never asked, so the command must fail before it
/// waits on stdin - and before it clears anything. Swallowing the broken pipe
/// here reported an undelivered prompt as delivered: the command blocked on the
/// read, then cleared every record and exited 0 with an empty stderr.
#[test]
#[cfg(target_os = "linux")]
fn stats_clear_prompt_fails_without_clearing_when_the_consumer_stopped_reading() {
    let Some(fixture) = TempStatsDb::new() else {
        return;
    };
    let mut child = fixture
        .command()
        .env("TOKENLESS_SLS_ENABLED", "0")
        .args(["stats", "clear"])
        .stdin(std::process::Stdio::piped())
        .stdout(closed_pipe_stdout())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .unwrap();
    // Park the answer in the pipe, so a command that still waits on stdin would
    // read it, clear the records and exit 0. A write error only means the child
    // had already given up on the prompt and exited.
    {
        use std::io::Write;
        let _ = child.stdin.as_mut().unwrap().write_all(b"y\n");
    }
    let output = child.wait_with_output().unwrap();

    let stderr = String::from_utf8_lossy(&output.stderr);
    assert_eq!(
        output.status.code(),
        Some(1),
        "an undelivered confirmation prompt must not be reported as success: {stderr}"
    );
    assert!(
        stderr.starts_with("Error: Failed to write output:"),
        "{stderr}"
    );
    assert!(stderr.contains("Broken pipe"), "{stderr}");
    assert!(!stderr.contains("panicked"), "{stderr}");

    // The destructive action never ran: the record the fixture wrote is still
    // in the database.
    let recorder = StatsRecorder::new(&fixture.path).unwrap();
    assert_eq!(
        recorder.count().unwrap(),
        1,
        "records were cleared behind a prompt nobody saw"
    );
    assert!(
        recorder.record_by_id(fixture.record_id).unwrap().is_some(),
        "the fixture record was cleared behind a prompt nobody saw"
    );
}

#[test]
#[cfg(target_os = "linux")]
fn stats_clear_requires_explicit_yes_when_stdout_is_closed_at_startup() {
    use std::io::Write as _;
    use std::process::Stdio;

    let fixture = TempStatsDb::new().expect("seed a private statistics database");
    let mut child = Command::new("sh")
        .args(["-c", r#"exec "$1" stats clear 1>&-"#, "sh"])
        .arg(fixture.command().get_program())
        .env("TOKENLESS_STATS_DB", &fixture.path)
        .env("TOKENLESS_SLS_ENABLED", "0")
        .stdin(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let _ = child.stdin.take().unwrap().write_all(b"y\n");
    let output = child.wait_with_output().unwrap();
    let stderr = String::from_utf8_lossy(&output.stderr);

    let recorder = StatsRecorder::new(&fixture.path).unwrap();
    assert!(
        recorder.record_by_id(fixture.record_id).unwrap().is_some(),
        "an unseen prompt must preserve the seeded record (status: {}, stderr: {stderr})",
        output.status
    );
    assert_eq!(output.status.code(), Some(1), "{stderr}");
    assert!(stderr.contains("use --yes for automation"), "{stderr}");

    let forced = fixture
        .command()
        .args(["stats", "clear", "--yes"])
        .stdin(Stdio::null())
        .output()
        .unwrap();
    assert!(forced.status.success(), "{forced:?}");
    assert_eq!(recorder.count().unwrap(), 0);
}

/// A response above the 500-character TOON minimum, so `compress-toon`
/// actually encodes it instead of taking the passthrough branch.
#[cfg(target_os = "linux")]
fn toon_encodable_response() -> String {
    let rows: Vec<String> = (0..24)
        .map(|index| format!(r#"{{"id":{index},"name":"row-{index}","note":"padding-{index}"}}"#))
        .collect();
    format!(r#"{{"rows":[{}]}}"#, rows.join(","))
}

/// The byte-exact writers share the policy: `compress-toon` reproduces its
/// payload verbatim, and by the time it is written the encoding is done, so a
/// consumer that left is a pipeline condition rather than a failed command.
#[test]
#[cfg(target_os = "linux")]
fn compress_toon_ends_gracefully_when_the_consumer_stopped_reading() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    let payload = toon_encodable_response();
    let run = |stdout: std::process::Stdio| {
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0")
            .arg("compress-toon")
            .stdin(std::process::Stdio::piped())
            .stdout(stdout)
            .stderr(std::process::Stdio::piped())
            .spawn()
            .and_then(|mut child| {
                use std::io::Write;
                child.stdin.take().unwrap().write_all(payload.as_bytes())?;
                child.wait_with_output()
            })
            .unwrap()
    };

    // Control: the healthy run still emits the byte-exact body, with no LF the
    // detection contract does not expect.
    let healthy = run(std::process::Stdio::piped());
    let stderr = String::from_utf8_lossy(&healthy.stderr);
    assert!(healthy.status.success(), "{stderr}");
    assert!(!healthy.stdout.is_empty(), "no body was written");

    let closed = run(closed_pipe_stdout());
    let stderr = String::from_utf8_lossy(&closed.stderr);
    assert_eq!(
        closed.status.code(),
        Some(0),
        "a broken pipe is a pipeline condition, not a failure: {stderr}"
    );
    assert!(!stderr.contains("panicked"), "{stderr}");
}

/// A full filesystem behind a redirect stays an operation failure for the
/// byte-exact writer too - the bytes never reached the consumer.
#[test]
#[cfg(target_os = "linux")]
fn compress_toon_maps_an_unwritable_stdout_to_an_operation_error() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    let payload = toon_encodable_response();
    let output = fixture
        .command()
        .env("TOKENLESS_COMPRESSION_ENABLED", "1")
        .env("TOKENLESS_STATS_ENABLED", "0")
        .env("TOKENLESS_SLS_ENABLED", "0")
        .arg("compress-toon")
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::from(dev_full()))
        .stderr(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child.stdin.take().unwrap().write_all(payload.as_bytes())?;
            child.wait_with_output()
        })
        .unwrap();
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert_eq!(output.status.code(), Some(1), "{stderr}");
    // Not `starts_with`: compress-toon may note a passthrough or no-savings
    // disposition on stderr before the write error lands.
    assert!(
        stderr.contains("Error: Failed to write output:"),
        "{stderr}"
    );
    assert!(!stderr.contains("panicked"), "{stderr}");
}

/// `retrieve` had already read the payload out of the stash when the write
/// fails, so a consumer that left must not turn a completed restore into an
/// operation error.
#[test]
#[cfg(target_os = "linux")]
fn retrieve_ends_gracefully_when_the_consumer_stopped_reading() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    let stash_db = fixture.data_dir.join("stash.db");
    let stashed_string = format!("HELLO_RETRIEVE_PIPE_{}", "X".repeat(200));
    let original = format!("{{\"s\":\"{stashed_string}\"}}");

    let compressed = fixture
        .command()
        .env("TOKENLESS_COMPRESSION_ENABLED", "1")
        .env("TOKENLESS_STATS_ENABLED", "0")
        .args([
            "compress-response",
            "--truncate-strings-at",
            "120",
            "--stash-db",
        ])
        .arg(&stash_db)
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut child| {
            use std::io::Write;
            child.stdin.take().unwrap().write_all(original.as_bytes())?;
            child.wait_with_output()
        })
        .unwrap();
    assert!(
        compressed.status.success(),
        "compress-response failed: {}",
        String::from_utf8_lossy(&compressed.stderr)
    );
    let compressed_text = String::from_utf8_lossy(&compressed.stdout);
    let marker = tokenless_ccr::extract_hash(&compressed_text)
        .expect("compressed output should contain a recovery instruction");

    let run = |stdout: std::process::Stdio| {
        fixture
            .command()
            .env("TOKENLESS_STATS_ENABLED", "0")
            .args(["retrieve", marker, "--stash-db"])
            .arg(&stash_db)
            .stdout(stdout)
            .stderr(std::process::Stdio::piped())
            .output()
            .unwrap()
    };

    // Control: the healthy restore is still byte-exact.
    let healthy = run(std::process::Stdio::piped());
    assert!(
        healthy.status.success(),
        "retrieve failed: {}",
        String::from_utf8_lossy(&healthy.stderr)
    );
    assert_eq!(healthy.stdout.as_slice(), stashed_string.as_bytes());

    let closed = run(closed_pipe_stdout());
    let stderr = String::from_utf8_lossy(&closed.stderr);
    assert_eq!(
        closed.status.code(),
        Some(0),
        "a broken pipe is a pipeline condition, not a failure: {stderr}"
    );
    assert!(!stderr.contains("panicked"), "{stderr}");
}

// ─────────────────────────────────────────────────────────────────────
// The CLI's own fail-soft notices must survive an unwritable stderr too
// ─────────────────────────────────────────────────────────────────────
// The tests above cover warnings raised inside the stats, SLS and stash
// libraries. The CLI prints notices of its own on paths that still
// succeed: a rejected database path falls back to the data directory, a
// stash that cannot be opened only disables recovery, and the no-savings,
// passthrough, dry-run and mode-mismatch notices describe a run whose
// result is already on stdout. A bare `eprintln!` panics when stderr
// cannot be written, so each of them replaced a successful exit 0 — and
// the output the caller was waiting for — with exit 101. Every test below
// first proves the notice really is on the exercised path (writable
// stderr), then re-runs the identical command with fd 2 on /dev/full and
// requires the status and the whole stdout to survive.

/// Run one command shape twice: with a writable stderr, and with fd 2 on
/// /dev/full. The writable run must succeed and print every notice in
/// `expected_notices` — otherwise the fixture no longer exercises the site
/// under test — and the /dev/full run must keep the exit status and the
/// complete stdout. `candidates` are tried in order as stdin, so a fixture
/// whose disposition sits on a token-estimate boundary can offer several
/// inputs and still fail loudly when none of them hits the path.
#[cfg(target_os = "linux")]
fn assert_notices_survive_unwritable_stderr(
    expected_notices: &[&str],
    candidates: &[String],
    configure: impl Fn(&mut Command),
) {
    let run = |stdin: &str, stderr: std::process::Stdio| -> std::process::Output {
        let mut command = tokenless_bin();
        configure(&mut command);
        command
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(stderr)
            .spawn()
            .and_then(|mut child| {
                use std::io::Write as _;
                child.stdin.take().unwrap().write_all(stdin.as_bytes())?;
                child.wait_with_output()
            })
            .unwrap()
    };

    let mut selected = None;
    for candidate in candidates {
        let baseline = run(candidate, std::process::Stdio::piped());
        let stderr = String::from_utf8_lossy(&baseline.stderr);
        assert!(
            baseline.status.success(),
            "the fixture must succeed with a writable stderr (exit {}): {stderr}",
            baseline.status.code().unwrap_or(-1)
        );
        if expected_notices
            .iter()
            .all(|notice| stderr.contains(notice))
        {
            selected = Some((candidate.as_str(), baseline));
            break;
        }
    }
    let (stdin, baseline) = selected.unwrap_or_else(|| {
        panic!("no candidate stdin printed all of {expected_notices:?}; the fixture needs updating")
    });
    assert!(
        !baseline.stdout.is_empty(),
        "the fixture must produce a result on stdout"
    );

    let unwritable = run(stdin, std::process::Stdio::from(dev_full()));
    assert_eq!(
        unwritable.status.code(),
        Some(0),
        "an unwritable stderr must not turn the {expected_notices:?} notice into a failure"
    );
    assert_eq!(
        unwritable.stdout, baseline.stdout,
        "the successful result must survive the unwritable stderr"
    );
}

/// A tool schema whose over-cap `description` is truncated into the stash,
/// so the run writes a stash key. With the shortest name the compact
/// serialization lands on the same estimated token count as the input,
/// which takes the no-savings path and rolls that key back; longer names
/// save a token and keep it, hence the candidate list.
#[cfg(target_os = "linux")]
fn stashable_tool_schema(name: &str) -> String {
    serde_json::json!({
        "function": {
            "description": "A".repeat(257),
            "name": name,
            "parameters": {"properties": {}, "type": "object"}
        }
    })
    .to_string()
}

/// A clean, compact JSON object: `json_cleanup` has nothing to compact, so the
/// hook re-emits it byte-for-byte and reports no savings.
#[cfg(target_os = "linux")]
fn clean_json_object(keys: usize) -> String {
    const NAMES: [&str; 24] = [
        "alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta", "iota", "kappa",
        "lambda", "mu", "nu", "xi", "omicron", "pi", "rho", "sigma", "tau", "upsilon", "phi",
        "chi", "psi", "omega",
    ];
    let fields: Vec<String> = (0..keys.min(NAMES.len()))
        .map(|index| format!("\"{}\":\"{}\"", NAMES[index], index + 1))
        .collect();
    format!("{{{}}}", fields.join(","))
}

/// A stash database whose rows cannot be inserted / cannot be deleted.
/// `SqliteStore` opens it cleanly — none of its open-time statements touch
/// the blocked event — so the failure lands on the fail-soft paths that the
/// schema compressor and the CLI only warn about.
#[cfg(target_os = "linux")]
fn create_stash_db_blocking(path: &std::path::Path, event: &str) {
    create_stash_db_with_trigger(
        path,
        event,
        &format!("RAISE(ABORT, 'stash {event} blocked')"),
    );
}

#[cfg(target_os = "linux")]
fn create_stash_db_with_trigger(path: &std::path::Path, event: &str, action: &str) {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).unwrap();
    }
    let trigger = format!("block_stash_{}", event.to_lowercase());
    let conn = rusqlite::Connection::open(path).unwrap();
    conn.execute_batch(&format!(
        "CREATE TABLE stash (
             hash TEXT PRIMARY KEY,
             payload TEXT NOT NULL,
             expires_at INTEGER NOT NULL,
             generation INTEGER NOT NULL DEFAULT 0
         );
         CREATE TABLE stash_metadata(
             singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
             last_generation INTEGER NOT NULL CHECK(last_generation >= 0));
         CREATE TRIGGER {trigger} BEFORE {event} ON stash
         BEGIN SELECT {action}; END;"
    ))
    .unwrap();
}

#[cfg(target_os = "linux")]
fn standalone_stash_input(command: &str) -> String {
    if command == "compress-response" {
        let records: Vec<String> = (0..3500).map(|index| format!("k{index:06}")).collect();
        return serde_json::to_string(&records).unwrap();
    }
    serde_json::json!({
        "type": "function",
        "function": {
            "name": "lookup",
            "description": "Ordinary service response details. ".repeat(35) + "FINAL_SENTINEL",
            "parameters": {"properties": {}, "type": "object"}
        }
    })
    .to_string()
}

#[cfg(target_os = "linux")]
fn run_standalone_stash_command(
    fixture: &TempDataDir,
    command: &str,
    database: &std::path::Path,
    input: &str,
    flags: &[&str],
) -> String {
    String::from_utf8(run_standalone_stash_output(fixture, command, database, input, flags).stdout)
        .unwrap()
}

#[cfg(target_os = "linux")]
fn run_standalone_stash_output(
    fixture: &TempDataDir,
    command: &str,
    database: &std::path::Path,
    input: &str,
    flags: &[&str],
) -> std::process::Output {
    let input_path = fixture.data_dir.join("standalone-input.json");
    std::fs::write(&input_path, input).unwrap();
    let mut child = tokenless_bin();
    let output = fixture
        .configure(&mut child)
        .env("TOKENLESS_COMPRESSION_ENABLED", "1")
        .env("TOKENLESS_STATS_ENABLED", "0")
        .env("TOKENLESS_SLS_ENABLED", "0")
        .args([command, "--stash-db"])
        .arg(database)
        .arg("--file")
        .arg(input_path)
        .args(flags)
        .output()
        .unwrap();
    assert!(output.status.success(), "{:?}", output);
    output
}

#[cfg(target_os = "linux")]
fn assert_standalone_stash_failure_keeps_data(command: &str, reject_inserts: bool) {
    let fixture = TempDataDir::new().unwrap();
    std::fs::create_dir_all(&fixture.data_dir).unwrap();
    let database = fixture.data_dir.join("standalone-stash.db");
    if reject_inserts {
        create_stash_db_blocking(&database, "INSERT");
    } else {
        std::fs::write(&database, b"not a SQLite database").unwrap();
    }
    let input = standalone_stash_input(command);
    let output = run_standalone_stash_command(&fixture, command, &database, &input, &[]);
    assert_eq!(output.len(), input.len(), "{command} changed compact data");
    assert_eq!(output, input);
}

#[test]
#[cfg(target_os = "linux")]
fn standalone_stash_response_preserves_data_on_open_failure() {
    assert_standalone_stash_failure_keeps_data("compress-response", false);
}

#[test]
#[cfg(target_os = "linux")]
fn standalone_stash_response_preserves_data_on_insert_failure() {
    assert_standalone_stash_failure_keeps_data("compress-response", true);
}

#[test]
#[cfg(target_os = "linux")]
fn standalone_stash_schema_preserves_data_on_open_failure() {
    assert_standalone_stash_failure_keeps_data("compress-schema", false);
}

#[test]
#[cfg(target_os = "linux")]
fn standalone_stash_schema_preserves_data_on_insert_failure() {
    assert_standalone_stash_failure_keeps_data("compress-schema", true);
}

#[test]
#[cfg(target_os = "linux")]
fn standalone_stash_preserves_data_on_ignored_insert() {
    for command in ["compress-response", "compress-schema"] {
        let fixture = TempDataDir::new().unwrap();
        let database = fixture.data_dir.join("standalone-stash.db");
        create_stash_db_with_trigger(&database, "INSERT", "RAISE(IGNORE)");
        let input = standalone_stash_input(command);
        let output = run_standalone_stash_output(&fixture, command, &database, &input, &[]);
        assert_eq!(
            String::from_utf8(output.stdout).unwrap(),
            input,
            "{command} lost data after an ignored insert"
        );
        let stderr = String::from_utf8(output.stderr).unwrap();
        assert!(stderr.contains("stash operation(s) failed"), "{stderr}");

        let conn = rusqlite::Connection::open(&database).unwrap();
        let count: i64 = conn
            .query_row("SELECT COUNT(*) FROM stash", [], |row| row.get(0))
            .unwrap();
        let generation: i64 = conn
            .query_row("SELECT last_generation FROM stash_metadata", [], |row| {
                row.get(0)
            })
            .unwrap();
        assert_eq!(
            (count, generation),
            (0, 0),
            "{command} committed stale state"
        );
    }
}

#[test]
#[cfg(target_os = "linux")]
fn standalone_stash_schema_compacts_without_rounding_on_open_failure() {
    let fixture = TempDataDir::new().unwrap();
    std::fs::create_dir_all(&fixture.data_dir).unwrap();
    let database = fixture.data_dir.join("standalone-stash.db");
    std::fs::write(&database, b"not a SQLite database").unwrap();
    let schema = standalone_stash_input("compress-schema");
    let compact = format!(r#"{{"example":0.123456789012345678901,"schema":{schema}}}"#);
    let pretty =
        format!("{{\n  \"example\": 0.123456789012345678901,\n  \"schema\": {schema}\n}}\n");
    let output = run_standalone_stash_command(&fixture, "compress-schema", &database, &pretty, &[]);
    assert_eq!(output, compact);
}

#[test]
#[cfg(target_os = "linux")]
fn standalone_stash_schema_discards_partial_batch_and_rolls_back_owned_rows() {
    let fixture = TempDataDir::new().unwrap();
    std::fs::create_dir_all(&fixture.data_dir).unwrap();
    let database = fixture.data_dir.join("standalone-stash.db");
    let store = SqliteStore::new(&database).unwrap();
    let preexisting = store.stash("preexisting value").unwrap();
    drop(store);

    let connection = rusqlite::Connection::open(&database).unwrap();
    connection
        .execute_batch(
            "CREATE TRIGGER reject_second_payload BEFORE INSERT ON stash
             WHEN instr(NEW.payload, 'REJECT_SECOND_PAYLOAD') > 0
             BEGIN SELECT RAISE(ABORT, 'fixture rejected second payload'); END;",
        )
        .unwrap();
    drop(connection);

    let first = standalone_stash_input("compress-schema");
    let second = first.replace("FINAL_SENTINEL", "REJECT_SECOND_PAYLOAD");
    let input = format!("[{first},{second}]");
    let output =
        run_standalone_stash_command(&fixture, "compress-schema", &database, &input, &["--batch"]);
    assert_eq!(
        output.len(),
        input.len(),
        "the entire batch must be lossless"
    );
    assert_eq!(output, input);

    let store = SqliteStore::new(&database).unwrap();
    assert_eq!(store.len(), 1, "discarded schema rows must be rolled back");
    assert_eq!(
        store.retrieve(&preexisting.key).unwrap().as_deref(),
        Some("preexisting value")
    );
}

#[test]
#[cfg(target_os = "linux")]
fn standalone_stash_controls_keep_retrieval_and_intentional_loss() {
    let fixture = TempDataDir::new().unwrap();
    std::fs::create_dir_all(&fixture.data_dir).unwrap();
    for command in ["compress-response", "compress-schema"] {
        let database = fixture.data_dir.join(format!("{command}.db"));
        let input = standalone_stash_input(command);
        let output = run_standalone_stash_command(&fixture, command, &database, &input, &[]);
        assert!(output.len() < input.len(), "{command} did not compress");
        let hash = extract_hash(&output).expect("working Stash should produce a recovery command");
        let mut child = tokenless_bin();
        let recovered = fixture
            .configure(&mut child)
            .args(["retrieve", "--stash-db"])
            .arg(&database)
            .arg(hash)
            .output()
            .unwrap();
        assert!(recovered.status.success(), "{:?}", recovered);
        let payload = String::from_utf8(recovered.stdout).unwrap();
        let sentinel = if command == "compress-response" {
            "k001000"
        } else {
            "FINAL_SENTINEL"
        };
        assert!(
            payload.contains(sentinel),
            "{command} retrieved incomplete data"
        );

        let no_stash =
            run_standalone_stash_command(&fixture, command, &database, &input, &["--no-stash"]);
        assert!(no_stash.len() < input.len());
        assert!(!no_stash.contains(sentinel));
        assert!(extract_hash(&no_stash).is_none());
    }
}

/// `compress-schema` emits the original input on the no-savings path.
#[test]
#[cfg(target_os = "linux")]
fn schema_no_savings_notice_survives_an_unwritable_stderr() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    assert_notices_survive_unwritable_stderr(
        &["schema compression did not reduce size"],
        &["{\"type\":\"object\"}".to_string()],
        |command| {
            fixture
                .configure(command)
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0")
                .args(["compress-schema", "--no-stash"]);
        },
    );
}

/// `compress-response` emits the original payload on the no-savings path.
#[test]
#[cfg(target_os = "linux")]
fn response_no_savings_notice_survives_an_unwritable_stderr() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    assert_notices_survive_unwritable_stderr(
        &["response compression did not reduce size"],
        &["{\"a\":1}".to_string()],
        |command| {
            fixture
                .configure(command)
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0")
                .args(["compress-response"]);
        },
    );
}

/// With compression disabled every run prints the dry-run notice, and a
/// payload with nothing to compact adds the no-savings one; both precede the
/// original payload on stdout.
#[test]
#[cfg(target_os = "linux")]
fn dry_run_notices_survive_an_unwritable_stderr() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    assert_notices_survive_unwritable_stderr(
        &[
            "response compression did not reduce size",
            "dry-run mode (compression disabled)",
        ],
        &["{\"a\":1}".to_string()],
        |command| {
            fixture
                .configure(command)
                .env("TOKENLESS_COMPRESSION_ENABLED", "0")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0")
                .args(["compress-response"]);
        },
    );
}

/// `compress-toon` passes a payload under the TOON minimum through.
#[test]
#[cfg(target_os = "linux")]
fn toon_minimum_notice_survives_an_unwritable_stderr() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    assert_notices_survive_unwritable_stderr(
        &["TOON minimum"],
        &["{\"a\":1}".to_string()],
        |command| {
            fixture
                .configure(command)
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0")
                .args(["compress-toon"]);
        },
    );
}

/// The hook dispatch reports a PostTool run that saved nothing.
#[test]
#[cfg(target_os = "linux")]
fn post_tool_no_savings_notice_survives_an_unwritable_stderr() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    let candidates: Vec<String> = [20, 22, 24]
        .iter()
        .map(|keys| post_tool_request_json(&clean_json_object(*keys), false, "unwritable-stderr"))
        .collect();
    assert_notices_survive_unwritable_stderr(
        &["compression did not reduce size"],
        &candidates,
        |command| {
            fixture
                .configure(command)
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0")
                .args(["compress"]);
        },
    );
}

/// A `TOKENLESS_STATS_DB` outside the trusted roots is rejected and the
/// data directory is used instead — the recording still succeeds.
#[test]
#[cfg(target_os = "linux")]
fn rejected_stats_db_notice_survives_an_unwritable_stderr() {
    let Some(fixture) = TempDataDir::new_external() else {
        return;
    };
    // The fixture root is never under the real home (`TempDataDir::new_external`
    // refuses that case), so this path is outside both trusted roots.
    let rejected = fixture.root.join("rejected-stats.db");
    assert_notices_survive_unwritable_stderr(
        &["ignoring TOKENLESS_STATS_DB"],
        &[post_tool_request_json("ok", false, "rejected-stats-db")],
        |command| {
            fixture
                .configure(command)
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "1")
                .env("TOKENLESS_SLS_ENABLED", "0")
                .env("TOKENLESS_STATS_DB", &rejected)
                .args(["compress"]);
        },
    );
}

/// A rejected `--stash-db` override warns and falls back to the data
/// directory, keeping the run recoverable.
#[test]
#[cfg(target_os = "linux")]
fn rejected_stash_db_override_notice_survives_an_unwritable_stderr() {
    let Some(fixture) = TempDataDir::new_external() else {
        return;
    };
    let rejected = fixture.root.join("rejected-stash.db");
    assert_notices_survive_unwritable_stderr(
        &["rejecting --stash-db"],
        &["{\"type\":\"object\"}".to_string()],
        |command| {
            fixture
                .configure(command)
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0")
                .args(["compress-schema", "--stash-db"])
                .arg(&rejected);
        },
    );
}

/// The same rejection through `TOKENLESS_STASH_DB`.
#[test]
#[cfg(target_os = "linux")]
fn rejected_stash_db_env_notice_survives_an_unwritable_stderr() {
    let Some(fixture) = TempDataDir::new_external() else {
        return;
    };
    let rejected = fixture.root.join("rejected-stash.db");
    assert_notices_survive_unwritable_stderr(
        &["ignoring TOKENLESS_STASH_DB"],
        &["{\"type\":\"object\"}".to_string()],
        |command| {
            fixture
                .configure(command)
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0")
                .env("TOKENLESS_STASH_DB", &rejected)
                .args(["compress-schema"]);
        },
    );
}

/// A stash database that cannot be opened only disables recovery; the
/// compression itself still produces output.
#[test]
#[cfg(target_os = "linux")]
fn stash_disabled_notice_survives_an_unwritable_stderr() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    let corrupt = fixture.data_dir.join("stash-corrupt.db");
    std::fs::create_dir_all(&fixture.data_dir).unwrap();
    std::fs::write(&corrupt, "not a SQLite database").unwrap();
    assert_notices_survive_unwritable_stderr(
        &["stash disabled"],
        &["x", "xx", "xxx", "xxxx"].map(stashable_tool_schema),
        |command| {
            fixture
                .configure(command)
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0")
                .args(["compress-schema", "--stash-db"])
                .arg(&corrupt);
        },
    );
}

/// Failed stash writes are counted and reported, but never fail the run.
#[test]
#[cfg(target_os = "linux")]
fn schema_stash_health_notice_survives_an_unwritable_stderr() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    let blocked = fixture.data_dir.join("stash-blocked-insert.db");
    create_stash_db_blocking(&blocked, "INSERT");
    assert_notices_survive_unwritable_stderr(
        &["stash operation(s) failed"],
        &["x", "xx", "xxx", "xxxx"].map(stashable_tool_schema),
        |command| {
            fixture
                .configure(command)
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0")
                .args(["compress-schema", "--stash-db"])
                .arg(&blocked);
        },
    );
}

/// The same report on the response path, where a truncated string is the
/// stash write that fails.
#[test]
#[cfg(target_os = "linux")]
fn response_stash_health_notice_survives_an_unwritable_stderr() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    let blocked = fixture.data_dir.join("stash-blocked-insert.db");
    create_stash_db_blocking(&blocked, "INSERT");
    let log: Vec<String> = (0..60)
        .map(|line| {
            format!(
                "2026-01-01T00:00:00Z INFO service.component line {line} \
                 processed request id=abc{line} latency={line}ms"
            )
        })
        .collect();
    let payload = serde_json::json!({"summary": "ok", "log": log.join("\n")}).to_string();
    assert_notices_survive_unwritable_stderr(
        &["stash operation(s) failed"],
        &[payload],
        |command| {
            fixture
                .configure(command)
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0")
                .args(["compress-response", "--stash-db"])
                .arg(&blocked);
        },
    );
}

/// The no-savings rollback delete failure is a diagnostic from
/// tokenless-schema: the failed delete is already counted in
/// `stash_errors`, which the CLI reports separately on the same run.
#[test]
#[cfg(target_os = "linux")]
fn stash_rollback_notice_survives_an_unwritable_stderr() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    let blocked = fixture.data_dir.join("stash-blocked-delete.db");
    create_stash_db_blocking(&blocked, "DELETE");
    assert_notices_survive_unwritable_stderr(
        &["did not reduce size", "rollback delete failed"],
        &["x", "xx", "xxx", "xxxx"].map(stashable_tool_schema),
        |command| {
            fixture
                .configure(command)
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0")
                .args(["compress-schema", "--stash-db"])
                .arg(&blocked);
        },
    );
}

/// The stats-compare mode hint is a sanity warning: the comparison itself
/// is still printed.
#[test]
#[cfg(target_os = "linux")]
fn mode_mismatch_notice_survives_an_unwritable_stderr() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    let stats_db = fixture.data_dir.join("stats.db");
    std::fs::create_dir_all(&fixture.data_dir).unwrap();
    // Both sides recorded as active, so the baseline side mismatches the
    // dry-run mode the comparison expects.
    let recorder = StatsRecorder::new(&stats_db).unwrap();
    for session in ["baseline-run", "tokenless-run"] {
        recorder
            .record(
                &StatsRecord::new(
                    OperationType::CompressResponse,
                    "integration-agent".to_string(),
                    1600,
                    400,
                    800,
                    200,
                )
                .with_session_id(session)
                .with_mode(CompressionMode::Active),
            )
            .unwrap();
    }
    drop(recorder);
    assert_notices_survive_unwritable_stderr(
        &["not in dry-run mode"],
        &["".to_string()],
        |command| {
            fixture
                .configure(command)
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0")
                .args([
                    "stats",
                    "summary",
                    "--compare",
                    "baseline-run",
                    "tokenless-run",
                ]);
        },
    );
}

#[test]
fn maven_post_tool_retains_recovery_when_no_layout_can_be_planned() {
    let routine = (0..60)
        .map(|index| format!("[INFO] Compiling module {index} of the project with a fairly long descriptive line\n"))
        .collect::<String>();
    let transfers = (0..20)
        .map(|index| {
            format!(
                "Downloading from central: https://repo.maven.apache.org/maven2/org/example/mod-{index}/1.0/mod-{index}-1.0.jar\n\
                 Progress (1): 4.0/20 kB\rProgress (1): 20 kB\r                    \rDownloaded from central: https://repo.maven.apache.org/maven2/org/example/mod-{index}/1.0/mod-{index}-1.0.jar (20 kB at 50 kB/s)\n"
            )
        })
        .collect::<String>();
    for input in [
        format!(
            "$ mvn -q verify\n{routine}[INFO] --- compiler:3.13.0:compile (default-compile) @ sample ---\nDownloaded from central: https://repo.maven.apache.org/maven2/org/example/sample/1.0/sample-1.0.pom (22 kB at 34 kB/s)\nexit code: 0\n"
        ),
        format!(
            "$ mvn verify\n[INFO] ----------------< org.example:sample >----------------\n[INFO] Building Sample 1.0\n[INFO]   from pom.xml\n[INFO] ----------------[ jar ]----------------\n[INFO] --- compiler:3.13.0:compile (default-compile) @ sample ---\n{transfers}exit code: 0\n"
        ),
    ] {
        let fixture = TempDataDir::new().unwrap();
        let request = build_log_request(&input, "success", "maven-recovery");
        let output = spawn_with_stdin(
            fixture
                .command()
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0"),
            &["compress"],
            &request,
        );
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(response["protocol_version"], 2);
        let result = &response["result"];
        assert_eq!(result["disposition"], "applied");
        assert_eq!(result["content_type"], "build_log");
        assert_eq!(result["recoverability"], "retrievable");
        assert_eq!(
            result["applied_operations"],
            serde_json::json!(["build_log_reduction"])
        );
        assert_eq!(result["stash_keys"].as_array().unwrap().len(), 1);
        let compressed = result["output"].as_str().unwrap();
        let marker = compressed
            .split_inclusive('\n')
            .find(|line| line.contains("lines omitted."))
            .unwrap();
        let store = SqliteStore::new(fixture.data_dir.join("stash.db")).unwrap();
        let payload = store
            .retrieve(result["stash_keys"][0].as_str().unwrap())
            .unwrap()
            .unwrap();
        assert_eq!(compressed.replacen(marker, &payload, 1), input);
    }
}

#[test]
fn maven_post_tool_preserves_v2_lossless_contract_without_stash() {
    let input =
        include_str!("../../tokenless-compressors/tests/fixtures/build_logs/maven/jsoup_batch.txt");
    for recovery in [
        serde_json::json!({"kind":"none"}),
        serde_json::json!({"kind":"shell"}),
        serde_json::json!({"kind":"tool", "name":"tokenless_retrieve"}),
    ] {
        let fixture = TempDataDir::new().unwrap();
        let mut request: serde_json::Value =
            serde_json::from_str(&build_log_request(input, "success", "maven")).unwrap();
        request["input"]["capabilities"]["recovery"] = recovery;
        let output = spawn_with_stdin(
            fixture
                .command()
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0"),
            &["compress"],
            &request.to_string(),
        );
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(response["protocol_version"], 2);
        let result = &response["result"];
        assert_eq!(result["disposition"], "applied");
        assert_eq!(result["content_type"], "build_log");
        assert_eq!(result["recoverability"], "lossless");
        assert_eq!(
            result["applied_operations"],
            serde_json::json!(["build_log_reduction"])
        );
        assert_eq!(result["stash_keys"], serde_json::json!([]));
        assert!(
            !result["output"]
                .as_str()
                .unwrap()
                .contains("tokenless retrieve")
        );
        assert!(
            result["after_tokens"].as_u64().unwrap() < result["before_tokens"].as_u64().unwrap()
        );
        let database = fixture.data_dir.join("stash.db");
        if database.exists() {
            assert_eq!(SqliteStore::new(database).unwrap().len(), 0);
        }
    }
}

#[test]
fn gradle_post_tool_preserves_v2_lossless_contract_without_stash() {
    let input = include_str!(
        "../../tokenless-compressors/tests/fixtures/build_logs/gradle/resilience4j_incremental.txt"
    );
    for recovery in [
        serde_json::json!({"kind":"none"}),
        serde_json::json!({"kind":"shell"}),
        serde_json::json!({"kind":"tool", "name":"tokenless_retrieve"}),
    ] {
        let fixture = TempDataDir::new().unwrap();
        let mut request: serde_json::Value =
            serde_json::from_str(&build_log_request(input, "success", "gradle")).unwrap();
        request["input"]["capabilities"]["recovery"] = recovery;
        let output = spawn_with_stdin(
            fixture
                .command()
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0"),
            &["compress"],
            &request.to_string(),
        );
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(response["protocol_version"], 2);
        let result = &response["result"];
        assert_eq!(result["disposition"], "applied");
        assert_eq!(result["content_type"], "build_log");
        assert_eq!(result["recoverability"], "lossless");
        assert_eq!(
            result["applied_operations"],
            serde_json::json!(["build_log_reduction"])
        );
        assert_eq!(result["stash_keys"], serde_json::json!([]));
        assert!(
            !result["output"]
                .as_str()
                .unwrap()
                .contains("tokenless retrieve")
        );
        assert!(
            result["after_tokens"].as_u64().unwrap() < result["before_tokens"].as_u64().unwrap()
        );
        let database = fixture.data_dir.join("stash.db");
        if database.exists() {
            assert_eq!(SqliteStore::new(database).unwrap().len(), 0);
        }
    }

    let failed = include_str!(
        "../../tokenless-compressors/tests/fixtures/build_logs/gradle/caffeine_failure.txt"
    );
    let fixture = TempDataDir::new().unwrap();
    let request = build_log_request(failed, "error", "gradle-error");
    let output = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &request,
    );
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["protocol_version"], 2);
    let result = &response["result"];
    assert_eq!(result["disposition"], "tool_error");
    assert_eq!(result["output"], failed);
    assert_eq!(result["applied_operations"], serde_json::json!([]));
    assert_eq!(result["stash_keys"], serde_json::json!([]));
}

#[test]
fn gradle_post_tool_retains_generic_recovery_when_no_task_layout_saves_tokens() {
    let progress = (1..=20)
        .map(|index| {
            format!("processing generated gradle resource file {index} of 20 in sample module\n")
        })
        .collect::<String>();
    let input = format!(
        "$ ./gradlew customTask\n\
         > Task :app:compilingStep1\n\
         {progress}\
         > Task :app:runningStep2\n\
         BUILD SUCCESSFUL in 2s\n\
         2 actionable tasks: 2 executed\n\
         exit code: 0\n"
    );
    let fixture = TempDataDir::new().unwrap();
    let request = build_log_request(&input, "success", "gradle-recovery");
    let output = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &request,
    );
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["protocol_version"], 2);
    let result = &response["result"];
    assert_eq!(result["disposition"], "applied");
    assert_eq!(result["content_type"], "build_log");
    assert_eq!(result["recoverability"], "retrievable");
    assert_eq!(
        result["applied_operations"],
        serde_json::json!(["build_log_reduction"])
    );
    assert_eq!(result["stash_keys"].as_array().unwrap().len(), 1);
    let compressed = result["output"].as_str().unwrap();
    let marker = compressed
        .split_inclusive('\n')
        .find(|line| line.contains("lines omitted."))
        .unwrap();
    let store = SqliteStore::new(fixture.data_dir.join("stash.db")).unwrap();
    let payload = store
        .retrieve(result["stash_keys"][0].as_str().unwrap())
        .unwrap()
        .unwrap();
    assert_eq!(compressed.replacen(marker, &payload, 1), input);
}

#[test]
fn ctest_post_tool_preserves_v2_lossless_contract_without_stash() {
    let input = include_str!(
        "../../tokenless-compressors/tests/fixtures/build_logs/ctest/brotli_serial.txt"
    );
    for recovery in [
        serde_json::json!({"kind":"none"}),
        serde_json::json!({"kind":"shell"}),
        serde_json::json!({"kind":"tool", "name":"tokenless_retrieve"}),
    ] {
        let fixture = TempDataDir::new().unwrap();
        let mut request: serde_json::Value =
            serde_json::from_str(&build_log_request(input, "success", "ctest")).unwrap();
        request["input"]["capabilities"]["recovery"] = recovery;
        let output = spawn_with_stdin(
            fixture
                .command()
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0"),
            &["compress"],
            &request.to_string(),
        );
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(response["protocol_version"], 2);
        let result = &response["result"];
        assert_eq!(result["disposition"], "applied");
        assert_eq!(result["content_type"], "build_log");
        assert_eq!(result["recoverability"], "lossless");
        assert_eq!(
            result["applied_operations"],
            serde_json::json!(["build_log_reduction"])
        );
        assert_eq!(result["stash_keys"], serde_json::json!([]));
        assert!(
            !result["output"]
                .as_str()
                .unwrap()
                .contains("tokenless retrieve")
        );
        assert!(
            result["after_tokens"].as_u64().unwrap() < result["before_tokens"].as_u64().unwrap()
        );
        let database = fixture.data_dir.join("stash.db");
        if database.exists() {
            assert_eq!(SqliteStore::new(database).unwrap().len(), 0);
        }
    }

    let failed = include_str!(
        "../../tokenless-compressors/tests/fixtures/build_logs/ctest/libgit2_offline_failure.txt"
    );
    let fixture = TempDataDir::new().unwrap();
    let request = build_log_request(failed, "error", "ctest-error");
    let output = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &request,
    );
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["protocol_version"], 2);
    let result = &response["result"];
    assert_eq!(result["disposition"], "tool_error");
    assert_eq!(result["output"], failed);
    assert_eq!(result["applied_operations"], serde_json::json!([]));
    assert_eq!(result["stash_keys"], serde_json::json!([]));

    // Parallel interleaving with `|| true`: slow failing test's Start stays verbatim.
    let mut masked_parallel_fail =
        String::from("Test project /work/build\n      Start  1: suite/slow_fail\n");
    for id in 2..=13 {
        let ord = id - 1;
        let tag = format!("#{id}");
        let name = format!("suite/fast_{ord:02}");
        masked_parallel_fail.push_str(&format!("      Start {id:2}: {name}\n"));
        masked_parallel_fail.push_str(&format!(
            "{ord:2}/13 Test {tag:>3}: {name} .................................   Passed    0.01 sec\n"
        ));
    }
    masked_parallel_fail.push_str(
        "13/13 Test  #1: suite/slow_fail ................................***Failed    1.25 sec\n\
         assertion failed: expected ok\n",
    );
    let fixture = TempDataDir::new().unwrap();
    let request = build_log_request(
        &masked_parallel_fail,
        "success",
        "ctest -j 2 --output-on-failure || true",
    );
    let output = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &request,
    );
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["protocol_version"], 2);
    let result = &response["result"];
    assert_eq!(result["disposition"], "applied");
    assert_eq!(result["recoverability"], "lossless");
    assert_eq!(result["stash_keys"], serde_json::json!([]));
    let compressed = result["output"].as_str().unwrap();
    assert!(compressed.contains("      Start  1: suite/slow_fail\n"));
    assert!(compressed.contains("***Failed"));
    assert!(!compressed.lines().any(|line| {
        line == "s\t1" || (line.starts_with("S\t") && line.contains("suite/slow_fail"))
    }));

    // Multi-block parallel `-j 2` passing run across MAX_ROWS stays >65% compacted end-to-end.
    let mut parallel_400 =
        String::from("Test project /work/build\n      Start   1: pkg/sub/case_0001\n");
    for id in 2..=400 {
        let ord = id - 1;
        let tag = format!("#{}", ord);
        let prev = format!("pkg/sub/case_{ord:04}");
        let curr = format!("pkg/sub/case_{id:04}");
        parallel_400.push_str(&format!("      Start {id:>3}: {curr}\n"));
        parallel_400.push_str(&format!(
            "{ord:>3}/400 Test {tag:>4}: {prev} ...............................   Passed    0.01 sec\n"
        ));
    }
    parallel_400.push_str(
        "400/400 Test #400: pkg/sub/case_0400 ...............................   Passed    0.01 sec\n\
         \n100% tests passed, 0 tests failed out of 400\n",
    );
    let large_fixture = TempDataDir::new().unwrap();
    let large_request =
        build_log_request(&parallel_400, "success", "ctest -j 2 --output-on-failure");
    let large_output = spawn_with_stdin(
        large_fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &large_request,
    );
    assert!(
        large_output.status.success(),
        "{}",
        String::from_utf8_lossy(&large_output.stderr)
    );
    let large_response: serde_json::Value = serde_json::from_slice(&large_output.stdout).unwrap();
    assert_eq!(large_response["protocol_version"], 2);
    let large_result = &large_response["result"];
    assert_eq!(large_result["disposition"], "applied");
    assert_eq!(large_result["recoverability"], "lossless");
    assert_eq!(large_result["stash_keys"], serde_json::json!([]));
    let large_compressed = large_result["output"].as_str().unwrap();
    assert!(
        !large_compressed
            .lines()
            .any(|line| line.trim_start().starts_with("Start "))
    );
    let before_tokens = large_result["before_tokens"].as_u64().unwrap();
    let after_tokens = large_result["after_tokens"].as_u64().unwrap();
    assert!(
        after_tokens * 100 < before_tokens * 35,
        "expected >65% savings, got {before_tokens} -> {after_tokens}"
    );
}

#[test]
fn ctest_post_tool_retains_generic_recovery_when_no_test_layout_saves_tokens() {
    let progress = (1..=20)
        .map(|index| {
            format!("processing generated ctest fixture file {index} of 20 in sample suite\n")
        })
        .collect::<String>();
    let input = format!(
        "$ ctest --test-dir /work/build\n\
         Test project /work/build\n\
               Start  1: runningCustomHarness\n\
         {progress}\
          1/1 Test  #1: runningCustomHarness .............   Passed    0.10 sec\n\
         \n\
         100% tests passed, 0 tests failed out of 1\n\
         exit code: 0\n"
    );
    let fixture = TempDataDir::new().unwrap();
    let request = build_log_request(&input, "success", "ctest-recovery");
    let output = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &request,
    );
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["protocol_version"], 2);
    let result = &response["result"];
    assert_eq!(result["disposition"], "applied");
    assert_eq!(result["content_type"], "build_log");
    assert_eq!(result["recoverability"], "retrievable");
    assert_eq!(
        result["applied_operations"],
        serde_json::json!(["build_log_reduction"])
    );
    assert_eq!(result["stash_keys"].as_array().unwrap().len(), 1);
    let compressed = result["output"].as_str().unwrap();
    let marker = compressed
        .split_inclusive('\n')
        .find(|line| line.contains("lines omitted."))
        .unwrap();
    let store = SqliteStore::new(fixture.data_dir.join("stash.db")).unwrap();
    let payload = store
        .retrieve(result["stash_keys"][0].as_str().unwrap())
        .unwrap()
        .unwrap();
    assert_eq!(compressed.replacen(marker, &payload, 1), input);
}

// Reuses tokenless-compressors' shared test decoder directly to avoid a duplicate copy;
// #[allow(dead_code)] silences strip_sgr, which only the compressor suites call.
#[allow(dead_code)]
#[path = "../../tokenless-compressors/tests/common/literal_oracle.rs"]
mod literal_oracle;

#[test]
fn cmake_build_post_tool_preserves_v2_lossless_contract_without_stash() {
    for (fixture_tag, input) in [
        (
            "cmake --build /work/build-ninja",
            include_str!(
                "../../tokenless-compressors/tests/fixtures/build_logs/cmake_build/brotli_ninja_cold.txt"
            ),
        ),
        (
            "cmake --build /work/build-make -j 2",
            include_str!(
                "../../tokenless-compressors/tests/fixtures/build_logs/cmake_build/brotli_make_cold.txt"
            ),
        ),
    ] {
        for recovery in [
            serde_json::json!({"kind":"none"}),
            serde_json::json!({"kind":"shell"}),
            serde_json::json!({"kind":"tool", "name":"tokenless_retrieve"}),
        ] {
            let fixture = TempDataDir::new().unwrap();
            let mut request: serde_json::Value =
                serde_json::from_str(&build_log_request(input, "success", fixture_tag)).unwrap();
            request["input"]["capabilities"]["recovery"] = recovery;
            let output = spawn_with_stdin(
                fixture
                    .command()
                    .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                    .env("TOKENLESS_STATS_ENABLED", "0")
                    .env("TOKENLESS_SLS_ENABLED", "0"),
                &["compress"],
                &request.to_string(),
            );
            assert!(
                output.status.success(),
                "{}",
                String::from_utf8_lossy(&output.stderr)
            );
            let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
            assert_eq!(response["protocol_version"], 2);
            let result = &response["result"];
            assert_eq!(result["disposition"], "applied");
            assert_eq!(result["content_type"], "build_log");
            assert_eq!(result["recoverability"], "lossless");
            assert_eq!(
                result["applied_operations"],
                serde_json::json!(["build_log_reduction"])
            );
            assert_eq!(result["stash_keys"], serde_json::json!([]));
            assert!(
                !result["output"]
                    .as_str()
                    .unwrap()
                    .contains("tokenless retrieve")
            );
            assert!(
                result["after_tokens"].as_u64().unwrap()
                    < result["before_tokens"].as_u64().unwrap()
            );
            let database = fixture.data_dir.join("stash.db");
            if database.exists() {
                assert_eq!(SqliteStore::new(database).unwrap().len(), 0);
            }
        }
    }

    let failed = include_str!(
        "../../tokenless-compressors/tests/fixtures/build_logs/cmake_build/brotli_unknown_target_failure.txt"
    );
    let fixture = TempDataDir::new().unwrap();
    let request = build_log_request(
        failed,
        "error",
        "cmake --build /work/build-ninja --target bad",
    );
    let output = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &request,
    );
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["protocol_version"], 2);
    let result = &response["result"];
    assert_eq!(result["disposition"], "tool_error");
    assert_eq!(result["output"], failed);
    assert_eq!(result["applied_operations"], serde_json::json!([]));
    assert_eq!(result["stash_keys"], serde_json::json!([]));

    let mut partial_fail = String::new();
    for step in 1..=10 {
        partial_fail.push_str(&format!(
            "[{step}/12] Building CXX object src/CMakeFiles/app.dir/mod_{step:02}.cpp.o\n"
        ));
    }
    partial_fail.push_str(concat!(
        "[11/12] Building CXX object src/CMakeFiles/app.dir/broken.cpp.o\n",
        "FAILED: src/CMakeFiles/app.dir/broken.cpp.o \n",
        "src/broken.cpp:12:5: error: use of undeclared identifier 'missing'\n",
        "ninja: build stopped: subcommand failed.\n",
    ));
    let fixture = TempDataDir::new().unwrap();
    let request = build_log_request(
        &partial_fail,
        "success",
        "cmake --build /work/build-ninja || true",
    );
    let output = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &request,
    );
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["protocol_version"], 2);
    let result = &response["result"];
    assert_eq!(result["disposition"], "applied");
    assert_eq!(result["recoverability"], "lossless");
    assert_eq!(result["stash_keys"], serde_json::json!([]));
    let compressed = result["output"].as_str().unwrap();
    assert!(compressed.contains("CMake/Ninja templates"));
    assert!(compressed.contains("FAILED: src/CMakeFiles/app.dir/broken.cpp.o \n"));
    assert!(
        compressed.contains("src/broken.cpp:12:5: error: use of undeclared identifier 'missing'\n")
    );
    assert!(compressed.contains("ninja: build stopped: subcommand failed.\n"));
}

#[test]
fn cmake_build_post_tool_retains_generic_recovery_when_no_build_layout_saves_tokens() {
    let progress = (1..=20)
        .map(|index| {
            format!("processing generated codegen fixture file {index} of 20 in sample target\n")
        })
        .collect::<String>();
    let input = format!(
        "$ cmake --build /work/build-ninja\n\
         [1/2] Building CXX object src/CMakeFiles/app.dir/main.cpp.o\n\
         {progress}\
         [2/2] Linking CXX executable bin/app\n\
         exit code: 0\n"
    );
    let fixture = TempDataDir::new().unwrap();
    let request = build_log_request(&input, "success", "cmake-build-recovery");
    let output = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &request,
    );
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["protocol_version"], 2);
    let result = &response["result"];
    assert_eq!(result["disposition"], "applied");
    assert_eq!(result["content_type"], "build_log");
    assert_eq!(result["recoverability"], "retrievable");
    assert_eq!(
        result["applied_operations"],
        serde_json::json!(["build_log_reduction"])
    );
    assert_eq!(result["stash_keys"].as_array().unwrap().len(), 1);
    let compressed = result["output"].as_str().unwrap();
    let marker = compressed
        .split_inclusive('\n')
        .find(|line| line.contains("lines omitted."))
        .unwrap();
    let store = SqliteStore::new(fixture.data_dir.join("stash.db")).unwrap();
    let payload = store
        .retrieve(result["stash_keys"][0].as_str().unwrap())
        .unwrap()
        .unwrap();
    assert_eq!(compressed.replacen(marker, &payload, 1), input);
}

#[test]
fn cmake_build_post_tool_handles_custom_head_and_scored_or_generic_fallbacks() {
    let custom_comment = format!(
        "[  5%] Preparing build metadata\n{}",
        (1..=16)
            .map(|i| {
                let pct = (i * 95) / 16 + 5;
                format!("[{pct:3}%] Building CXX object CMakeFiles/lib.dir/module_{i:02}.cpp.o\n")
            })
            .collect::<String>()
    );
    let custom_fixture = TempDataDir::new().unwrap();
    let custom_request = build_log_request(&custom_comment, "success", "cmake --build build");
    let custom_output = spawn_with_stdin(
        custom_fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &custom_request,
    );
    assert!(custom_output.status.success());
    let custom_json: serde_json::Value = serde_json::from_slice(&custom_output.stdout).unwrap();
    assert_eq!(custom_json["result"]["disposition"], "applied");
    assert_eq!(custom_json["result"]["recoverability"], "lossless");
    assert_eq!(custom_json["result"]["stash_keys"], serde_json::json!([]));
    assert!(
        custom_json["result"]["output"]
            .as_str()
            .unwrap()
            .starts_with("[  5%] Preparing build metadata\nCMake/Ninja templates")
    );

    let ninja_then_cargo = format!(
        "ninja: no work to do.\n{}",
        (1..=30)
            .map(|i| format!("   Compiling pkg_{i:02} v0.1.{i}\n"))
            .collect::<String>()
    );
    let cargo_fixture = TempDataDir::new().unwrap();
    let cargo_request = build_log_request(&ninja_then_cargo, "success", "ninja && cargo build");
    let cargo_output = spawn_with_stdin(
        cargo_fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &cargo_request,
    );
    assert!(cargo_output.status.success());
    let cargo_json: serde_json::Value = serde_json::from_slice(&cargo_output.stdout).unwrap();
    assert_eq!(cargo_json["result"]["disposition"], "applied");
    assert_eq!(cargo_json["result"]["content_type"], "build_log");
    assert_eq!(cargo_json["result"]["recoverability"], "retrievable");
    assert_eq!(
        cargo_json["result"]["stash_keys"].as_array().unwrap().len(),
        1
    );

    let configure_then_build = format!(
        "$ cmake -S src -B build -G Ninja && cmake --build build --parallel 1\n\
         -- The CXX compiler identification is GNU 13.3.0\n\
         -- Configuring done (0.1s)\n\
         {}\
         exit code: 0\n",
        (1..=24)
            .map(|i| format!("[{i}/24] Building CXX object CMakeFiles/app.dir/unit_{i:02}.cpp.o\n"))
            .collect::<String>()
    );
    let generic_fixture = TempDataDir::new().unwrap();
    let generic_request =
        build_log_request(&configure_then_build, "success", "cmake-configure-build");
    let generic_output = spawn_with_stdin(
        generic_fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &generic_request,
    );
    assert!(generic_output.status.success());
    let generic_json: serde_json::Value = serde_json::from_slice(&generic_output.stdout).unwrap();
    assert_eq!(generic_json["result"]["disposition"], "applied");
    assert_eq!(generic_json["result"]["content_type"], "build_log");
    assert_eq!(generic_json["result"]["recoverability"], "retrievable");
    assert_eq!(
        generic_json["result"]["stash_keys"]
            .as_array()
            .unwrap()
            .len(),
        1
    );

    const CMAKE_BUILD_HEADER: &str =
        "CMake/Ninja templates (id<TAB>fields; interleave with literals): ";

    let ninja_then_make = format!(
        "{}\
         make: Entering directory '/work/make'\n\
         {}\
         make: Leaving directory '/work/make'\n",
        (1..=9)
            .map(|i| format!(
                "[{i}/9] Building CXX object CMakeFiles/app.dir/src/mod_{i:02}.cpp.o\n"
            ))
            .collect::<String>(),
        (1..=24)
            .map(|i| {
                format!("cc -O2 -Wall -Iinclude -c src/unit_{i:02}.c -o build/unit_{i:02}.o\n")
            })
            .collect::<String>()
    );
    let lossless_mixed_fixture = TempDataDir::new().unwrap();
    let mut lossless_mixed_request: serde_json::Value = serde_json::from_str(&build_log_request(
        &ninja_then_make,
        "success",
        "cmake --build build && make -C make",
    ))
    .unwrap();
    lossless_mixed_request["input"]["capabilities"]["recovery"] =
        serde_json::json!({"kind":"none"});
    let lossless_mixed_output = spawn_with_stdin(
        lossless_mixed_fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &lossless_mixed_request.to_string(),
    );
    assert!(lossless_mixed_output.status.success());
    let lossless_mixed_json: serde_json::Value =
        serde_json::from_slice(&lossless_mixed_output.stdout).unwrap();
    let lossless_after_tokens = lossless_mixed_json["result"]["after_tokens"]
        .as_u64()
        .unwrap();

    let mixed_fixture = TempDataDir::new().unwrap();
    let mixed_request = build_log_request(
        &ninja_then_make,
        "success",
        "cmake --build build && make -C make",
    );
    let mixed_output = spawn_with_stdin(
        mixed_fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &mixed_request,
    );
    assert!(mixed_output.status.success());
    let mixed_json: serde_json::Value = serde_json::from_slice(&mixed_output.stdout).unwrap();
    let mixed_result = &mixed_json["result"];
    assert_eq!(mixed_result["disposition"], "applied");
    assert_eq!(mixed_result["content_type"], "build_log");
    assert_eq!(mixed_result["recoverability"], "retrievable");
    assert_eq!(mixed_result["stash_keys"].as_array().unwrap().len(), 1);
    let mixed_out = mixed_result["output"].as_str().unwrap();
    assert!(mixed_out.contains("CMake/Ninja templates"));
    assert!(mixed_out.contains("lines omitted."));
    let mixed_after_tokens = mixed_result["after_tokens"].as_u64().unwrap();
    assert!(mixed_after_tokens < lossless_after_tokens);
    assert!(mixed_after_tokens < mixed_result["before_tokens"].as_u64().unwrap());
    let mixed_marker = mixed_out
        .split_inclusive('\n')
        .find(|line| line.contains("lines omitted."))
        .unwrap();
    let mixed_store = SqliteStore::new(mixed_fixture.data_dir.join("stash.db")).unwrap();
    let mixed_payload = mixed_store
        .retrieve(mixed_result["stash_keys"][0].as_str().unwrap())
        .unwrap()
        .unwrap();
    let stash_restored = mixed_out.replacen(mixed_marker, &mixed_payload, 1);
    assert_eq!(
        literal_oracle::decode(&stash_restored, CMAKE_BUILD_HEADER),
        ninja_then_make
    );

    let fmt_inc = include_str!(
        "../../tokenless-compressors/tests/fixtures/build_logs/cmake_build/fmt_make_incremental.txt"
    );
    let fmt_wheels = format!(
        "$ cmake --build /work/fmt-build && python wheel.py\n\
         {fmt_inc}\
         {}\
         exit code: 0\n",
        (1..=60)
            .map(|i| format!("Processing wheel {i} of 60\n"))
            .collect::<String>()
    );
    let fmt_lossless_fixture = TempDataDir::new().unwrap();
    let mut fmt_lossless_req: serde_json::Value = serde_json::from_str(&build_log_request(
        &fmt_wheels,
        "success",
        "cmake --build /work/fmt-build && python wheel.py",
    ))
    .unwrap();
    fmt_lossless_req["input"]["capabilities"]["recovery"] = serde_json::json!({"kind":"none"});
    let fmt_lossless_out = spawn_with_stdin(
        fmt_lossless_fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &fmt_lossless_req.to_string(),
    );
    assert!(fmt_lossless_out.status.success());
    let fmt_lossless_json: serde_json::Value =
        serde_json::from_slice(&fmt_lossless_out.stdout).unwrap();
    let fmt_lossless_tokens = fmt_lossless_json["result"]["after_tokens"]
        .as_u64()
        .unwrap();

    let fmt_wheel_fixture = TempDataDir::new().unwrap();
    let fmt_wheel_req = build_log_request(
        &fmt_wheels,
        "success",
        "cmake --build /work/fmt-build && python wheel.py",
    );
    let fmt_wheel_out = spawn_with_stdin(
        fmt_wheel_fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &fmt_wheel_req,
    );
    assert!(fmt_wheel_out.status.success());
    let fmt_wheel_json: serde_json::Value = serde_json::from_slice(&fmt_wheel_out.stdout).unwrap();
    let fmt_wheel_result = &fmt_wheel_json["result"];
    assert_eq!(fmt_wheel_result["disposition"], "applied");
    assert_eq!(fmt_wheel_result["content_type"], "build_log");
    assert_eq!(fmt_wheel_result["recoverability"], "retrievable");
    assert_eq!(fmt_wheel_result["stash_keys"].as_array().unwrap().len(), 1);
    let fmt_wheel_text = fmt_wheel_result["output"].as_str().unwrap();
    assert!(fmt_wheel_text.contains(CMAKE_BUILD_HEADER));
    assert!(fmt_wheel_text.contains("lines omitted."));
    assert!(fmt_wheel_result["after_tokens"].as_u64().unwrap() < fmt_lossless_tokens);
    let fmt_marker = fmt_wheel_text
        .split_inclusive('\n')
        .find(|line| line.contains("lines omitted."))
        .unwrap();
    let fmt_store = SqliteStore::new(fmt_wheel_fixture.data_dir.join("stash.db")).unwrap();
    let fmt_payload = fmt_store
        .retrieve(fmt_wheel_result["stash_keys"][0].as_str().unwrap())
        .unwrap()
        .unwrap();
    assert_eq!(
        literal_oracle::decode(
            &fmt_wheel_text.replacen(fmt_marker, &fmt_payload, 1),
            CMAKE_BUILD_HEADER,
        ),
        fmt_wheels
    );

    let custom_steps_input = format!(
        "$ cmake --build /work/build\n\
         {}\
         [21/22] Building C object CMakeFiles/app.dir/main.c.o\n\
         [22/22] Linking C static library libapp.a\n\
         exit code: 0\n",
        (1..=20)
            .map(|i| format!(
                "[{i}/22] Building generated review artifact {i:02} for the project metadata index\n"
            ))
            .collect::<String>()
    );
    let custom_steps_fixture = TempDataDir::new().unwrap();
    let custom_steps_req =
        build_log_request(&custom_steps_input, "success", "cmake --build /work/build");
    let custom_steps_out = spawn_with_stdin(
        custom_steps_fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &custom_steps_req,
    );
    assert!(custom_steps_out.status.success());
    let custom_steps_json: serde_json::Value =
        serde_json::from_slice(&custom_steps_out.stdout).unwrap();
    assert_eq!(custom_steps_json["result"]["disposition"], "no_savings");
    assert_eq!(
        custom_steps_json["result"]["applied_operations"],
        serde_json::json!([])
    );
    assert_eq!(
        custom_steps_json["result"]["stash_keys"],
        serde_json::json!([])
    );
    assert_eq!(custom_steps_json["result"]["output"], custom_steps_input);

    let ctrl_cc = "cc -O2 -Wall -Iinclude -c src/unit_12.c\x1b[0K -o build/unit_12.o\n";
    let ninja_then_ctrl_make = format!(
        "{}\
         make: Entering directory '/work/make'\n\
         {}\
         make: Leaving directory '/work/make'\n",
        (1..=9)
            .map(|i| format!(
                "[{i}/9] Building CXX object CMakeFiles/app.dir/src/mod_{i:02}.cpp.o\n"
            ))
            .collect::<String>(),
        (1..=24)
            .map(|i| {
                if i == 12 {
                    ctrl_cc.to_owned()
                } else {
                    format!("cc -O2 -Wall -Iinclude -c src/unit_{i:02}.c -o build/unit_{i:02}.o\n")
                }
            })
            .collect::<String>()
    );
    let ctrl_fixture = TempDataDir::new().unwrap();
    let ctrl_req = build_log_request(
        &ninja_then_ctrl_make,
        "success",
        "cmake --build build && make -C make",
    );
    let ctrl_cli_out = spawn_with_stdin(
        ctrl_fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &ctrl_req,
    );
    assert!(ctrl_cli_out.status.success());
    let ctrl_json: serde_json::Value = serde_json::from_slice(&ctrl_cli_out.stdout).unwrap();
    let ctrl_result = &ctrl_json["result"];
    assert_eq!(ctrl_result["disposition"], "applied");
    assert_eq!(ctrl_result["recoverability"], "retrievable");
    // Keeping row 12 verbatim splits the 24-row Make run into 11- and 12-row Stash blocks.
    assert_eq!(ctrl_result["stash_keys"].as_array().unwrap().len(), 2);
    let ctrl_text = ctrl_result["output"].as_str().unwrap();
    assert!(ctrl_text.contains(ctrl_cc));
    let ctrl_markers = ctrl_text
        .split_inclusive('\n')
        .filter(|line| line.contains("lines omitted."))
        .map(str::to_owned)
        .collect::<Vec<_>>();
    assert_eq!(ctrl_markers.len(), 2);
    let ctrl_store = SqliteStore::new(ctrl_fixture.data_dir.join("stash.db")).unwrap();
    let mut ctrl_restored = ctrl_text.to_owned();
    for (marker, key) in ctrl_markers
        .iter()
        .zip(ctrl_result["stash_keys"].as_array().unwrap())
    {
        let payload = ctrl_store.retrieve(key.as_str().unwrap()).unwrap().unwrap();
        assert!(!payload.contains("\x1b[0K"));
        ctrl_restored = ctrl_restored.replacen(marker, &payload, 1);
    }
    assert_eq!(
        literal_oracle::decode(&ctrl_restored, CMAKE_BUILD_HEADER),
        ninja_then_ctrl_make
    );

    let interleaved_input = format!(
        "$ cmake --build /work/build && python postprocess.py\n\
         {}\
         exit code: 0\n",
        (1..=30)
            .map(|i| format!(
                "[{i}/30] Building CXX object CMakeFiles/app.dir/src/unit_{i:02}.cpp.o\n\
                 Processing item {i} of 30\n"
            ))
            .collect::<String>()
    );
    let interleaved_fixture = TempDataDir::new().unwrap();
    let interleaved_req = build_log_request(
        &interleaved_input,
        "success",
        "cmake --build /work/build && python postprocess.py",
    );
    let interleaved_out = spawn_with_stdin(
        interleaved_fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &interleaved_req,
    );
    assert!(interleaved_out.status.success());
    let interleaved_json: serde_json::Value =
        serde_json::from_slice(&interleaved_out.stdout).unwrap();
    let interleaved_result = &interleaved_json["result"];
    assert_eq!(interleaved_result["disposition"], "applied");
    assert_eq!(interleaved_result["recoverability"], "retrievable");
    assert_eq!(
        interleaved_result["stash_keys"].as_array().unwrap().len(),
        1
    );
    assert!(interleaved_result["after_tokens"].as_u64().unwrap() < 120);
    let interleaved_text = interleaved_result["output"].as_str().unwrap();
    let interleaved_marker = interleaved_text
        .split_inclusive('\n')
        .find(|line| line.contains("lines omitted."))
        .unwrap();
    let interleaved_store =
        SqliteStore::new(interleaved_fixture.data_dir.join("stash.db")).unwrap();
    let interleaved_payload = interleaved_store
        .retrieve(interleaved_result["stash_keys"][0].as_str().unwrap())
        .unwrap()
        .unwrap();
    assert_eq!(
        interleaved_text.replacen(interleaved_marker, &interleaved_payload, 1),
        interleaved_input
    );

    let c_tail = (21..=32)
        .map(|i| format!("[{i}/32] Building C object CMakeFiles/lib.dir/src/unit_{i:02}.c.o\n"))
        .collect::<String>();
    let unicode_anchored_input = format!(
        "$ cmake --build /work/build\n\
         [1/32] Building generated review artifact 01 for the project metadata index\n\
         {}\
         {c_tail}\
         exit code: 0\n",
        (2..=20)
            .map(|i| format!(
                "[{i}/32] \u{1f527} Building generated review artifact {i:02} for the project metadata index\n"
            ))
            .collect::<String>()
    );
    let unicode_head_input = format!(
        "{}{c_tail}",
        (1..=20)
            .map(|i| format!(
                "[{i}/32] \u{1f527} Building generated review artifact {i:02} for the project metadata index\n"
            ))
            .collect::<String>()
    );
    for unicode_input in [unicode_anchored_input, unicode_head_input] {
        let fixture = TempDataDir::new().unwrap();
        let req = build_log_request(&unicode_input, "success", "cmake --build /work/build");
        let out = spawn_with_stdin(
            fixture
                .command()
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0"),
            &["compress"],
            &req,
        );
        assert!(out.status.success());
        let json: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
        let result = &json["result"];
        assert_eq!(result["disposition"], "applied");
        assert_eq!(result["recoverability"], "lossless");
        assert_eq!(result["stash_keys"], serde_json::json!([]));
        let text = result["output"].as_str().unwrap();
        assert!(text.contains(CMAKE_BUILD_HEADER));
        assert!(text.contains("[20/32] \u{1f527} Building generated review artifact 20"));
        assert_eq!(
            literal_oracle::decode(text, CMAKE_BUILD_HEADER),
            unicode_input
        );
    }

    let tab_custom_input = format!(
        "$ cmake --build /work/build\n{}{}",
        (1..=24)
            .map(|i| {
                format!("[{i}/41] Processing\tgenerated build resource {i:02} for the project metadata index\n")
            })
            .collect::<String>(),
        (25..=41)
            .map(|i| {
                let idx = i - 24;
                format!("[{i}/41] Building C object CMakeFiles/app.dir/src/unit_{idx:02}.c.o\n")
            })
            .collect::<String>(),
    );
    let tab_fixture = TempDataDir::new().unwrap();
    let tab_req = build_log_request(&tab_custom_input, "success", "cmake --build /work/build");
    let tab_out = spawn_with_stdin(
        tab_fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &tab_req,
    );
    assert!(tab_out.status.success());
    let tab_json: serde_json::Value = serde_json::from_slice(&tab_out.stdout).unwrap();
    let tab_result = &tab_json["result"];
    assert_eq!(tab_result["disposition"], "applied");
    assert_eq!(tab_result["content_type"], "build_log");
    assert_eq!(tab_result["recoverability"], "lossless");
    assert_eq!(tab_result["stash_keys"], serde_json::json!([]));
    let tab_text = tab_result["output"].as_str().unwrap();
    assert!(tab_text.contains(CMAKE_BUILD_HEADER));
    assert!(tab_text.contains("[18/41] Processing\tgenerated build resource 18"));
    assert_eq!(
        literal_oracle::decode(tab_text, CMAKE_BUILD_HEADER),
        tab_custom_input
    );

    let ninja_warn_input = format!(
        "ninja: warning: premature end of file; recovering\n{}",
        (1..=16)
            .map(|i| format!("[{i}/16] Building C object CMakeFiles/app.dir/src/unit_{i:02}.c.o\n"))
            .collect::<String>(),
    );
    let warn_fixture = TempDataDir::new().unwrap();
    let warn_req = build_log_request(&ninja_warn_input, "success", "ninja -C /work/build");
    let warn_out = spawn_with_stdin(
        warn_fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &warn_req,
    );
    assert!(warn_out.status.success());
    let warn_json: serde_json::Value = serde_json::from_slice(&warn_out.stdout).unwrap();
    let warn_result = &warn_json["result"];
    assert_eq!(warn_result["disposition"], "applied");
    assert_eq!(warn_result["content_type"], "build_log");
    assert_eq!(warn_result["recoverability"], "lossless");
    assert_eq!(warn_result["stash_keys"], serde_json::json!([]));
    assert!(
        warn_result["after_tokens"].as_u64().unwrap()
            < warn_result["before_tokens"].as_u64().unwrap()
    );
    let warn_text = warn_result["output"].as_str().unwrap();
    assert!(warn_text.starts_with("ninja: warning: premature end of file; recovering\n"));
    assert!(warn_text.contains(CMAKE_BUILD_HEADER));
    assert_eq!(
        literal_oracle::decode(warn_text, CMAKE_BUILD_HEADER),
        ninja_warn_input
    );

    let make_tab_prefix = (1..=24)
        .map(|i| {
            let pct = (i * 100) / 40;
            format!(
                "[{pct:>3}%] \tProcessing generated build resource {i:02} for the project metadata index\n"
            )
        })
        .collect::<String>();
    let make_compile_tail = (25..=40)
        .map(|i| {
            let pct = (i * 100) / 40;
            let idx = i - 24;
            format!("[{pct:>3}%] Building C object CMakeFiles/app.dir/src/unit_{idx:02}.c.o\n")
        })
        .collect::<String>();
    for make_tab_case in [
        format!("$ cmake --build /work/build\n{make_tab_prefix}{make_compile_tail}"),
        format!("{make_tab_prefix}{make_compile_tail}"),
    ] {
        let fixture = TempDataDir::new().unwrap();
        let req = build_log_request(&make_tab_case, "success", "cmake --build /work/build");
        let out = spawn_with_stdin(
            fixture
                .command()
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0"),
            &["compress"],
            &req,
        );
        assert!(out.status.success());
        let json: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
        let result = &json["result"];
        assert_eq!(result["disposition"], "applied");
        assert_eq!(result["content_type"], "build_log");
        assert_eq!(result["recoverability"], "lossless");
        assert_eq!(result["stash_keys"], serde_json::json!([]));
        assert!(
            result["after_tokens"].as_u64().unwrap() < result["before_tokens"].as_u64().unwrap()
        );
        let text = result["output"].as_str().unwrap();
        assert!(text.contains(CMAKE_BUILD_HEADER));
        assert!(text.contains("] \tProcessing generated build resource 18"));
        assert_eq!(
            literal_oracle::decode(text, CMAKE_BUILD_HEADER),
            make_tab_case
        );
    }
}

#[test]
fn cc_compile_post_tool_preserves_v2_lossless_contract_without_stash() {
    const CC_COMPILE_HEADER: &str =
        "C/C++ compile templates (id<TAB>fields; interleave with literals): ";

    for (fixture_tag, input) in [
        (
            "cmake --build /work/build-make -j 2 -- VERBOSE=1",
            include_str!(
                "../../tokenless-compressors/tests/fixtures/build_logs/cc_compile/brotli_make_verbose.txt"
            ),
        ),
        (
            "cmake --build /work/build-ninja -v",
            include_str!(
                "../../tokenless-compressors/tests/fixtures/build_logs/cc_compile/brotli_ninja_verbose.txt"
            ),
        ),
        (
            "make -C /work/source/lib V=1 libzstd.a",
            include_str!(
                "../../tokenless-compressors/tests/fixtures/build_logs/cc_compile/zstd_make_lib_v1_gcc.txt"
            ),
        ),
    ] {
        for recovery in [
            serde_json::json!({"kind":"none"}),
            serde_json::json!({"kind":"shell"}),
            serde_json::json!({"kind":"tool", "name":"tokenless_retrieve"}),
        ] {
            let fixture = TempDataDir::new().unwrap();
            let mut request: serde_json::Value =
                serde_json::from_str(&build_log_request(input, "success", fixture_tag)).unwrap();
            request["input"]["capabilities"]["recovery"] = recovery;
            let output = spawn_with_stdin(
                fixture
                    .command()
                    .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                    .env("TOKENLESS_STATS_ENABLED", "0")
                    .env("TOKENLESS_SLS_ENABLED", "0"),
                &["compress"],
                &request.to_string(),
            );
            assert!(
                output.status.success(),
                "{}",
                String::from_utf8_lossy(&output.stderr)
            );
            let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
            assert_eq!(response["protocol_version"], 2);
            let result = &response["result"];
            assert_eq!(result["disposition"], "applied");
            assert_eq!(result["content_type"], "build_log");
            assert_eq!(result["recoverability"], "lossless");
            assert_eq!(
                result["applied_operations"],
                serde_json::json!(["build_log_reduction"])
            );
            assert_eq!(result["stash_keys"], serde_json::json!([]));
            let compressed = result["output"].as_str().unwrap();
            assert!(compressed.contains(CC_COMPILE_HEADER));
            assert!(!compressed.contains("tokenless retrieve"));
            assert!(
                result["after_tokens"].as_u64().unwrap()
                    < result["before_tokens"].as_u64().unwrap()
            );
            let database = fixture.data_dir.join("stash.db");
            if database.exists() {
                assert_eq!(SqliteStore::new(database).unwrap().len(), 0);
            }
        }
    }

    let failed = include_str!(
        "../../tokenless-compressors/tests/fixtures/build_logs/cc_compile/brotli_clang_ninja_verbose_failure.txt"
    );
    let fixture = TempDataDir::new().unwrap();
    let request = build_log_request(failed, "error", "cmake --build /work/build-ninja-fail -v");
    let output = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &request,
    );
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["protocol_version"], 2);
    let result = &response["result"];
    assert_eq!(result["disposition"], "tool_error");
    assert_eq!(result["output"], failed);
    assert_eq!(result["applied_operations"], serde_json::json!([]));
    assert_eq!(result["stash_keys"], serde_json::json!([]));

    let mut partial_fail = String::new();
    for step in 1..=10 {
        partial_fail.push_str(&format!(
            "[{step}/12] /usr/bin/c++ -O2 -I/work/include -MD -MT CMakeFiles/app.dir/mod_{step:02}.cpp.o -MF CMakeFiles/app.dir/mod_{step:02}.cpp.o.d -o CMakeFiles/app.dir/mod_{step:02}.cpp.o -c /work/src/mod_{step:02}.cpp\n"
        ));
    }
    partial_fail.push_str(concat!(
        "[11/12] /usr/bin/c++ -O2 -I/work/include -MD -MT CMakeFiles/app.dir/broken.cpp.o -MF CMakeFiles/app.dir/broken.cpp.o.d -o CMakeFiles/app.dir/broken.cpp.o -c /work/src/broken.cpp\n",
        "FAILED: CMakeFiles/app.dir/broken.cpp.o \n",
        "/usr/bin/c++ -O2 -I/work/include -MD -MT CMakeFiles/app.dir/broken.cpp.o -MF CMakeFiles/app.dir/broken.cpp.o.d -o CMakeFiles/app.dir/broken.cpp.o -c /work/src/broken.cpp\n",
        "src/broken.cpp:12:5: error: use of undeclared identifier 'missing'\n",
        "ninja: build stopped: subcommand failed.\n",
    ));
    let fixture = TempDataDir::new().unwrap();
    let request = build_log_request(
        &partial_fail,
        "success",
        "cmake --build /work/build-ninja -v || true",
    );
    let output = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &request,
    );
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["protocol_version"], 2);
    let result = &response["result"];
    assert_eq!(result["disposition"], "applied");
    assert_eq!(result["recoverability"], "lossless");
    assert_eq!(result["stash_keys"], serde_json::json!([]));
    let compressed = result["output"].as_str().unwrap();
    assert!(compressed.contains(CC_COMPILE_HEADER));
    assert!(compressed.contains("FAILED: CMakeFiles/app.dir/broken.cpp.o \n"));
    assert!(
        compressed.contains("src/broken.cpp:12:5: error: use of undeclared identifier 'missing'\n")
    );
    assert!(compressed.contains("ninja: build stopped: subcommand failed.\n"));
    assert_eq!(
        literal_oracle::decode(compressed, CC_COMPILE_HEADER),
        partial_fail
    );

    let leading_custom = "[1/13] cd /work/build && /usr/bin/cmake -E copy_if_different /work/src/in.h /work/build/generated.h\n";
    let with_leading_gen = format!(
        "{leading_custom}{}",
        (2..=13)
            .map(|i| format!(
                "[{i}/13] /usr/bin/cc -O2 -I/work/build -MD -MT CMakeFiles/app.dir/src/m_{i:02}.c.o -MF CMakeFiles/app.dir/src/m_{i:02}.c.o.d -o CMakeFiles/app.dir/src/m_{i:02}.c.o -c /work/src/m_{i:02}.c\n"
            ))
            .collect::<String>()
    );
    let gen_fixture = TempDataDir::new().unwrap();
    let gen_req = build_log_request(&with_leading_gen, "success", "cmake --build build -v -j 2");
    let gen_out = spawn_with_stdin(
        gen_fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &gen_req,
    );
    assert!(gen_out.status.success());
    let gen_json: serde_json::Value = serde_json::from_slice(&gen_out.stdout).unwrap();
    let gen_result = &gen_json["result"];
    assert_eq!(gen_result["disposition"], "applied");
    assert_eq!(gen_result["content_type"], "build_log");
    assert_eq!(gen_result["recoverability"], "lossless");
    assert_eq!(gen_result["stash_keys"], serde_json::json!([]));
    assert!(
        gen_result["after_tokens"].as_u64().unwrap()
            < gen_result["before_tokens"].as_u64().unwrap()
    );
    let gen_text = gen_result["output"].as_str().unwrap();
    assert!(gen_text.starts_with(leading_custom));
    assert!(gen_text.contains(CC_COMPILE_HEADER));
    assert_eq!(
        literal_oracle::decode(gen_text, CC_COMPILE_HEADER),
        with_leading_gen
    );

    let chained_recipes = (1..=12)
        .map(|i| {
            format!(
                "cd /work/project && /usr/bin/gcc -O2 -Wall -c src/a_{i:02}.c -o obj/a_{i:02}.o && cp obj/a_{i:02}.o stage/a_{i:02}.o\n"
            )
        })
        .collect::<String>();
    let ninja_then_chained = format!(
        "{}make: Entering directory '/work/project'\n{chained_recipes}make: Leaving directory '/work/project'\n",
        (1..=6)
            .map(|i| format!(
                "[{i}/6] /usr/bin/cc -O2 -MD -MT CMakeFiles/n.dir/s_{i:02}.c.o -MF CMakeFiles/n.dir/s_{i:02}.c.o.d -o CMakeFiles/n.dir/s_{i:02}.c.o -c /work/s_{i:02}.c\n"
            ))
            .collect::<String>()
    );
    let chained_fixture = TempDataDir::new().unwrap();
    let chained_req = build_log_request(&ninja_then_chained, "success", "ninja -v && make");
    let chained_out = spawn_with_stdin(
        chained_fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &chained_req,
    );
    assert!(chained_out.status.success());
    let chained_json: serde_json::Value = serde_json::from_slice(&chained_out.stdout).unwrap();
    let chained_result = &chained_json["result"];
    assert_eq!(chained_result["disposition"], "applied");
    assert_eq!(chained_result["recoverability"], "lossless");
    assert_eq!(chained_result["stash_keys"], serde_json::json!([]));
    let chained_text = chained_result["output"].as_str().unwrap();
    assert!(chained_text.contains(CC_COMPILE_HEADER));
    assert!(chained_text.contains(&chained_recipes));
    assert_eq!(
        literal_oracle::decode(chained_text, CC_COMPILE_HEADER),
        ninja_then_chained
    );

    const CMAKE_HEADER: &str = "CMake/Ninja templates (id<TAB>fields; interleave with literals): ";
    let mixed_ninja = format!(
        "{}{}",
        (1..=24)
            .map(|i| format!("[{i}/26] Building C object CMakeFiles/app.dir/mod_{i:02}.c.o\n"))
            .collect::<String>(),
        concat!(
            "[25/26] /usr/bin/cc -O1 -DVARIANT=1 -MD -MT CMakeFiles/app.dir/v1.c.o -MF CMakeFiles/app.dir/v1.c.o.d -o CMakeFiles/app.dir/v1.c.o -c /work/src/v1.c\n",
            "[26/26] /usr/bin/cc -O2 -DVARIANT=2 -MD -MT CMakeFiles/app.dir/v2.c.o -MF CMakeFiles/app.dir/v2.c.o.d -o CMakeFiles/app.dir/v2.c.o -c /work/src/v2.c\n",
        )
    );
    let mixed_fixture = TempDataDir::new().unwrap();
    let mixed_req = build_log_request(&mixed_ninja, "success", "cmake --build build -v");
    let mixed_out = spawn_with_stdin(
        mixed_fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &mixed_req,
    );
    assert!(mixed_out.status.success());
    let mixed_json: serde_json::Value = serde_json::from_slice(&mixed_out.stdout).unwrap();
    let mixed_result = &mixed_json["result"];
    assert_eq!(mixed_result["disposition"], "applied");
    assert_eq!(mixed_result["content_type"], "build_log");
    assert_eq!(mixed_result["recoverability"], "lossless");
    assert_eq!(mixed_result["stash_keys"], serde_json::json!([]));
    assert!(
        mixed_result["after_tokens"].as_u64().unwrap()
            < mixed_result["before_tokens"].as_u64().unwrap()
    );
    let mixed_text = mixed_result["output"].as_str().unwrap();
    assert!(!mixed_text.contains(CC_COMPILE_HEADER));
    assert!(mixed_text.contains(CMAKE_HEADER));
    assert_eq!(
        literal_oracle::decode(mixed_text, CMAKE_HEADER),
        mixed_ninja
    );
}

#[test]
fn compress_post_tool_retrieve_wrapped_by_env_chdir_passes_through_byte_exact() {
    let fixture = TempDataDir::new().unwrap();
    let mut build_log = String::from("$ cargo build\n");
    for i in 0..30 {
        build_log.push_str(&format!(
            "   Compiling worker-crate-{i:02} v0.1.{i} (/workspace/crates/worker-crate-{i:02})\n"
        ));
    }
    build_log.push_str("Finished `dev` profile [unoptimized] target(s) in 1.2s\n");

    let initial = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &build_log_request(&build_log, "success", "env-chdir-retrieve"),
    );
    assert!(initial.status.success());
    let initial_json: serde_json::Value = serde_json::from_slice(&initial.stdout).unwrap();
    let hash = initial_json["result"]["stash_keys"][0]
        .as_str()
        .unwrap()
        .to_owned();

    let retrieved = fixture
        .command()
        .args(["retrieve", &hash])
        .output()
        .unwrap();
    assert!(retrieved.status.success());
    let payload = String::from_utf8(retrieved.stdout).unwrap();

    for command in [
        format!("tokenless retrieve {hash}"),
        format!("env -C /tmp/work tokenless retrieve {hash}"),
        format!("env -S 'tokenless retrieve {hash}'"),
        format!("env -S 'tokenless\\_retrieve\\_{hash}'"),
        format!("env -vS 'tokenless retrieve {hash}'"),
        format!("env --split-string='tokenless retrieve {hash}'"),
    ] {
        let req = serde_json::json!({
            "protocol_version": 2,
            "operation": "post_tool",
            "attribution": {
                "agent_id": "integration-agent",
                "session_id": "env-chdir-retrieve",
                "tool_use_id": "call-retrieve"
            },
            "input": {
                "result_kind": "tool",
                "tool_name": "Bash",
                "content": payload,
                "status": "success",
                "content_origin": "command_output",
                "command": command,
                "output_optimization": "none",
                "capabilities": {
                    "replace_output": true,
                    "recovery": {"kind": "shell"},
                    "replace_with_text": true
                }
            }
        });
        let post = spawn_with_stdin(
            fixture
                .command()
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0"),
            &["compress"],
            &req.to_string(),
        );
        assert!(post.status.success());
        let json: serde_json::Value = serde_json::from_slice(&post.stdout).unwrap();
        assert_eq!(json["result"]["disposition"], "passthrough", "{command}");
        assert_eq!(json["result"]["output"], payload, "{command}");
        assert_eq!(
            json["result"]["applied_operations"],
            serde_json::json!([]),
            "{command}"
        );
    }
}

#[test]
fn compress_post_tool_error_with_exit_code_routes_level_e1_and_e2() {
    let fixture = TempDataDir::new().unwrap();
    let mut content = "$ cargo build\n".to_owned();
    for index in 0..35 {
        content.push_str(&format!(
            "   Compiling package-{index:03} v0.1.{index} with extended telemetry output\n"
        ));
    }
    content.push_str("error[E0308]: mismatched types\n  --> src/main.rs:12:5\n");
    content.push_str("error: linker command not found\n");

    let e2_req = serde_json::json!({
        "protocol_version": 2,
        "operation": "post_tool",
        "attribution": {
            "agent_id": "integration-agent",
            "session_id": "error-exit-code",
            "tool_use_id": "call-e2"
        },
        "input": {
            "result_kind": "tool",
            "tool_name": "Bash",
            "content": content,
            "status": "error",
            "exit_code": 101,
            "content_origin": "command_output",
            "output_optimization": "none",
            "capabilities": {
                "replace_output": true,
                "recovery": {"kind": "shell"},
                "replace_with_text": true
            }
        }
    });
    let e2_out = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &e2_req.to_string(),
    );
    assert!(e2_out.status.success());
    let e2_json: serde_json::Value = serde_json::from_slice(&e2_out.stdout).unwrap();
    assert_eq!(e2_json["result"]["disposition"], "applied");
    assert_eq!(
        e2_json["result"]["applied_operations"],
        serde_json::json!(["build_log_reduction"])
    );
    assert!(e2_json["result"].get("additional_context").is_none());
    let compressed = e2_json["result"]["output"].as_str().unwrap();
    assert!(compressed.contains("error[E0308]"));
    assert!(compressed.contains("src/main.rs:12"));
    let hash = e2_json["result"]["stash_keys"][0].as_str().unwrap();
    let recovered = fixture.command().args(["retrieve", hash]).output().unwrap();
    assert!(recovered.status.success());
    assert!(
        String::from_utf8(recovered.stdout)
            .unwrap()
            .contains("Compiling package-015")
    );

    let e1_req = serde_json::json!({
        "protocol_version": 2,
        "operation": "post_tool",
        "attribution": {
            "agent_id": "integration-agent",
            "session_id": "error-exit-code",
            "tool_use_id": "call-e1"
        },
        "input": {
            "result_kind": "tool",
            "tool_name": "Bash",
            "content": content,
            "status": "error",
            "exit_code": 127,
            "content_origin": "command_output",
            "output_optimization": "none",
            "capabilities": {
                "replace_output": true,
                "recovery": {"kind": "shell"},
                "replace_with_text": true
            }
        }
    });
    let e1_out = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &e1_req.to_string(),
    );
    assert!(e1_out.status.success());
    let e1_json: serde_json::Value = serde_json::from_slice(&e1_out.stdout).unwrap();
    assert_eq!(e1_json["result"]["disposition"], "tool_error");
    assert_eq!(e1_json["result"]["output"], content);
    assert_eq!(e1_json["result"]["stash_keys"], serde_json::json!([]));
    assert!(e1_json["result"].get("additional_context").is_none());
}

#[test]
fn compress_post_tool_error_structured_json_preserves_failing_test_and_assertion() {
    let fixture = TempDataDir::new().unwrap();
    let mut records = (0..182)
        .map(|i| {
            serde_json::json!({
                "id": i,
                "status": "ok",
                "msg": format!("routine step {i:03} completed cleanly")
            })
        })
        .collect::<Vec<_>>();
    let test_fact = "test api::rejects_bad_input ... FAILED";
    let assertion_fact = "AssertionError: expected 400, received 200 for malformed request";
    records[90] = serde_json::json!({"id": 90, "status": "ok", "msg": test_fact});
    records[91] = serde_json::json!({"id": 91, "status": "ok", "msg": assertion_fact});
    let content = serde_json::to_string(&records).unwrap();

    let req = serde_json::json!({
        "protocol_version": 2,
        "operation": "post_tool",
        "attribution": {
            "agent_id": "integration-agent",
            "session_id": "error-json-guard",
            "tool_use_id": "call-json"
        },
        "input": {
            "result_kind": "tool",
            "tool_name": "Bash",
            "content": content,
            "status": "error",
            "exit_code": 1,
            "content_origin": "command_output",
            "output_optimization": "none",
            "capabilities": {
                "replace_output": true,
                "recovery": {"kind": "shell"},
                "replace_with_text": true
            }
        }
    });
    let out = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &req.to_string(),
    );
    assert!(out.status.success());
    let json: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
    let rendered = json["result"]["output"].as_str().unwrap();
    assert!(
        rendered.contains(test_fact),
        "missing `{test_fact}` in:\n{rendered}"
    );
    assert!(
        rendered.contains(assertion_fact),
        "missing `{assertion_fact}` in:\n{rendered}"
    );

    let mut sgr_records = (0..180)
        .map(|i| {
            serde_json::json!({
                "id": i,
                "status": "ok",
                "msg": format!("routine step {i:03} completed cleanly")
            })
        })
        .collect::<Vec<_>>();
    let sgr_err = "RuntimeError: failed to load configuration";
    sgr_records[90] = serde_json::json!({
        "id": 90,
        "status": "ok",
        "msg": format!("\u{1b}[31m{sgr_err}\u{1b}[0m")
    });
    let sgr_req = serde_json::json!({
        "protocol_version": 2,
        "operation": "post_tool",
        "attribution": {
            "agent_id": "integration-agent",
            "session_id": "error-json-sgr-guard",
            "tool_use_id": "call-json-sgr"
        },
        "input": {
            "result_kind": "tool",
            "tool_name": "Bash",
            "content": serde_json::to_string(&sgr_records).unwrap(),
            "status": "error",
            "exit_code": 1,
            "content_origin": "command_output",
            "output_optimization": "none",
            "capabilities": {
                "replace_output": true,
                "recovery": {"kind": "shell"},
                "replace_with_text": true
            }
        }
    });
    let sgr_out = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0"),
        &["compress"],
        &sgr_req.to_string(),
    );
    assert!(sgr_out.status.success());
    let sgr_json: serde_json::Value = serde_json::from_slice(&sgr_out.stdout).unwrap();
    let sgr_rendered = sgr_json["result"]["output"].as_str().unwrap();
    assert!(
        sgr_rendered.contains(sgr_err),
        "missing `{sgr_err}` in:\n{sgr_rendered}"
    );
}

#[test]
fn stats_prune_older_than_deletes_old_records_artifacts_and_retrieve_events() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    let stats_db = fixture.data_dir.join("stats.db");
    std::fs::create_dir_all(&fixture.data_dir).unwrap();
    let recorder = StatsRecorder::new(&stats_db).unwrap();

    let old_ts = chrono::Local::now() - chrono::Duration::days(45);
    let recent_ts = chrono::Local::now() - chrono::Duration::days(3);
    let old_id = recorder
        .record(
            &StatsRecord::new(
                OperationType::CompressResponse,
                "cli".into(),
                1000,
                250,
                400,
                100,
            )
            .with_timestamp(old_ts)
            .with_text("old-before".into(), "old-after".into()),
        )
        .unwrap();
    let recent_id = recorder
        .record(
            &StatsRecord::new(
                OperationType::CompressResponse,
                "cli".into(),
                800,
                200,
                300,
                75,
            )
            .with_timestamp(recent_ts)
            .with_text("new-before".into(), "new-after".into()),
        )
        .unwrap();
    recorder
        .record_artifacts(old_id, "json_truncation", &["a".repeat(24)])
        .unwrap();
    recorder
        .record_artifacts(recent_id, "json_truncation", &["b".repeat(24)])
        .unwrap();
    let old_ret = recorder
        .record_retrieve_event(
            &"a".repeat(24),
            "hit",
            "cli",
            Some(30),
            None,
            None,
            None,
            None,
        )
        .unwrap();
    {
        let conn = rusqlite::Connection::open(&stats_db).unwrap();
        let old_ns = old_ts.timestamp_nanos_opt().unwrap();
        conn.execute(
            "UPDATE retrieve_events SET timestamp = ?1, timestamp_ns = ?2 WHERE id = ?3",
            rusqlite::params![old_ts.to_rfc3339(), old_ns, old_ret],
        )
        .unwrap();
    }
    drop(recorder);

    let out = fixture
        .command()
        .args(["stats", "prune", "--older-than", "30", "--json"])
        .output()
        .unwrap();
    assert!(
        out.status.success(),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    let report: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(report["schema_version"], "1.0");
    assert_eq!(report["stats_rows_deleted"], 1);
    assert_eq!(report["text_rows_trimmed"], 0);
    assert_eq!(report["artifacts_deleted"], 1);
    assert_eq!(report["retrieve_events_deleted"], 1);
    assert_eq!(report["compacted"], false);

    let reopened = StatsRecorder::new(&stats_db).unwrap();
    assert_eq!(reopened.count().unwrap(), 1);
    assert!(reopened.record_by_id(old_id).unwrap().is_none());
    assert!(reopened.record_by_id(recent_id).unwrap().is_some());
}

#[test]
fn stats_prune_trim_text_and_compact_preserves_summary_and_shrinks_db() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    let stats_db = fixture.data_dir.join("stats.db");
    std::fs::create_dir_all(&fixture.data_dir).unwrap();
    let recorder = StatsRecorder::new(&stats_db).unwrap();

    let old_ts = chrono::Local::now() - chrono::Duration::days(15);
    let recent_ts = chrono::Local::now() - chrono::Duration::days(1);
    let big_before = "X".repeat(256 * 1024);
    let big_after = "Y".repeat(128 * 1024);
    let mut old_ids = Vec::new();
    for _ in 0..8 {
        old_ids.push(
            recorder
                .record(
                    &StatsRecord::new(
                        OperationType::CompressResponse,
                        "cli".into(),
                        big_before.len(),
                        65_536,
                        big_after.len(),
                        32_768,
                    )
                    .with_timestamp(old_ts)
                    .with_text(big_before.clone(), big_after.clone()),
                )
                .unwrap(),
        );
    }
    recorder
        .record(
            &StatsRecord::new(
                OperationType::CompressResponse,
                "cli".into(),
                1000,
                250,
                400,
                100,
            )
            .with_timestamp(recent_ts)
            .with_text("keep-before".into(), "keep-after".into()),
        )
        .unwrap();
    recorder.checkpoint_wal().unwrap();
    let size_before = std::fs::metadata(&stats_db).unwrap().len();
    drop(recorder);

    let out = fixture
        .command()
        .args([
            "stats",
            "prune",
            "--older-than",
            "7",
            "--trim-text",
            "--compact",
            "--json",
        ])
        .output()
        .unwrap();
    assert!(
        out.status.success(),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    let report: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(report["text_rows_trimmed"], 8);
    assert_eq!(report["stats_rows_deleted"], 0);
    assert_eq!(report["compacted"], true);
    assert_eq!(report["reclaim"]["vacuum_completed"], true);

    let size_after = std::fs::metadata(&stats_db).unwrap().len();
    assert!(
        size_after < size_before / 4,
        "expected compacted DB to shrink: before={size_before}, after={size_after}"
    );
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            std::fs::metadata(&stats_db).unwrap().permissions().mode() & 0o777,
            0o600
        );
    }

    // Aggregate summary counts stay intact.
    let summary = fixture
        .command()
        .args(["stats", "summary", "--json"])
        .output()
        .unwrap();
    assert!(summary.status.success());
    let summary_json: serde_json::Value = serde_json::from_slice(&summary.stdout).unwrap();
    assert_eq!(summary_json["total"]["records"], 9);

    // Trimmed record shows no stored text content.
    let show = fixture
        .command()
        .args(["stats", "show", &old_ids[0].to_string()])
        .output()
        .unwrap();
    assert!(show.status.success());
    assert!(
        String::from_utf8_lossy(&show.stdout).contains("(no text content stored)"),
        "{}",
        String::from_utf8_lossy(&show.stdout)
    );
}

#[test]
fn stats_prune_uses_env_policy_and_rejects_missing_or_zero_days() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    let stats_db = fixture.data_dir.join("stats.db");
    std::fs::create_dir_all(&fixture.data_dir).unwrap();
    let recorder = StatsRecorder::new(&stats_db).unwrap();
    let old_ts = chrono::Local::now() - chrono::Duration::days(20);
    let very_old_ts = chrono::Local::now() - chrono::Duration::days(45);
    recorder
        .record(
            &StatsRecord::new(
                OperationType::CompressResponse,
                "cli".into(),
                1000,
                250,
                400,
                100,
            )
            .with_timestamp(old_ts)
            .with_text("old".into(), "old2".into()),
        )
        .unwrap();
    let expired_id = recorder
        .record(
            &StatsRecord::new(
                OperationType::CompressResponse,
                "cli".into(),
                1000,
                250,
                400,
                100,
            )
            .with_timestamp(very_old_ts)
            .with_text("expired".into(), "expired2".into()),
        )
        .unwrap();
    drop(recorder);

    let zero_err = fixture
        .command()
        .args(["stats", "prune", "--older-than", "0"])
        .output()
        .unwrap();
    assert_eq!(zero_err.status.code(), Some(2));

    let disabled_err = fixture
        .command()
        .env("TOKENLESS_STATS_RETENTION_DAYS", "0")
        .env("TOKENLESS_STATS_TEXT_RETENTION_DAYS", "0")
        .args(["stats", "prune"])
        .output()
        .unwrap();
    assert_eq!(disabled_err.status.code(), Some(2));

    let env_prune = fixture
        .command()
        .env("TOKENLESS_STATS_RETENTION_DAYS", "10")
        .env("TOKENLESS_STATS_TEXT_RETENTION_DAYS", "0")
        .args(["stats", "prune", "--json"])
        .output()
        .unwrap();
    assert!(
        env_prune.status.success(),
        "{}",
        String::from_utf8_lossy(&env_prune.stderr)
    );
    let report: serde_json::Value = serde_json::from_slice(&env_prune.stdout).unwrap();
    assert_eq!(report["stats_rows_deleted"], 2);
    assert!(
        StatsRecorder::new(&stats_db)
            .unwrap()
            .record_by_id(expired_id)
            .unwrap()
            .is_none()
    );
}

#[test]
fn stats_compact_and_clear_reclaim_disk_space() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    let stats_db = fixture.data_dir.join("stats.db");
    std::fs::create_dir_all(&fixture.data_dir).unwrap();
    let recorder = StatsRecorder::new(&stats_db).unwrap();
    let big_before = "A".repeat(256 * 1024);
    let big_after = "B".repeat(128 * 1024);
    for _ in 0..6 {
        recorder
            .record(
                &StatsRecord::new(
                    OperationType::CompressResponse,
                    "cli".into(),
                    big_before.len(),
                    65_536,
                    big_after.len(),
                    32_768,
                )
                .with_text(big_before.clone(), big_after.clone()),
            )
            .unwrap();
    }
    recorder.checkpoint_wal().unwrap();
    let full_size = std::fs::metadata(&stats_db).unwrap().len();
    drop(recorder);

    // Delete via raw SQL to leave freelist pages, then reclaim with `stats compact`.
    let conn = rusqlite::Connection::open(&stats_db).unwrap();
    conn.execute("DELETE FROM stats", []).unwrap();
    drop(conn);

    let compact = fixture
        .command()
        .args(["stats", "compact", "--json"])
        .output()
        .unwrap();
    assert!(
        compact.status.success(),
        "{}",
        String::from_utf8_lossy(&compact.stderr)
    );
    let json: serde_json::Value = serde_json::from_slice(&compact.stdout).unwrap();
    assert_eq!(json["schema_version"], "1.0");
    assert_eq!(json["vacuum_completed"], true);
    assert!(std::fs::metadata(&stats_db).unwrap().len() < full_size / 4);

    // Refill, then verify `stats clear --yes` also reclaims disk space and keeps 0600.
    let recorder = StatsRecorder::new(&stats_db).unwrap();
    for _ in 0..6 {
        recorder
            .record(
                &StatsRecord::new(
                    OperationType::CompressResponse,
                    "cli".into(),
                    big_before.len(),
                    65_536,
                    big_after.len(),
                    32_768,
                )
                .with_text(big_before.clone(), big_after.clone()),
            )
            .unwrap();
    }
    drop(recorder);

    let clear = fixture
        .command()
        .args(["stats", "clear", "--yes"])
        .output()
        .unwrap();
    assert!(
        clear.status.success(),
        "{}",
        String::from_utf8_lossy(&clear.stderr)
    );
    assert!(std::fs::metadata(&stats_db).unwrap().len() < full_size / 4);
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            std::fs::metadata(&stats_db).unwrap().permissions().mode() & 0o777,
            0o600
        );
    }
}

#[test]
fn stats_status_reports_retention_overrides() {
    let output = tokenless_bin()
        .env("TOKENLESS_STATS_RETENTION_DAYS", "30")
        .env("TOKENLESS_STATS_TEXT_RETENTION_DAYS", "0")
        .args(["stats", "status"])
        .output()
        .unwrap();
    assert!(output.status.success());
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(
        stdout.contains("Stats retention: 30 days (via env override)"),
        "{stdout}"
    );
    assert!(
        stdout.contains("Text retention:  unlimited (via env override)"),
        "{stdout}"
    );
}

#[cfg(unix)]
#[test]
fn rtk_only_writes_advance_periodic_retention_and_honor_disabled_env() {
    fn seed_rtk_only_db(stats_db: &std::path::Path) -> i64 {
        let conn = rusqlite::Connection::open(stats_db).unwrap();
        conn.execute_batch(
            "CREATE TABLE stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                operation TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                source_pid INTEGER,
                session_id TEXT,
                tool_use_id TEXT,
                before_chars INTEGER NOT NULL,
                before_tokens INTEGER NOT NULL,
                after_chars INTEGER NOT NULL,
                after_tokens INTEGER NOT NULL,
                before_text TEXT,
                after_text TEXT
            );",
        )
        .unwrap();
        let old_ts = (chrono::Utc::now() - chrono::Duration::days(45)).to_rfc3339();
        let recent_ts = chrono::Utc::now().to_rfc3339();
        conn.execute(
            "INSERT INTO stats (
                timestamp, operation, agent_id, before_chars, before_tokens,
                after_chars, after_tokens, before_text, after_text
             ) VALUES (?1, 'rewrite-command', 'cli', 400, 100, 120, 30, 'old-before', 'old-after')",
            [&old_ts],
        )
        .unwrap();
        let expired_id = conn.last_insert_rowid();
        for index in 2..StatsRecorder::AUTO_RETENTION_INTERVAL {
            conn.execute(
                "INSERT INTO stats (
                    timestamp, operation, agent_id, before_chars, before_tokens,
                    after_chars, after_tokens, before_text, after_text
                 ) VALUES (?1, 'rewrite-command', 'cli', 400, 100, 120, 30, ?2, 'new-after')",
                rusqlite::params![recent_ts, format!("recent-{index}")],
            )
            .unwrap();
        }
        expired_id
    }

    fn setup_workspace(root: &std::path::Path) -> (std::path::PathBuf, std::path::PathBuf) {
        let home = root.join("home");
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&home).unwrap();
        std::fs::create_dir_all(&workspace).unwrap();
        for index in 0..20 {
            std::fs::write(workspace.join(format!("item_{index:02}.txt")), "x").unwrap();
        }
        (home, workspace)
    }

    // 1. Disabled retention via env preserves row 1 when RTK writes row 64.
    let Some(disabled_fixture) = TempDataDir::new() else {
        return;
    };
    std::fs::create_dir_all(&disabled_fixture.data_dir).unwrap();
    let disabled_db = disabled_fixture.data_dir.join("stats.db");
    let disabled_expired_id = seed_rtk_only_db(&disabled_db);
    let (home1, workspace1) = setup_workspace(&disabled_fixture.root);
    let disabled_out = disabled_fixture
        .command()
        .env("HOME", &home1)
        .env("XDG_CONFIG_HOME", home1.join(".config"))
        .env("XDG_DATA_HOME", home1.join(".local/share"))
        .env("TOKENLESS_STATS_ENABLED", "1")
        .env("TOKENLESS_STATS_RETENTION_DAYS", "0")
        .env("TOKENLESS_STATS_TEXT_RETENTION_DAYS", "0")
        .args(["rtk", "ls"])
        .arg(&workspace1)
        .output()
        .unwrap();
    assert!(
        disabled_out.status.success(),
        "{}",
        String::from_utf8_lossy(&disabled_out.stderr)
    );
    assert!(
        disabled_out.stderr.is_empty(),
        "unexpected stderr: {}",
        String::from_utf8_lossy(&disabled_out.stderr)
    );
    {
        let conn = rusqlite::Connection::open(&disabled_db).unwrap();
        let total: i64 = conn
            .query_row("SELECT COUNT(*) FROM stats", [], |row| row.get(0))
            .unwrap();
        assert_eq!(total, StatsRecorder::AUTO_RETENTION_INTERVAL);
        let preserved: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM stats WHERE id = ?1",
                [disabled_expired_id],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(preserved, 1);
    }

    // 2. Enabled retention cleans the 45-day-old row on RTK's 64th row without altering stderr.
    let Some(enabled_fixture) = TempDataDir::new() else {
        return;
    };
    std::fs::create_dir_all(&enabled_fixture.data_dir).unwrap();
    let enabled_db = enabled_fixture.data_dir.join("stats.db");
    let enabled_expired_id = seed_rtk_only_db(&enabled_db);
    let (home2, workspace2) = setup_workspace(&enabled_fixture.root);
    let enabled_out = enabled_fixture
        .command()
        .env("HOME", &home2)
        .env("XDG_CONFIG_HOME", home2.join(".config"))
        .env("XDG_DATA_HOME", home2.join(".local/share"))
        .env("TOKENLESS_STATS_ENABLED", "1")
        .env("TOKENLESS_STATS_RETENTION_DAYS", "30")
        .env("TOKENLESS_STATS_TEXT_RETENTION_DAYS", "7")
        .args(["rtk", "ls"])
        .arg(&workspace2)
        .output()
        .unwrap();
    assert!(
        enabled_out.status.success(),
        "{}",
        String::from_utf8_lossy(&enabled_out.stderr)
    );
    assert!(
        enabled_out.stderr.is_empty(),
        "unexpected stderr: {}",
        String::from_utf8_lossy(&enabled_out.stderr)
    );
    {
        let conn = rusqlite::Connection::open(&enabled_db).unwrap();
        let remaining_expired: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM stats WHERE id = ?1",
                [enabled_expired_id],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(remaining_expired, 0);
        let total: i64 = conn
            .query_row("SELECT COUNT(*) FROM stats", [], |row| row.get(0))
            .unwrap();
        assert_eq!(total, StatsRecorder::AUTO_RETENTION_INTERVAL - 1);
        let watermark: i64 = conn
            .query_row(
                "SELECT last_retention_row_id FROM stats_maintenance WHERE singleton = 1",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(watermark, StatsRecorder::AUTO_RETENTION_INTERVAL);
    }
}

#[cfg(unix)]
#[test]
fn rtk_read_only_gain_does_not_prune_or_trim_stats() {
    let Some(fixture) = TempDataDir::new() else {
        return;
    };
    std::fs::create_dir_all(&fixture.data_dir).unwrap();
    let stats_db = fixture.data_dir.join("stats.db");

    let (expired_id, mid_id) = {
        let conn = rusqlite::Connection::open(&stats_db).unwrap();
        conn.execute_batch(
            "CREATE TABLE stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                operation TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                source_pid INTEGER,
                session_id TEXT,
                tool_use_id TEXT,
                before_chars INTEGER NOT NULL,
                before_tokens INTEGER NOT NULL,
                after_chars INTEGER NOT NULL,
                after_tokens INTEGER NOT NULL,
                before_text TEXT,
                after_text TEXT
            );",
        )
        .unwrap();
        let old_ts = (chrono::Utc::now() - chrono::Duration::days(45)).to_rfc3339();
        let mid_ts = (chrono::Utc::now() - chrono::Duration::days(15)).to_rfc3339();
        let recent_ts = chrono::Utc::now().to_rfc3339();

        conn.execute(
            "INSERT INTO stats (
                timestamp, operation, agent_id, before_chars, before_tokens,
                after_chars, after_tokens, before_text, after_text
             ) VALUES (?1, 'rewrite-command', 'cli', 400, 100, 120, 30, 'old-before', 'old-after')",
            [&old_ts],
        )
        .unwrap();
        let expired_id = conn.last_insert_rowid();

        conn.execute(
            "INSERT INTO stats (
                timestamp, operation, agent_id, before_chars, before_tokens,
                after_chars, after_tokens, before_text, after_text
             ) VALUES (?1, 'rewrite-command', 'cli', 400, 100, 120, 30, 'mid-before', 'mid-after')",
            [&mid_ts],
        )
        .unwrap();
        let mid_id = conn.last_insert_rowid();

        for index in 3..=StatsRecorder::AUTO_RETENTION_INTERVAL {
            conn.execute(
                "INSERT INTO stats (
                    timestamp, operation, agent_id, before_chars, before_tokens,
                    after_chars, after_tokens, before_text, after_text
                 ) VALUES (?1, 'rewrite-command', 'cli', 400, 100, 120, 30, ?2, 'new-after')",
                rusqlite::params![recent_ts, format!("recent-{index}")],
            )
            .unwrap();
        }
        (expired_id, mid_id)
    };

    let home = fixture.root.join("home");
    let workspace = fixture.root.join("workspace");
    std::fs::create_dir_all(&home).unwrap();
    std::fs::create_dir_all(&workspace).unwrap();
    for index in 0..20 {
        std::fs::write(workspace.join(format!("item_{index:02}.txt")), "x").unwrap();
    }

    let gain_out = fixture
        .command()
        .env("HOME", &home)
        .env("XDG_CONFIG_HOME", home.join(".config"))
        .env("XDG_DATA_HOME", home.join(".local/share"))
        .env("TOKENLESS_STATS_ENABLED", "1")
        .env("TOKENLESS_STATS_RETENTION_DAYS", "30")
        .env("TOKENLESS_STATS_TEXT_RETENTION_DAYS", "7")
        .args(["rtk", "gain"])
        .output()
        .unwrap();
    assert!(
        gain_out.status.success(),
        "{}",
        String::from_utf8_lossy(&gain_out.stderr)
    );

    {
        let conn = rusqlite::Connection::open(&stats_db).unwrap();
        let (total, max_id): (i64, i64) = conn
            .query_row(
                "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM stats",
                [],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        assert_eq!(total, StatsRecorder::AUTO_RETENTION_INTERVAL);
        assert_eq!(max_id, StatsRecorder::AUTO_RETENTION_INTERVAL);

        let (old_before, old_after): (Option<String>, Option<String>) = conn
            .query_row(
                "SELECT before_text, after_text FROM stats WHERE id = ?1",
                [expired_id],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        assert_eq!(old_before.as_deref(), Some("old-before"));
        assert_eq!(old_after.as_deref(), Some("old-after"));

        let (mid_before, mid_after): (Option<String>, Option<String>) = conn
            .query_row(
                "SELECT before_text, after_text FROM stats WHERE id = ?1",
                [mid_id],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        assert_eq!(mid_before.as_deref(), Some("mid-before"));
        assert_eq!(mid_after.as_deref(), Some("mid-after"));

        let maintenance_exists: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'stats_maintenance'",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(maintenance_exists, 0);
    }

    // A saving RTK command writes row 65 and triggers sampled cleanup.
    let ls_out = fixture
        .command()
        .env("HOME", &home)
        .env("XDG_CONFIG_HOME", home.join(".config"))
        .env("XDG_DATA_HOME", home.join(".local/share"))
        .env("TOKENLESS_STATS_ENABLED", "1")
        .env("TOKENLESS_STATS_RETENTION_DAYS", "30")
        .env("TOKENLESS_STATS_TEXT_RETENTION_DAYS", "7")
        .args(["rtk", "ls"])
        .arg(&workspace)
        .output()
        .unwrap();
    assert!(
        ls_out.status.success(),
        "{}",
        String::from_utf8_lossy(&ls_out.stderr)
    );
    assert!(
        ls_out.stderr.is_empty(),
        "unexpected stderr: {}",
        String::from_utf8_lossy(&ls_out.stderr)
    );

    {
        let conn = rusqlite::Connection::open(&stats_db).unwrap();
        let remaining_expired: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM stats WHERE id = ?1",
                [expired_id],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(remaining_expired, 0);

        let total: i64 = conn
            .query_row("SELECT COUNT(*) FROM stats", [], |row| row.get(0))
            .unwrap();
        assert_eq!(total, StatsRecorder::AUTO_RETENTION_INTERVAL);

        let (mid_before, mid_after): (Option<String>, Option<String>) = conn
            .query_row(
                "SELECT before_text, after_text FROM stats WHERE id = ?1",
                [mid_id],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        assert!(mid_before.is_none());
        assert!(mid_after.is_none());

        let watermark: i64 = conn
            .query_row(
                "SELECT last_retention_row_id FROM stats_maintenance WHERE singleton = 1",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(watermark, StatsRecorder::AUTO_RETENTION_INTERVAL + 1);
    }
}

#[test]
fn compress_honors_rtk_rollout_and_dual_end_exclude_commands_env_overrides() {
    let fixture = TempDataDir::new().unwrap();

    // PreTool: flipping `vcs` to `posttool_native` keeps `git status` native
    // across the rewrite-child process boundary, while leaving `gh pr list`
    // (`cloud_net`) on RTK unless `cloud_net` is also switched or excluded.
    let pre_tool_req = |command: &str| {
        serde_json::json!({
            "protocol_version": 2,
            "operation": "pre_tool",
            "attribution": {
                "agent_id": "integration-agent",
                "session_id": "rollout-env-session",
                "tool_use_id": "call-pre"
            },
            "input": {
                "tool_name": "Bash",
                "arguments": { "command": command },
                "command_field": "command",
                "capabilities": {
                    "replace_arguments": true,
                    "block_and_suggest": false
                }
            }
        })
        .to_string()
    };

    let git_default_out = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0")
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_RTK_ROLLOUT", r#"{"vcs":"pretool_rtk"}"#)
            .env("TOKENLESS_EXCLUDE_COMMANDS", "[]"),
        &["compress"],
        &pre_tool_req("git status"),
    );
    assert!(git_default_out.status.success());
    let git_default: serde_json::Value = serde_json::from_slice(&git_default_out.stdout).unwrap();
    assert_eq!(git_default["result"]["action"], "replace_arguments");
    assert_eq!(git_default["result"]["output_optimization"], "rtk");

    let git_native_out = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0")
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_RTK_ROLLOUT", r#"{"vcs":"posttool_native"}"#)
            .env("TOKENLESS_EXCLUDE_COMMANDS", "[]"),
        &["compress"],
        &pre_tool_req("git status"),
    );
    assert!(git_native_out.status.success());
    let git_native: serde_json::Value = serde_json::from_slice(&git_native_out.stdout).unwrap();
    assert_eq!(git_native["result"]["action"], "passthrough");
    assert_eq!(git_native["result"]["output_optimization"], "none");

    let gh_under_vcs_out = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0")
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env(
                "TOKENLESS_RTK_ROLLOUT",
                r#"{"vcs":"posttool_native","cloud_net":"pretool_rtk"}"#,
            )
            .env("TOKENLESS_EXCLUDE_COMMANDS", "[]"),
        &["compress"],
        &pre_tool_req("gh pr list"),
    );
    assert!(gh_under_vcs_out.status.success());
    let gh_under_vcs: serde_json::Value = serde_json::from_slice(&gh_under_vcs_out.stdout).unwrap();
    assert_eq!(gh_under_vcs["result"]["action"], "replace_arguments");
    assert_eq!(gh_under_vcs["result"]["output_optimization"], "rtk");

    let gh_cloud_native_out = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0")
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env(
                "TOKENLESS_RTK_ROLLOUT",
                r#"{"cloud_net":"posttool_native"}"#,
            )
            .env("TOKENLESS_EXCLUDE_COMMANDS", "[]"),
        &["compress"],
        &pre_tool_req("gh pr list"),
    );
    assert!(gh_cloud_native_out.status.success());
    let gh_cloud_native: serde_json::Value =
        serde_json::from_slice(&gh_cloud_native_out.stdout).unwrap();
    assert_eq!(gh_cloud_native["result"]["action"], "passthrough");

    let git_excluded_out = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0")
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_RTK_ROLLOUT", r#"{"vcs":"pretool_rtk"}"#)
            .env("TOKENLESS_EXCLUDE_COMMANDS", r#"["git status"]"#),
        &["compress"],
        &pre_tool_req("git status"),
    );
    assert!(git_excluded_out.status.success());
    let git_excluded: serde_json::Value = serde_json::from_slice(&git_excluded_out.stdout).unwrap();
    assert_eq!(git_excluded["result"]["action"], "passthrough");

    // PostTool: `exclude_commands` also passes command output through verbatim
    // on both success and diagnostic error paths.
    let payload = serde_json::to_string_pretty(
        &(0..30)
            .map(|i| serde_json::json!({"index": i, "payload": "x".repeat(40)}))
            .collect::<Vec<_>>(),
    )
    .unwrap();
    let post_req = serde_json::json!({
        "protocol_version": 2,
        "operation": "post_tool",
        "attribution": {
            "agent_id": "integration-agent",
            "session_id": "rollout-env-session",
            "tool_use_id": "call-post"
        },
        "input": {
            "result_kind": "tool",
            "tool_name": "Bash",
            "command": "custom-cli --json",
            "content": payload,
            "status": "success",
            "content_origin": "command_output",
            "output_optimization": "none",
            "capabilities": {
                "replace_output": true,
                "recovery": {"kind": "shell"},
                "replace_with_text": true
            }
        }
    });
    let excluded_post = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0")
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_EXCLUDE_COMMANDS", r#"["custom-cli"]"#),
        &["compress"],
        &post_req.to_string(),
    );
    assert!(excluded_post.status.success());
    let excluded_json: serde_json::Value = serde_json::from_slice(&excluded_post.stdout).unwrap();
    assert_eq!(excluded_json["result"]["disposition"], "passthrough");
    assert_eq!(excluded_json["result"]["output"], payload);

    let cleared_post = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0")
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_EXCLUDE_COMMANDS", "[]"),
        &["compress"],
        &post_req.to_string(),
    );
    assert!(cleared_post.status.success());
    let cleared_json: serde_json::Value = serde_json::from_slice(&cleared_post.stdout).unwrap();
    assert_eq!(cleared_json["result"]["disposition"], "applied");
    assert!(
        cleared_json["result"]["output"].as_str().unwrap().len() < payload.len(),
        "clearing exclude_commands must restore PostTool compression"
    );

    // Excluded PostTool command must pass through without opening Stash, even
    // when the configured stash_db path cannot be opened (e.g. a directory).
    let broken_stash = fixture.data_dir.join("stash-dir");
    std::fs::create_dir_all(&broken_stash).unwrap();
    let excluded_broken_stash = spawn_with_stdin(
        fixture
            .command()
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0")
            .env("TOKENLESS_COMPRESSION_ENABLED", "1")
            .env("TOKENLESS_EXCLUDE_COMMANDS", r#"["custom-cli"]"#),
        &["compress", "--stash-db", broken_stash.to_str().unwrap()],
        &post_req.to_string(),
    );
    assert!(
        excluded_broken_stash.status.success(),
        "excluded PostTool must not fail opening stash: {}",
        String::from_utf8_lossy(&excluded_broken_stash.stderr)
    );
    let broken_json: serde_json::Value =
        serde_json::from_slice(&excluded_broken_stash.stdout).unwrap();
    assert_eq!(broken_json["result"]["disposition"], "passthrough");
    assert_eq!(broken_json["result"]["output"], payload);
}

fn scope_summary(data: &std::path::Path, limit: Option<usize>, json: bool) -> String {
    let mut command = tokenless_bin();
    command
        .env("TOKENLESS_DATA_DIR", data)
        .env_remove("TOKENLESS_STATS_DB")
        .env_remove("TOKENLESS_STASH_DB")
        .args(["stats", "summary"]);
    if let Some(limit) = limit {
        command.args(["--limit", &limit.to_string()]);
    }
    if json {
        command.arg("--json");
    }
    let output = command.output().unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    String::from_utf8(output.stdout).unwrap()
}

fn scope_record(mode: CompressionMode) -> StatsRecord {
    StatsRecord::new(
        OperationType::CompressResponse,
        "scope-test".into(),
        100,
        20,
        50,
        10,
    )
    .with_mode(mode)
}

#[test]
fn stats_summary_compare_rejects_partial_sessions() {
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("stats.db");
    let recorder = StatsRecorder::new(&path).unwrap();
    let active = scope_record(CompressionMode::Active).with_session_id("active");
    let older = recorder.record(&active).unwrap();
    // Identical timestamps exercise the ID tie-breaker for --limit 1.
    recorder.record(&active).unwrap();
    recorder
        .record(&scope_record(CompressionMode::DryRun).with_session_id("base"))
        .unwrap();
    rusqlite::Connection::open(&path)
        .unwrap()
        .execute(
            "UPDATE stats SET applied_operations = '[' WHERE id = ?",
            [older],
        )
        .unwrap();

    let compare = |args: &[&str]| {
        tokenless_bin()
            .env("TOKENLESS_DATA_DIR", temp.path())
            .env_remove("TOKENLESS_STATS_DB")
            .args(["stats", "summary", "--compare", "base", "active"])
            .args(args)
            .output()
            .unwrap()
    };
    let limited = compare(&["--limit", "1", "--json"]);
    assert!(limited.status.success());
    let report: serde_json::Value = serde_json::from_slice(&limited.stdout).unwrap();
    assert_eq!(report["tokenless_tokens"], active.after_tokens);

    for args in [&[][..], &["--json"][..]] {
        let output = compare(args);
        assert_eq!(output.status.code(), Some(1));
        assert!(output.stdout.is_empty());
        assert!(String::from_utf8_lossy(&output.stderr).contains("Failed to query tokenless"));
    }
}

#[test]
fn summary_limited_window_does_not_mix_global_retrieval_costs() {
    let temp = tempfile::tempdir().unwrap();
    let recorder = StatsRecorder::new(temp.path().join("stats.db")).unwrap();
    for _ in 0..2 {
        recorder
            .record(&scope_record(CompressionMode::Active))
            .unwrap();
    }
    recorder
        .record_retrieve_event(
            "0123456789abcdef01234567",
            "hit",
            "cli",
            Some(15),
            None,
            None,
            None,
            None,
        )
        .unwrap();
    for limit in [Some(1), Some(2), Some(3), None] {
        let report: serde_json::Value =
            serde_json::from_str(&scope_summary(temp.path(), limit, true)).unwrap();
        let text = scope_summary(temp.path(), limit, false);
        let selected = if limit == Some(1) { 1 } else { 2 };
        assert_eq!(report["total"]["records"], selected);
        assert_eq!(
            report["summary_scope"],
            serde_json::json!({
                "records_selected": selected, "records_total": 2, "complete": selected == 2,
            })
        );
        assert_eq!(report["attribution"]["gross_savings_tokens"], selected * 10);
        if selected == 1 {
            for key in [
                "retrieved_tokens",
                "net_savings_tokens",
                "retrieve_hits",
                "retrieve_misses",
                "retrieve_errors",
            ] {
                assert!(report["attribution"].get(key).is_none(), "{key}: {report}");
            }
            assert!(text.contains("1 of 2 stored records"));
            assert!(text.contains("Retrieval and net savings omitted"));
            assert!(!text.contains("Net Savings:"));
        } else {
            assert_eq!(report["attribution"]["net_savings_tokens"], 5);
            assert_eq!(report["attribution"]["retrieved_tokens"], 15);
            assert!(text.contains("Net Savings:    5 tokens"));
        }
    }
}

#[test]
fn summary_scope_counts_dry_run_rows_before_filtering() {
    let temp = tempfile::tempdir().unwrap();
    let recorder = StatsRecorder::new(temp.path().join("stats.db")).unwrap();
    recorder
        .record(&scope_record(CompressionMode::Active))
        .unwrap();
    recorder
        .record(&scope_record(CompressionMode::DryRun))
        .unwrap();
    for (limit, complete, active) in [(Some(1), false, 0), (Some(2), true, 1)] {
        let report: serde_json::Value =
            serde_json::from_str(&scope_summary(temp.path(), limit, true)).unwrap();
        assert_eq!(report["total"]["records"], active);
        assert_eq!(report["dry_run_records_excluded"], 1);
        assert_eq!(report["summary_scope"]["records_total"], 2);
        assert_eq!(report["summary_scope"]["complete"], complete);
        assert_eq!(
            report["attribution"].get("net_savings_tokens").is_some(),
            complete
        );
    }
}

#[test]
fn summary_default_cap_discloses_incomplete_history() {
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("stats.db");
    let recorder = StatsRecorder::new(&path).unwrap();
    recorder
        .record(&scope_record(CompressionMode::Active))
        .unwrap();
    // Populate the large fixture in one SQL statement without 10,000 fsyncs.
    let conn = rusqlite::Connection::open(&path).unwrap();
    conn.execute_batch("WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n WHERE x<10000)
        INSERT INTO stats (timestamp,timestamp_ns,operation,agent_id,before_chars,before_tokens,after_chars,after_tokens,mode)
        SELECT timestamp,timestamp_ns,operation,agent_id,before_chars,before_tokens,after_chars,after_tokens,mode
        FROM stats,n WHERE stats.id=1;").unwrap();
    let report: serde_json::Value =
        serde_json::from_str(&scope_summary(temp.path(), None, true)).unwrap();
    assert_eq!(
        report["summary_scope"],
        serde_json::json!({
            "records_selected": 10000, "records_total": 10001, "complete": false,
        })
    );
    assert_eq!(report["total"]["records"], 10000);
    assert!(report["attribution"].get("net_savings_tokens").is_none());
    assert!(scope_summary(temp.path(), None, false).contains("10000 of 10001 stored records"));
}

#[test]
fn summary_empty_history_keeps_complete_zero_attribution() {
    let temp = tempfile::tempdir().unwrap();
    let report: serde_json::Value =
        serde_json::from_str(&scope_summary(temp.path(), Some(1), true)).unwrap();
    assert_eq!(
        report["summary_scope"],
        serde_json::json!({
            "records_selected": 0, "records_total": 0, "complete": true,
        })
    );
    assert_eq!(report["attribution"]["net_savings_tokens"], 0);
}

#[test]
fn summary_preserves_strict_retrieve_errors_for_complete_windows() {
    let temp = tempfile::tempdir().unwrap();
    let recorder = StatsRecorder::new(temp.path().join("stats.db")).unwrap();
    for _ in 0..2 {
        recorder
            .record(&scope_record(CompressionMode::Active))
            .unwrap();
    }
    // Corrupt retrieve payload_tokens to exercise the existing strict CLI policy.
    recorder
        .record_retrieve_event(
            "0123456789abcdef01234567",
            "hit",
            "cli",
            Some(1),
            None,
            None,
            None,
            None,
        )
        .unwrap();
    rusqlite::Connection::open(temp.path().join("stats.db"))
        .unwrap()
        .execute("UPDATE retrieve_events SET payload_tokens = 'corrupt'", [])
        .unwrap();
    let partial: serde_json::Value =
        serde_json::from_str(&scope_summary(temp.path(), Some(1), true)).unwrap();
    assert!(partial["attribution"].get("net_savings_tokens").is_none());
    let complete = tokenless_bin()
        .env("TOKENLESS_DATA_DIR", temp.path())
        .env_remove("TOKENLESS_STATS_DB")
        .env_remove("TOKENLESS_STASH_DB")
        .args(["stats", "summary", "--limit", "2", "--json"])
        .output()
        .unwrap();
    assert_eq!(complete.status.code(), Some(1));
    assert!(complete.stdout.is_empty());
    assert!(String::from_utf8_lossy(&complete.stderr).contains("Failed to query retrieve events"));
}

#[test]
fn html_code_edges_preserve_syntax_and_recover_the_page() {
    let temp = tempfile::tempdir().unwrap();
    let state = temp.path().join("data");
    for (body, expected) in [
        (
            "<p><a><code>a</code></a><a><code>b</code></a></p>",
            "`a`<!-- -->`b`",
        ),
        (
            "<p><a href=\"javascript:void(0)\"><kbd>Ctrl</kbd></a><a><kbd>Alt</kbd></a><a><kbd>Del</kbd></a></p>",
            "`Ctrl`<!-- -->`Alt`<!-- -->`Del`",
        ),
        (
            "<p>Use <code>`orders`</code>, <kbd>``literal`</kbd> and <samp>`</samp>.</p>",
            "Use `` `orders` ``, ``` ``literal` ``` and `` ` ``.",
        ),
        (
            "<p><code>alpha</code><code>beta</code></p>",
            "`alpha`<!-- -->`beta`",
        ),
        (
            r"<p>x\<code>a</code><code>b</code></p>",
            r"x\\`a`<!-- -->`b`",
        ),
        (
            r"<p>x\\<a><code>a</code></a><a><code>b</code></a></p>",
            r"x\\\\`a`<!-- -->`b`",
        ),
        (r"<p>x\<a>\<code>y</code></a></p>", r"x\\\\`y`"),
        ("<p>x`<code>b</code></p>", "x``b`"),
    ] {
        let html = format!(
            "<!DOCTYPE html><html><head><title>Reference</title></head><body>\
             <p>This reference preserves command syntax and numbered steps so readers \
             can follow the instructions without changing their meaning.</p>{body}\
             <script>{}</script></body></html>",
            "var padding = 12345; ".repeat(100)
        );
        let mut request: serde_json::Value = serde_json::from_str(&post_tool_request_json(
            &html,
            true,
            "html_code_edges_preserve_syntax_and_recover_the_page",
        ))
        .unwrap();
        request["input"]["capabilities"]["replace_with_text"] = true.into();
        let output = spawn_with_stdin(
            tokenless_bin()
                .env("TOKENLESS_DATA_DIR", &state)
                .env_remove("TOKENLESS_STATS_DB")
                .env_remove("TOKENLESS_STASH_DB")
                .env("TOKENLESS_HTML_EXTRACTION_ENABLED", "1")
                .env("TOKENLESS_COMPRESSION_ENABLED", "1")
                .env("TOKENLESS_STATS_ENABLED", "0")
                .env("TOKENLESS_SLS_ENABLED", "0"),
            &["compress"],
            &request.to_string(),
        );
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let response: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        let result = &response["result"];
        assert_eq!(result["content_type"], "html");

        assert_eq!(result["disposition"], "applied");
        assert_eq!(
            result["applied_operations"],
            serde_json::json!(["html_extraction"])
        );
        assert_eq!(result["recoverability"], "retrievable");
        let rendered = result["output"].as_str().unwrap();
        let body = rendered
            .split_once("their meaning.\n\n")
            .unwrap()
            .1
            .split_once("\n[End page]")
            .unwrap()
            .0;
        assert_eq!(body, expected);

        let hash = result["stash_keys"][0].as_str().unwrap();
        let retrieved = tokenless_bin()
            .env("TOKENLESS_DATA_DIR", &state)
            .env_remove("TOKENLESS_STASH_DB")
            .env("TOKENLESS_STATS_ENABLED", "0")
            .env("TOKENLESS_SLS_ENABLED", "0")
            .args(["retrieve", hash])
            .output()
            .unwrap();
        assert!(retrieved.status.success());
        assert_eq!(retrieved.stdout, html.as_bytes());
    }
}

#[cfg(unix)]
#[test]
fn rtk_stats_db_is_owner_only_under_permissive_umask_and_hardens_existing() {
    use std::ffi::OsString;
    use std::io::Write;
    use std::os::unix::fs::PermissionsExt;
    use std::process::Stdio;

    let temp = tempfile::tempdir().unwrap();
    let rtk_dir = temp.path().join("tl-rtk");
    let native_dir = temp.path().join("tl-native");
    let preexisting_dir = temp.path().join("tl-preexisting");
    let logs_dir = temp.path().join("logs");
    for dir in [&rtk_dir, &native_dir, &preexisting_dir, &logs_dir] {
        std::fs::create_dir_all(dir).unwrap();
        std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o755)).unwrap();
    }

    // Generate enough matching lines with sensitive-looking tokens so `rtk grep`
    // compresses the output and persists `before_text` into `stats.db`.
    let big_log = logs_dir.join("big.txt");
    let mut content = String::new();
    for i in 0..800 {
        content.push_str(&format!("line {i} secret-token-{}\n", i * 7));
    }
    std::fs::write(&big_log, content).unwrap();

    let run_with_umask_022 =
        |data_dir: &std::path::Path, args: &[&str], stdin_data: Option<&str>| {
            let mut cmd = Command::new("sh");
            cmd.args([
                "-c",
                "umask 022 && bin=\"$1\" && shift && exec \"$bin\" \"$@\"",
                "sh",
                env!("CARGO_BIN_EXE_tokenless"),
            ])
            .args(args)
            .env("TOKENLESS_DATA_DIR", data_dir)
            .env("TOKENLESS_STATS_ENABLED", "1")
            .env("RTK_DB_PATH", temp.path().join("rtk.db"))
            .env_remove("TOKENLESS_STATS_DB")
            .env_remove("TOKENLESS_STASH_DB")
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());

            if let Some(payload) = stdin_data {
                cmd.stdin(Stdio::piped());
                let mut child = cmd.spawn().unwrap();
                child
                    .stdin
                    .take()
                    .unwrap()
                    .write_all(payload.as_bytes())
                    .unwrap();
                child.wait_with_output().unwrap()
            } else {
                cmd.output().unwrap()
            }
        };

    // 1. Fresh `tokenless rtk` run under umask 022 in a 0755 data directory.
    let big_log_arg = big_log.to_str().unwrap();
    let rtk_output = run_with_umask_022(&rtk_dir, &["rtk", "grep", "line 10", big_log_arg], None);
    assert!(
        rtk_output.status.success(),
        "tokenless rtk grep failed: {}",
        String::from_utf8_lossy(&rtk_output.stderr)
    );
    let rtk_db = rtk_dir.join("stats.db");
    assert!(rtk_db.is_file(), "expected rtk path to create stats.db");
    assert_eq!(
        std::fs::metadata(&rtk_db).unwrap().permissions().mode() & 0o777,
        0o600,
        "rtk stats.db must be owner-only (0600) under umask 022"
    );
    assert_eq!(
        std::fs::metadata(&rtk_dir).unwrap().permissions().mode() & 0o777,
        0o755,
        "existing data directory permissions must be preserved"
    );
    let conn = rusqlite::Connection::open(&rtk_db).unwrap();
    let secret_rows: i64 = conn
        .query_row(
            "SELECT COUNT(*) FROM stats \
             WHERE INSTR(CAST(before_text AS BLOB), CAST('secret-token' AS BLOB)) > 0",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(
        secret_rows, 1,
        "expected rtk stats row with raw grep output"
    );
    drop(conn);

    // 2. Parity check: native `compress-response` under the same umask & 0755 dir.
    let array_payload = serde_json::to_string(
        &(0..40)
            .map(|i| serde_json::json!({"id": i, "token": format!("secret-token-{i}")}))
            .collect::<Vec<_>>(),
    )
    .unwrap();
    let native_output = run_with_umask_022(
        &native_dir,
        &["compress-response", "--truncate-arrays-at", "5"],
        Some(&array_payload),
    );
    assert!(
        native_output.status.success(),
        "tokenless compress-response failed: {}",
        String::from_utf8_lossy(&native_output.stderr)
    );
    let native_db = native_dir.join("stats.db");
    assert!(native_db.is_file());
    assert_eq!(
        std::fs::metadata(&native_db).unwrap().permissions().mode() & 0o777,
        0o600
    );

    // 3. Pre-existing world-readable (0644) stats.db + WAL/SHM sidecars are
    //    tightened to 0600 on the next `tokenless rtk` stats write.
    let pre_db = preexisting_dir.join("stats.db");
    let seed = StatsRecorder::new(&pre_db).unwrap();
    seed.record(&scope_record(CompressionMode::Active)).unwrap();
    let sidecar = |suffix: &str| {
        let mut os = OsString::from(pre_db.as_os_str());
        os.push(suffix);
        std::path::PathBuf::from(os)
    };
    let wal_path = sidecar("-wal");
    let shm_path = sidecar("-shm");
    for path in [&pre_db, &wal_path, &shm_path] {
        assert!(path.is_file(), "expected {} to exist", path.display());
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o644)).unwrap();
    }

    let harden_output = run_with_umask_022(
        &preexisting_dir,
        &["rtk", "grep", "line 10", big_log_arg],
        None,
    );
    assert!(
        harden_output.status.success(),
        "tokenless rtk grep failed on preexisting db: {}",
        String::from_utf8_lossy(&harden_output.stderr)
    );
    for path in [&pre_db, &wal_path, &shm_path] {
        assert_eq!(
            std::fs::metadata(path).unwrap().permissions().mode() & 0o777,
            0o600,
            "expected {} to be hardened to 0600 by rtk path",
            path.display()
        );
    }
    assert_eq!(
        seed.count().unwrap(),
        2,
        "expected rtk stats write to append a second row to preexisting WAL db"
    );
    drop(seed);

    // 4. When an existing sidecar cannot be secured (e.g. symlinked -wal),
    //    `tokenless rtk` skips the stats write while preserving command output
    //    and exit code 0, without altering the symlink target.
    let blocked_dir = temp.path().join("tl-blocked-sidecar");
    std::fs::create_dir_all(&blocked_dir).unwrap();
    std::fs::set_permissions(&blocked_dir, std::fs::Permissions::from_mode(0o755)).unwrap();
    let target_wal = temp.path().join("external-wal-target");
    std::fs::write(&target_wal, b"external").unwrap();
    std::fs::set_permissions(&target_wal, std::fs::Permissions::from_mode(0o644)).unwrap();
    let blocked_db = blocked_dir.join("stats.db");
    let blocked_wal = {
        let mut os = OsString::from(blocked_db.as_os_str());
        os.push("-wal");
        std::path::PathBuf::from(os)
    };
    std::os::unix::fs::symlink(&target_wal, &blocked_wal).unwrap();

    let blocked_output =
        run_with_umask_022(&blocked_dir, &["rtk", "grep", "line 10", big_log_arg], None);
    assert!(
        blocked_output.status.success(),
        "tokenless rtk grep must still succeed when stats sidecar cannot be secured: {}",
        String::from_utf8_lossy(&blocked_output.stderr)
    );
    assert!(
        String::from_utf8_lossy(&blocked_output.stdout).contains("line 10 secret-token-70"),
        "expected wrapped rtk command output to remain intact"
    );
    assert!(
        !blocked_db.exists(),
        "stats write must be skipped when an existing sidecar cannot be secured"
    );
    assert_eq!(
        std::fs::metadata(&target_wal).unwrap().permissions().mode() & 0o777,
        0o644,
        "symlinked sidecar target must not be modified"
    );
}

#[test]
fn summary_aggregates_retrieve_hits_above_i64_max() {
    let temp = tempfile::tempdir().unwrap();
    let db_path = temp.path().join("stats.db");
    let recorder = StatsRecorder::new(&db_path).unwrap();
    for cost in [i64::MAX, 1] {
        recorder
            .record_retrieve_event(
                "0123456789abcdef01234567",
                "hit",
                "cli",
                Some(cost),
                None,
                None,
                None,
                None,
            )
            .unwrap();
    }
    let output = tokenless_bin()
        .env("TOKENLESS_DATA_DIR", temp.path())
        .env("TOKENLESS_STATS_DB", &db_path)
        .env_remove("TOKENLESS_STASH_DB")
        .args(["stats", "summary", "--json"])
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let report: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(report["attribution"]["retrieve_hits"], 2);
    assert_eq!(
        report["attribution"]["retrieved_tokens"],
        9_223_372_036_854_775_808u64
    );
}

#[test]
fn summary_preserves_gross_and_net_difference_above_u64_max() {
    let temp = tempfile::tempdir().unwrap();
    let db_path = temp.path().join("stats.db");
    let recorder = StatsRecorder::new(&db_path).unwrap();
    let record = StatsRecord::new(
        OperationType::CompressResponse,
        "p2-2-test".into(),
        100,
        i64::MAX as usize,
        100,
        (i64::MAX - 100) as usize,
    );
    for _ in 0..3 {
        recorder.record(&record).unwrap();
    }
    recorder
        .record_retrieve_event(
            "0123456789abcdef01234567",
            "hit",
            "cli",
            Some(200),
            None,
            None,
            None,
            None,
        )
        .unwrap();

    let json_out = tokenless_bin()
        .env("TOKENLESS_DATA_DIR", temp.path())
        .env("TOKENLESS_STATS_DB", &db_path)
        .env_remove("TOKENLESS_STASH_DB")
        .args(["stats", "summary", "--json"])
        .output()
        .unwrap();
    assert!(
        json_out.status.success(),
        "{}",
        String::from_utf8_lossy(&json_out.stderr)
    );
    let report: serde_json::Value = serde_json::from_slice(&json_out.stdout).unwrap();
    assert_eq!(report["total"]["tokens_saved"], 300);
    assert_eq!(report["attribution"]["gross_savings_tokens"], 300);
    assert_eq!(report["attribution"]["retrieved_tokens"], 200);
    assert_eq!(report["attribution"]["net_savings_tokens"], 100);

    let text_out = tokenless_bin()
        .env("TOKENLESS_DATA_DIR", temp.path())
        .env("TOKENLESS_STATS_DB", &db_path)
        .env_remove("TOKENLESS_STASH_DB")
        .args(["stats", "summary"])
        .output()
        .unwrap();
    assert!(
        text_out.status.success(),
        "{}",
        String::from_utf8_lossy(&text_out.stderr)
    );
    let text = String::from_utf8_lossy(&text_out.stdout);
    assert!(text.contains("Gross Savings:  300 tokens"), "{text}");
    assert!(text.contains("Retrieved:      200 tokens"), "{text}");
    assert!(text.contains("Net Savings:    100 tokens"), "{text}");
}

#[cfg(target_pointer_width = "64")]
#[test]
fn summary_cancels_equal_gross_and_retrieved_above_u64_max() {
    let temp = tempfile::tempdir().unwrap();
    let db_path = temp.path().join("stats.db");
    let recorder = StatsRecorder::new(&db_path).unwrap();
    let record = StatsRecord::new(
        OperationType::CompressResponse,
        "p2-3-test".into(),
        100,
        i64::MAX as usize,
        0,
        0,
    );
    for _ in 0..3 {
        recorder.record(&record).unwrap();
        recorder
            .record_retrieve_event(
                "0123456789abcdef01234567",
                "hit",
                "cli",
                Some(i64::MAX),
                None,
                None,
                None,
                None,
            )
            .unwrap();
    }

    let json_out = tokenless_bin()
        .env("TOKENLESS_DATA_DIR", temp.path())
        .env("TOKENLESS_STATS_DB", &db_path)
        .env_remove("TOKENLESS_STASH_DB")
        .args(["stats", "summary", "--json"])
        .output()
        .unwrap();
    assert!(
        json_out.status.success(),
        "{}",
        String::from_utf8_lossy(&json_out.stderr)
    );
    let report: serde_json::Value = serde_json::from_slice(&json_out.stdout).unwrap();
    assert_eq!(report["attribution"]["gross_savings_tokens"], u64::MAX);
    assert_eq!(report["attribution"]["retrieved_tokens"], u64::MAX);
    assert_eq!(report["attribution"]["net_savings_tokens"], 0);

    let text_out = tokenless_bin()
        .env("TOKENLESS_DATA_DIR", temp.path())
        .env("TOKENLESS_STATS_DB", &db_path)
        .env_remove("TOKENLESS_STASH_DB")
        .args(["stats", "summary"])
        .output()
        .unwrap();
    assert!(
        text_out.status.success(),
        "{}",
        String::from_utf8_lossy(&text_out.stderr)
    );
    let text = String::from_utf8_lossy(&text_out.stdout);
    assert!(
        text.contains("Gross Savings:  18,446,744,073,709,551,615 tokens"),
        "{text}"
    );
    assert!(
        text.contains("Retrieved:      18,446,744,073,709,551,615 tokens"),
        "{text}"
    );
    assert!(text.contains("Net Savings:    0 tokens"), "{text}");
}
