use super::*;

#[test]
fn redacts_representative_secrets_and_private_keys() {
    let input = "token=abc123 password: hunter2 ghp_abcdefghijklmnopqrstuvwxyz\n\
                 authorization: \"Bearer abc\"\nAuthorization: Bearer unquoted-secret\n\
                 {\"key\":\"sk-abcdefghijklmnopqrstuvwxyz\"}\n\
                 cosh --token \"cli secret with spaces\"\n\
                 url=https://example.test/?access_token=query-secret\n\
                 mirrors=https://user:basic-password@example.test Bearer first-secret Bearer second-secret\n\
                 -----BEGIN PRIVATE KEY-----\nsecret-body\n-----END PRIVATE KEY-----\nkeep=true";
    let output = redact(input);
    for secret in [
        "abc123",
        "hunter2",
        "ghp_abcdefghijklmnopqrstuvwxyz",
        "Bearer abc",
        "unquoted-secret",
        "sk-abcdefghijklmnopqrstuvwxyz",
        "cli secret with spaces",
        "query-secret",
        "user:basic-password",
        "first-secret",
        "second-secret",
        "secret-body",
    ] {
        assert!(!output.contains(secret), "secret leaked: {secret}");
    }
    assert!(output.contains("keep=true"));
}

#[test]
fn collection_reports_when_the_file_limit_is_reached() {
    let directory = test_directory("file-limit");
    fs::create_dir_all(&directory).unwrap_or_else(|error| panic!("mkdir failed: {error}"));
    for index in 0..=MAX_FILES_PER_SOURCE {
        fs::write(
            directory.join(format!("event-{index}.log")),
            index.to_string(),
        )
        .unwrap_or_else(|error| panic!("write fixture failed: {error}"));
    }

    let (files, errors) =
        collect_named_files(Some(directory.clone()), Duration::from_secs(3600), |_| true);
    assert_eq!(files.len(), MAX_FILES_PER_SOURCE);
    assert!(errors.iter().any(|error| error.contains("limit reached")));
    cleanup(&directory);
}

#[cfg(unix)]
#[test]
fn collection_does_not_follow_file_or_directory_symlinks() {
    use std::os::unix::fs::symlink;

    let directory = test_directory("symlink");
    let root = directory.join("root");
    let outside = directory.join("outside");
    fs::create_dir_all(&root).unwrap_or_else(|error| panic!("mkdir root failed: {error}"));
    fs::create_dir_all(&outside).unwrap_or_else(|error| panic!("mkdir outside failed: {error}"));
    fs::write(outside.join("secret.log"), "must-not-be-collected")
        .unwrap_or_else(|error| panic!("write outside file failed: {error}"));
    symlink(outside.join("secret.log"), root.join("linked-file.log"))
        .unwrap_or_else(|error| panic!("symlink file failed: {error}"));
    symlink(&outside, root.join("linked-directory"))
        .unwrap_or_else(|error| panic!("symlink directory failed: {error}"));

    let (files, errors) = collect_named_files(Some(root), Duration::from_secs(3600), |_| true);
    assert!(files.is_empty());
    assert!(errors.is_empty());
    cleanup(&directory);
}

#[test]
fn parser_accepts_output_and_time_window() {
    let options = parse_args(&[
        "export".to_string(),
        "--output".to_string(),
        "bundle.json".to_string(),
        "--since-hours".to_string(),
        "6".to_string(),
    ])
    .unwrap_or_else(|error| panic!("parse failed: {error}"));
    assert_eq!(options.output, PathBuf::from("bundle.json"));
    assert_eq!(options.since, Duration::from_secs(6 * 3600));
}

#[test]
fn help_succeeds_and_excessive_time_window_is_rejected() {
    assert_eq!(run_cli(&["--help".to_string()]), 0);
    assert_eq!(run_cli(&["export".to_string(), "--help".to_string()]), 0);
    let error = parse_args(&[
        "export".to_string(),
        "--since-hours".to_string(),
        u64::MAX.to_string(),
    ])
    .expect_err("overflowing time window must fail");
    assert_eq!(error, "--since-hours is too large");
}

#[test]
fn truncated_sources_keep_the_recent_tail() {
    let directory = test_directory("tail");
    fs::create_dir_all(&directory).unwrap_or_else(|error| panic!("mkdir failed: {error}"));
    let path = directory.join("large.log");
    let mut content = b"old-head-must-not-survive\n".to_vec();
    content.resize(MAX_SOURCE_BYTES as usize + 64, b'x');
    content.extend_from_slice(b"\nrecent-tail-must-survive\n");
    fs::write(&path, content).unwrap_or_else(|error| panic!("write failed: {error}"));

    let (files, errors) =
        collect_named_files(Some(directory.clone()), Duration::from_secs(3600), |_| true);
    assert!(errors.is_empty(), "{errors:?}");
    let collected = files.into_iter().next().expect("collect large source");
    assert!(collected.truncated);
    assert!(!collected.content.contains("old-head-must-not-survive"));
    assert!(collected.content.contains("recent-tail-must-survive"));
    cleanup(&directory);
}

#[cfg(unix)]
library_tests! {
#[test]
fn truncated_source_keeps_pem_begin_line_at_the_cut_boundary() {
    let directory = test_directory("pem-boundary");
    fs::create_dir_all(&directory).unwrap_or_else(|error| panic!("mkdir failed: {error}"));
    let path = directory.join("large-pem.log");
    let header = b"-----BEGIN RSA PRIVATE KEY-----";
    let body_prefix = b"\nSUPERSECRETKEYBODYmaterial0123456789ABCDEF";
    let trailer = b"\n-----END RSA PRIVATE KEY-----\n";
    // The 1 MiB tail window starts 6 bytes inside the BEGIN header, and the
    // whole fixture fits in the 64 KiB lookback window.
    let prefix_len = 100usize;
    let total_len = MAX_SOURCE_BYTES as usize + prefix_len + 6;
    let fixed = prefix_len + header.len() + body_prefix.len() + trailer.len();
    let padding_len = total_len - fixed;
    let mut content = vec![b'q'; prefix_len];
    content.extend_from_slice(header);
    content.extend_from_slice(body_prefix);
    content.extend(std::iter::repeat_n(b'A', padding_len));
    content.extend_from_slice(trailer);
    fs::write(&path, content).unwrap_or_else(|error| panic!("write failed: {error}"));

    let (files, errors) =
        collect_named_files(Some(directory.clone()), Duration::from_secs(3600), |_| true);
    assert!(errors.is_empty(), "{errors:?}");
    let collected = files.into_iter().next().expect("collect large source");
    assert!(collected.truncated);
    assert!(
        !collected.content.contains("SUPERSECRETKEYBODYmaterial"),
        "private key body leaked: {}",
        collected.content
    );
    assert!(collected.content.contains("<redacted private key block>"));
    cleanup(&directory);
}

#[test]
fn truncated_source_backtracks_to_newline_within_lookback() {
    let directory = test_directory("pem-lookback");
    fs::create_dir_all(&directory).unwrap_or_else(|error| panic!("mkdir failed: {error}"));
    let path = directory.join("large-pem.log");
    let header = b"-----BEGIN RSA PRIVATE KEY-----";
    let body_prefix = b"\nSUPERSECRETKEYBODYmaterial0123456789ABCDEF";
    let trailer = b"\n-----END RSA PRIVATE KEY-----\n";
    // Force read_start > 0 while the newline preceding the BEGIN header still
    // falls inside the lookback window.
    let line_len = TRUNCATION_LINE_LOOKBACK_BYTES as usize + 4096;
    let total_len = MAX_SOURCE_BYTES as usize + line_len + 6;
    let fixed = line_len + header.len() + body_prefix.len() + trailer.len();
    let padding_len = total_len - fixed;
    let mut content = vec![b'q'; line_len - 1];
    content.push(b'\n');
    content.extend_from_slice(header);
    content.extend_from_slice(body_prefix);
    content.extend(std::iter::repeat_n(b'A', padding_len));
    content.extend_from_slice(trailer);
    fs::write(&path, content).unwrap_or_else(|error| panic!("write failed: {error}"));

    let (files, errors) =
        collect_named_files(Some(directory.clone()), Duration::from_secs(3600), |_| true);
    assert!(errors.is_empty(), "{errors:?}");
    let collected = files.into_iter().next().expect("collect large source");
    assert!(collected.truncated);
    assert!(
        !collected.content.contains("SUPERSECRETKEYBODYmaterial"),
        "private key body leaked: {}",
        collected.content
    );
    assert!(collected.content.contains("<redacted private key block>"));
    assert!(collected.content.len() <= MAX_SOURCE_BYTES as usize + 1024);
    cleanup(&directory);
}

#[test]
fn truncated_source_keeps_begin_marker_on_single_long_line() {
    let directory = test_directory("pem-single-line");
    fs::create_dir_all(&directory).unwrap_or_else(|error| panic!("mkdir failed: {error}"));
    let path = directory.join("large-pem.log");
    let header = b"-----BEGIN RSA PRIVATE KEY-----";
    let body_prefix = b"\nSUPERSECRETKEYBODYmaterial0123456789ABCDEF";
    let trailer = b"\n-----END RSA PRIVATE KEY-----\n";
    // read_start > 0, and there is no newline anywhere in the 64 KiB prefix
    // before the cut; the cut still falls six bytes into the BEGIN header.
    let line_len = TRUNCATION_LINE_LOOKBACK_BYTES as usize + 4096;
    let total_len = MAX_SOURCE_BYTES as usize + line_len + 6;
    let fixed = line_len + header.len() + body_prefix.len() + trailer.len();
    let padding_len = total_len - fixed;
    let mut content = vec![b'q'; line_len];
    content.extend_from_slice(header);
    content.extend_from_slice(body_prefix);
    content.extend(std::iter::repeat_n(b'A', padding_len));
    content.extend_from_slice(trailer);
    fs::write(&path, content).unwrap_or_else(|error| panic!("write failed: {error}"));

    let (files, errors) =
        collect_named_files(Some(directory.clone()), Duration::from_secs(3600), |_| true);
    assert!(errors.is_empty(), "{errors:?}");
    let collected = files.into_iter().next().expect("collect large source");
    assert!(collected.truncated);
    assert!(
        !collected.content.contains("SUPERSECRETKEYBODYmaterial"),
        "private key body leaked: {}",
        collected.content
    );
    assert!(collected.content.contains("<redacted private key block>"));
    cleanup(&directory);
}

#[test]
fn truncated_source_keeps_begin_line_when_cut_follows_it() {
    for (label, cut_into_key) in [("after-begin-newline", 0usize), ("inside-body", 12usize)] {
        let directory = test_directory(label);
        fs::create_dir_all(&directory).unwrap_or_else(|error| panic!("mkdir failed: {error}"));
        let path = directory.join("large-pem.log");
        let header = b"-----BEGIN RSA PRIVATE KEY-----";
        let body_prefix = b"SUPERSECRETKEYBODYmaterial0123456789ABCDEF";
        let trailer = b"\n-----END RSA PRIVATE KEY-----\n";
        // Place the 1 MiB tail cut immediately after the BEGIN line's newline
        // (or partway into the body) so the old line-start backtrack dropped
        // the complete BEGIN header and exposed the key body.
        let prefix_len = 100usize;
        let tail_start = prefix_len + header.len() + 1 + cut_into_key;
        let total_len = MAX_SOURCE_BYTES as usize + tail_start;
        let fixed = prefix_len + header.len() + 1 + body_prefix.len() + trailer.len();
        let padding_len = total_len - fixed;
        let mut content = vec![b'q'; prefix_len];
        content.extend_from_slice(header);
        content.push(b'\n');
        content.extend_from_slice(body_prefix);
        content.extend(std::iter::repeat_n(b'A', padding_len));
        content.extend_from_slice(trailer);
        assert_eq!(content.len(), total_len);
        fs::write(&path, content).unwrap_or_else(|error| panic!("write failed: {error}"));

        let (files, errors) =
            collect_named_files(Some(directory.clone()), Duration::from_secs(3600), |_| true);
        assert!(errors.is_empty(), "{errors:?}");
        let collected = files.into_iter().next().expect("collect large source");
        assert!(collected.truncated);
        assert!(
            !collected.content.contains("SUPERSECRETKEYBODYmaterial"),
            "{label}: private key body leaked: {}",
            collected.content
        );
        assert!(collected.content.contains("<redacted private key block>"));
        cleanup(&directory);
    }
}

#[test]
fn truncated_source_short_read_after_metadata_shrinks_does_not_panic() {
    let directory = test_directory("pem-short-read");
    fs::create_dir_all(&directory).unwrap_or_else(|error| panic!("mkdir failed: {error}"));
    let path = directory.join("large.log");
    let mut content = vec![b'q'; MAX_SOURCE_BYTES as usize + TRUNCATION_LINE_LOOKBACK_BYTES as usize + 100];
    content.extend_from_slice(b"\ntail\n");
    fs::write(&path, content).unwrap_or_else(|error| panic!("write failed: {error}"));

    let file = File::open(&path).unwrap_or_else(|error| panic!("open failed: {error}"));
    let metadata = file.metadata().unwrap_or_else(|error| panic!("metadata failed: {error}"));
    // Shrink the same inode after the metadata snapshot; read_opened_source
    // must clamp its cut instead of slicing past the short read.
    fs::write(&path, b"short after rotation").unwrap_or_else(|error| panic!("truncate failed: {error}"));
    let collected = read_opened_source(OpenedSource {
        name: "large.log".to_string(),
        file,
        metadata,
    })
    .unwrap_or_else(|error| panic!("read failed: {error}"));
    assert!(collected.truncated);
    cleanup(&directory);
}
}

#[cfg(unix)]
#[test]
fn writes_bundle_with_private_permissions_and_refuses_overwrite() {
    use std::os::unix::fs::PermissionsExt;

    let directory = test_directory("permissions");
    fs::create_dir_all(&directory).unwrap_or_else(|error| panic!("mkdir failed: {error}"));
    let path = directory.join("bundle.json");
    atomic_private_write(&path, b"safe").unwrap_or_else(|error| panic!("write failed: {error}"));
    let mode = fs::metadata(&path)
        .unwrap_or_else(|error| panic!("metadata failed: {error}"))
        .permissions()
        .mode()
        & 0o777;
    assert_eq!(mode, 0o600);
    assert!(atomic_private_write(&path, b"overwrite").is_err());
    cleanup(&directory);
}

#[test]
fn temporary_file_collision_preserves_existing_file() {
    let directory = test_directory("temporary-collision");
    fs::create_dir_all(&directory).unwrap_or_else(|error| panic!("mkdir failed: {error}"));
    let nonce = 42;
    let existing = directory.join(format!(".bundle.{}.{}.tmp", std::process::id(), nonce));
    fs::write(&existing, "must-survive")
        .unwrap_or_else(|error| panic!("write collision fixture failed: {error}"));

    let (temporary, file) = create_private_temp_with_nonce(&directory, "bundle", nonce)
        .unwrap_or_else(|error| panic!("create temporary file failed: {error}"));
    drop(file);

    assert_ne!(temporary, existing);
    assert_eq!(
        fs::read_to_string(&existing)
            .unwrap_or_else(|error| panic!("read collision failed: {error}")),
        "must-survive"
    );
    fs::remove_file(&temporary).unwrap_or_else(|error| panic!("remove temporary failed: {error}"));
    cleanup(&directory);
}

fn test_directory(label: &str) -> PathBuf {
    std::env::temp_dir().join(format!(
        "cosh-diagnostic-{label}-test-{}-{}",
        std::process::id(),
        now_ms()
    ))
}

fn cleanup(path: &Path) {
    fs::remove_dir_all(path).unwrap_or_else(|error| panic!("cleanup failed: {error}"));
}

library_tests! {
    #[test]
    fn suffixed_secret_redaction_keeps_following_query_parameters() {
        let output = redact("https://example.test/callback?API_KEY_V2=supersecret-value&next=ok");
        assert!(!output.contains("supersecret-value"), "{output}");
        assert!(output.contains("&next=ok"), "{output}");
        let plain = redact("API_KEY=supersecret&still-secret");
        assert!(!plain.contains("still-secret"), "{plain}");
        let later = redact("https://example.test/cb?next=ok&access_token=supersecret&done=1");
        assert!(!later.contains("supersecret"), "{later}");
        assert!(later.contains("&done=1"), "{later}");
        // An ampersand in a URL path or fragment is not a query separator: the
        // suffix after it can still be part of the secret.
        let path = redact("https://example.test/&API_KEY=supersecret&still-secret");
        assert!(!path.contains("still-secret"), "{path}");
        let fragment = redact("https://example.test/cb#frag&API_KEY=supersecret&still-secret");
        assert!(!fragment.contains("still-secret"), "{fragment}");
        let query_fragment =
            redact("https://example.test/cb?next=ok#frag&API_KEY=supersecret&still-secret");
        assert!(!query_fragment.contains("still-secret"), "{query_fragment}");
        // A `?` inside the fragment does not start a query: the suffix
        // after `&` can still be part of the secret.
        let fragment_query =
            redact("https://example.test/cb#frag?x=1&API_KEY=<redacted>&still-secret");
        assert!(!fragment_query.contains("still-secret"), "{fragment_query}");
        // A non-URL token containing `?` is not a query string either.
        let non_url = redact("note?x=1&API_KEY=<redacted>&still-secret");
        assert!(!non_url.contains("still-secret"), "{non_url}");
        // A raw single quote in an earlier query value must not hide
        // the query start and swallow following parameters.
        let quoted_value =
            redact("https://example.test/cb?next=it's&access_token=<redacted>&done=1");
        assert!(!quoted_value.contains("supersecret"), "{quoted_value}");
        assert!(quoted_value.contains("&done=1"), "{quoted_value}");
        // A URL in an earlier compact JSON field does not turn a later
        // field's plain assignment into a query parameter.
        let json = redact(
            r#"{"url":"https://example.test/cb?a=1","msg":"&API_KEY=supersecret-value&still-secret"}"#,
        );
        assert!(!json.contains("still-secret"), "{json}");
        // An absolute-path URL as a log field value keeps later parameters.
        let field = redact("url=/callback?API_KEY=supersecret-value&next=ok");
        assert!(!field.contains("supersecret-value"), "{field}");
        assert!(field.contains("&next=ok"), "{field}");
        // A raw comma leaves the field boundary ambiguous, so the wider
        // redaction is kept: the secret never leaks.
        let comma = redact("https://example.test/cb?tags=a,b&API_KEY_V2=supersecret-value&next=ok");
        assert!(!comma.contains("supersecret-value"), "{comma}");
        // Inside a JSON string value the comma is part of the same URL,
        // so following parameters and the closing quote survive.
        let json_comma = redact(
            r#"{"url":"https://example.test/cb?tags=a,b&API_KEY_V2=supersecret-value&next=ok"}"#,
        );
        assert!(!json_comma.contains("supersecret-value"), "{json_comma}");
        assert!(json_comma.contains("&next=ok\"}"), "{json_comma}");
        // A comma-separated field inside a JSON string still does not
        // borrow the earlier query.
        let json_fields = redact(
            r#"{"msg":"https://example.test/cb?a=1,msg=x&API_KEY=supersecret&still-secret"}"#,
        );
        assert!(!json_fields.contains("still-secret"), "{json_fields}");
        // A colon-marked log field inside a JSON string does not borrow
        // the earlier query either.
        let json_colon_fields = redact(
            r#"{"msg":"https://example.test/cb?a=1,note:x&API_KEY=<redacted>&still-secret"}"#,
        );
        assert!(!json_colon_fields.contains("still-secret"), "{json_colon_fields}");
        // Even an explicit JSON url field may carry mixed text without a
        // known log schema, so a colon-marked field after a comma keeps
        // the wider redaction; an escaped key name changes nothing.
        let json_url_mixed = redact(
            r#"{"url":"https://example.test/cb?a=1,note:x&API_KEY=<redacted>&still-secret"}"#,
        );
        assert!(!json_url_mixed.contains("still-secret"), "{json_url_mixed}");
        let json_escaped_url_mixed = redact(
            r#"{"ur\u006c":"https://example.test/cb?a=1,note:x&API_KEY=<redacted>&still-secret"}"#,
        );
        assert!(
            !json_escaped_url_mixed.contains("still-secret"),
            "{json_escaped_url_mixed}"
        );
        // The wider redaction still stops at the end of the JSON string,
        // so the log line stays valid JSON.
        let json_colon_value = redact(
            r#"{"url":"https://example.test/cb?tags=team:ops,env:dev&API_KEY_V2=supersecret-value&next=ok","n":1}"#,
        );
        assert!(!json_colon_value.contains("supersecret-value"), "{json_colon_value}");
        assert!(json_colon_value.ends_with("\",\"n\":1}"), "{json_colon_value}");
        // A sibling nested past the parser depth limit keeps the boundary.
        let nested = "[".repeat(200) + &"]".repeat(200);
        let deep_sibling = redact(&format!(
            r#"{{"url":"https://example.test/cb?tags=team:ops,env:dev&API_KEY_V2=supersecret-value&next=ok","deep":{nested},"n":1}}"#
        ));
        assert!(!deep_sibling.contains("supersecret-value"), "{deep_sibling}");
        assert!(deep_sibling.contains("\",\"deep\":["), "{deep_sibling}");
        // A `{`-led line that is not JSON has no string boundary, so a
        // literal quote does not end the redaction early.
        let brace_text =
            redact(r#"{'msg': 'say "hi' password hunter"still-secret}"#);
        assert!(!brace_text.contains("still-secret"), "{brace_text}");
        // A form feed is not JSON whitespace (RFC 8259), so a line that
        // only parses with it keeps the wider redaction.
        let form_feed = redact("{\"password hunter\":\"still-secret\"\u{c}}");
        assert!(!form_feed.contains("still-secret"), "{form_feed}");
        // A later comma-separated log field does not borrow an earlier query.
        let fields =
            redact("url=https://example.test/cb?a=1,msg=x&API_KEY=supersecret-value&still-secret");
        assert!(!fields.contains("still-secret"), "{fields}");
        // A fragment before a comma keeps the wider boundary: the comma
        // piece is not confirmed to be a new log field.
        let fragment_comma = redact(
            "https://example.test/cb#frag,msg=https://example.test/q?API_KEY=<redacted>&still-secret",
        );
        assert!(!fragment_comma.contains("still-secret"), "{fragment_comma}");
        // The same holds for a comma inside a query value containing `=`.
        let filter = redact(
            "https://example.test/cb?filter=status=open,owner=me&API_KEY_V2=supersecret-value&next=ok",
        );
        assert!(!filter.contains("supersecret-value"), "{filter}");
        // A bare URL followed by a comma-separated field does not lend its
        // query to the later field either.
        let bare_fields =
            redact("https://example.test/cb?a=1,msg=x&API_KEY=supersecret-value&still-secret");
        assert!(!bare_fields.contains("still-secret"), "{bare_fields}");
    }
}
