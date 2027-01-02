use async_trait::async_trait;
use serde_json::Value;
use tokio::io::AsyncReadExt;

use crate::truncator::{truncate_to_byte_limit, OutputTruncator};

use super::{Tool, ToolContext, ToolKind, ToolResult};

const MAX_FILE_BYTES: usize = 10 * 1024 * 1024;
/// Room kept for the closing notes when a result does not reach the end of the file.
const NOTE_LINES: usize = 3;
const NOTE_BYTES: usize = 300;

pub struct ReadFileTool {
    terminal_output_guidance: &'static str,
}

impl ReadFileTool {
    pub fn new() -> Self {
        Self {
            terminal_output_guidance:
                "terminal-output:// refs are not files. Use fenced cosh-request output fallback in cosh-shell.",
        }
    }

    pub fn with_shell_evidence_tool_guidance() -> Self {
        Self {
            terminal_output_guidance:
                "terminal-output:// refs are not files. Use cosh_shell_evidence action=read_output with output_id.",
        }
    }
}

impl Default for ReadFileTool {
    fn default() -> Self {
        Self::new()
    }
}

#[async_trait]
impl Tool for ReadFileTool {
    fn name(&self) -> &str {
        "read_file"
    }

    fn description(&self) -> &str {
        "Read the contents of a file. Returns the file content with line numbers. A result holds at most 1000 lines or 25000 bytes; when lines are left, it ends with the offset to continue from."
    }

    fn parameters_schema(&self) -> Value {
        serde_json::json!({
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path to the file to read (absolute or relative to cwd)"
                },
                "offset": {
                    "type": "integer",
                    "description": "Line number to start reading from (0-based, default: 0)"
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of lines to read (default: as many as fit in one result)"
                }
            },
            "required": ["path"]
        })
    }

    fn kind(&self) -> ToolKind {
        ToolKind::ReadOnly
    }

    async fn invoke(&self, params: Value, ctx: &ToolContext) -> Result<ToolResult, String> {
        let path_str = params
            .get("path")
            .and_then(|v| v.as_str())
            .ok_or("missing 'path' parameter")?
            .to_string();

        if path_str.starts_with("terminal-output://") {
            return Ok(ToolResult::error(self.terminal_output_guidance));
        }

        let cwd = ctx.cwd.clone();
        let workspace = ctx.workspace()?;
        let opened = tokio::task::spawn_blocking(move || workspace.open_file(&cwd, &path_str))
            .await
            .map_err(|error| format!("Read-file open task failed: {error}"))?;
        let opened = match opened {
            Ok(opened) => opened,
            Err(error) => return Ok(ToolResult::error(error)),
        };
        let path = opened.display_path;
        let file = tokio::fs::File::from_std(opened.file);
        let metadata = file
            .metadata()
            .await
            .map_err(|e| format!("Failed to inspect {}: {e}", path.display()))?;
        if metadata.len() > MAX_FILE_BYTES as u64 {
            return Ok(ToolResult::error(format!(
                "File exceeds the {} MiB read limit: {}",
                MAX_FILE_BYTES / (1024 * 1024),
                path.display()
            )));
        }

        // The metadata check avoids reading known-large files, while the
        // bounded reader also protects against files that grow after stat.
        let mut reader = file.take((MAX_FILE_BYTES + 1) as u64);
        let mut bytes = Vec::new();
        reader
            .read_to_end(&mut bytes)
            .await
            .map_err(|e| format!("Failed to read {}: {e}", path.display()))?;
        if bytes.len() > MAX_FILE_BYTES {
            return Ok(ToolResult::error(format!(
                "File exceeds the {} MiB read limit: {}",
                MAX_FILE_BYTES / (1024 * 1024),
                path.display()
            )));
        }
        let content = String::from_utf8(bytes).map_err(|error| {
            format!(
                "Failed to read {}: file is not valid UTF-8: {}",
                path.display(),
                error.utf8_error()
            )
        })?;

        let offset = params.get("offset").and_then(|v| v.as_u64()).unwrap_or(0) as usize;
        let limit = params
            .get("limit")
            .and_then(|v| v.as_u64())
            .unwrap_or(u64::MAX) as usize;

        let total = content.lines().count();
        if offset > 0 && offset >= total {
            return Ok(ToolResult::error(format!(
                "offset {offset} is past the end of {}, which has {total} lines",
                path.display()
            )));
        }
        Ok(ToolResult::success(number_lines(
            &content, offset, limit, total,
        )))
    }
}

/// Numbers the requested lines, stopping where the engine would cut the result.
///
/// The engine keeps only the head of a longer result, so a note about the
/// remaining lines would be lost if this tool returned more than the budget.
fn number_lines(content: &str, offset: usize, limit: usize, total: usize) -> String {
    let budget = OutputTruncator::default();
    let mut output = String::new();
    let mut next = offset;
    // Where to cut back to if the notes turn out to be needed.
    let (mut noted_len, mut noted_next) = (0, offset);
    for line in content.lines().skip(offset).take(limit) {
        let number = (next + 1).to_string();
        let entry_len = number.len() + line.len() + 2;
        if next - offset == budget.max_lines || output.len() + entry_len > budget.max_bytes {
            break;
        }
        output.push_str(&number);
        output.push('\t');
        output.push_str(line);
        output.push('\n');
        next += 1;
        if next - offset <= budget.max_lines - NOTE_LINES
            && output.len() <= budget.max_bytes - NOTE_BYTES
        {
            (noted_len, noted_next) = (output.len(), next);
        }
    }
    if next == total {
        return output;
    }

    output.truncate(noted_len);
    next = noted_next;
    let mut notes = String::new();
    if next == offset && limit > 0 {
        // Even one line does not fit. Show its head so that reading can go on.
        let line = content.lines().nth(offset).unwrap_or_default();
        let head = truncate_to_byte_limit(line, budget.max_bytes - NOTE_BYTES);
        next += 1;
        output = format!("{next}\t{head}\n");
        notes = format!(
            "... (line {next} cut: first {} of {} bytes shown)\n",
            head.len(),
            line.len()
        );
    }
    if next < total {
        notes.push_str(&format!(
            "... ({} more lines, {total} total; continue with offset={next})\n",
            total - next
        ));
    }
    format!("{output}\n{notes}")
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;
    use std::path::Path;

    fn test_ctx(root: &Path) -> ToolContext {
        ToolContext::new(root.to_path_buf(), "test".to_string(), root.to_path_buf())
    }

    #[tokio::test]
    async fn read_existing_file() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("input.txt");
        std::fs::write(&path, "line1\nline2\nline3\n").unwrap();

        let tool = ReadFileTool::new();
        let result = tool
            .invoke(
                serde_json::json!({"path": path.to_str().unwrap()}),
                &test_ctx(directory.path()),
            )
            .await
            .unwrap();
        assert!(!result.is_error);
        assert!(result.output.contains("1\tline1"));
        assert!(result.output.contains("2\tline2"));
        assert!(result.output.contains("3\tline3"));
    }

    #[tokio::test]
    async fn read_with_offset_and_limit() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("input.txt");
        std::fs::write(&path, "a\nb\nc\nd\ne\n").unwrap();

        let tool = ReadFileTool::new();
        let result = tool
            .invoke(
                serde_json::json!({"path": path.to_str().unwrap(), "offset": 1, "limit": 2}),
                &test_ctx(directory.path()),
            )
            .await
            .unwrap();
        assert!(!result.is_error);
        assert!(result.output.contains("2\tb"));
        assert!(result.output.contains("3\tc"));
        assert!(!result.output.contains("1\ta"));
    }

    /// Reads a file and checks that the engine would pass the result on uncut.
    async fn read(content: &str, params: Value) -> ToolResult {
        let directory = tempfile::tempdir().unwrap();
        std::fs::write(directory.path().join("input.txt"), content).unwrap();
        let mut params = params;
        params["path"] = "input.txt".into();
        let result = ReadFileTool::new()
            .invoke(params, &test_ctx(directory.path()))
            .await
            .unwrap();
        assert!(!OutputTruncator::default().truncate(&result.output).1);
        result
    }

    fn lines(count: usize, width: usize) -> String {
        (1..=count)
            .map(|index| format!("{index:0width$}\n"))
            .collect()
    }

    #[tokio::test]
    async fn following_the_offsets_reads_every_line() {
        // Short lines reach the line limit first, long ones the byte limit.
        for (count, width) in [(1000, 1), (1001, 1), (2500, 1), (400, 100), (3, 24_000)] {
            let content = lines(count, width);
            let (mut offset, mut seen) = (0, String::new());
            loop {
                let output = read(&content, serde_json::json!({ "offset": offset }))
                    .await
                    .output;
                let (body, note) = output.split_once("\n\n").unwrap_or((&output, ""));
                for line in body.lines() {
                    seen.push_str(line.split_once('\t').unwrap().1);
                    seen.push('\n');
                }
                if note.is_empty() {
                    break;
                }
                let next = seen.lines().count();
                assert!(next > offset);
                assert_eq!(
                    note,
                    format!(
                        "... ({} more lines, {count} total; continue with offset={next})\n",
                        count - next
                    )
                );
                offset = next;
            }
            assert!(seen == content, "{count} lines of {width} bytes");
        }
    }

    #[tokio::test]
    async fn a_file_that_fits_has_no_note() {
        let output = read(&lines(1000, 1), serde_json::json!({})).await.output;
        assert!(output.ends_with("\n1000\t1000\n"));
    }

    #[tokio::test]
    async fn an_oversized_line_is_cut_and_reading_goes_on() {
        let content = format!("{}\nlast\n", "\u{4e2d}".repeat(20_000));

        let output = read(&content, serde_json::json!({})).await.output;
        assert!(output.starts_with("1\t\u{4e2d}"));
        assert!(
            output.ends_with(
                "\n\n... (line 1 cut: first 24699 of 60000 bytes shown)\n\
                 ... (1 more lines, 2 total; continue with offset=1)\n"
            ),
            "{}",
            &output[output.len() - 200..]
        );

        let output = read(&content, serde_json::json!({"offset": 1}))
            .await
            .output;
        assert_eq!(output, "2\tlast\n");
    }

    #[tokio::test]
    async fn an_offset_past_the_end_is_an_error() {
        let result = read("a\nb\n", serde_json::json!({"offset": 2})).await;
        assert!(result.is_error);
        assert!(result.output.ends_with("input.txt, which has 2 lines"));

        let result = read("", serde_json::json!({})).await;
        assert!(!result.is_error);
        assert_eq!(result.output, "");
    }

    #[tokio::test]
    async fn rejects_file_larger_than_limit() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("large.txt");
        std::fs::File::create(&path)
            .unwrap()
            .set_len((MAX_FILE_BYTES + 1) as u64)
            .unwrap();

        let tool = ReadFileTool::new();
        let result = tool
            .invoke(
                serde_json::json!({"path": path.to_str().unwrap()}),
                &test_ctx(directory.path()),
            )
            .await
            .unwrap();

        assert!(result.is_error);
        assert!(result.output.contains("10 MiB read limit"));
    }

    #[tokio::test]
    async fn read_nonexistent_file() {
        let directory = tempfile::tempdir().unwrap();
        let tool = ReadFileTool::new();
        let result = tool
            .invoke(
                serde_json::json!({"path": "definitely_not_a_real_file_xyz"}),
                &test_ctx(directory.path()),
            )
            .await
            .unwrap();
        assert!(result.is_error);
        assert!(result.output.contains("not found"));
    }

    #[tokio::test]
    async fn follows_internal_symlink_and_rejects_external_symlink() {
        let parent = tempfile::tempdir().unwrap();
        let root = parent.path().join("workspace");
        std::fs::create_dir(&root).unwrap();
        std::fs::write(root.join("inside.txt"), "inside").unwrap();
        std::fs::write(parent.path().join("outside.txt"), "outside").unwrap();
        symlink("inside.txt", root.join("inside-link")).unwrap();
        symlink(parent.path().join("outside.txt"), root.join("outside-link")).unwrap();
        let tool = ReadFileTool::new();

        let result = tool
            .invoke(serde_json::json!({"path": "inside-link"}), &test_ctx(&root))
            .await
            .unwrap();
        assert!(result.output.contains("inside"));

        let result = tool
            .invoke(
                serde_json::json!({"path": "outside-link"}),
                &test_ctx(&root),
            )
            .await
            .unwrap();
        assert!(result.is_error);
        assert!(
            result.output.contains("escapes workspace root"),
            "{}",
            result.output
        );
    }

    #[tokio::test]
    async fn root_replacement_follows_platform_confinement() {
        let parent = tempfile::tempdir().unwrap();
        let container = parent.path().join("container");
        let root = container.join("workspace");
        std::fs::create_dir_all(&root).unwrap();
        std::fs::write(root.join("value.txt"), "trusted").unwrap();
        let ctx = test_ctx(&root);

        let moved = parent.path().join("moved");
        std::fs::rename(&container, &moved).unwrap();
        let replacement = parent.path().join("replacement");
        std::fs::create_dir_all(replacement.join("workspace")).unwrap();
        std::fs::write(replacement.join("workspace/value.txt"), "outside").unwrap();
        symlink(&replacement, &container).unwrap();

        let result = ReadFileTool::new()
            .invoke(serde_json::json!({"path": "value.txt"}), &ctx)
            .await
            .unwrap();

        #[cfg(target_os = "linux")]
        assert!(result.output.contains("trusted"));
        #[cfg(target_os = "macos")]
        {
            assert!(result.is_error);
            assert!(result.output.contains("Pinned workspace root was replaced"));
        }
        assert!(!result.output.contains("outside"));
    }

    #[tokio::test]
    async fn read_terminal_output_ref_fails_closed() {
        let tool = ReadFileTool::with_shell_evidence_tool_guidance();
        let result = tool
            .invoke(
                serde_json::json!({"path": "terminal-output://raw-session/cmd-1"}),
                &test_ctx(Path::new("/tmp")),
            )
            .await
            .unwrap();
        assert!(result.is_error);
        assert!(result
            .output
            .contains("terminal-output:// refs are not files"));
        assert!(result
            .output
            .contains("cosh_shell_evidence action=read_output"));
        assert!(!result.output.contains("fenced cosh-request"));
    }

    #[tokio::test]
    async fn read_terminal_output_ref_defaults_to_fenced_fallback_guidance() {
        let tool = ReadFileTool::new();
        let result = tool
            .invoke(
                serde_json::json!({"path": "terminal-output://raw-session/cmd-1"}),
                &test_ctx(Path::new("/tmp")),
            )
            .await
            .unwrap();
        assert!(result.is_error);
        assert!(result.output.contains("fenced cosh-request"));
        assert!(!result.output.contains("cosh_shell_evidence"));
    }
}
