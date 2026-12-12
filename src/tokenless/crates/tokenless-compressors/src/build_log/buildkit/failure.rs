//! Copies a verified BuildKit failure location into the compacted block header.

use super::{is_number, scope};

const MAX_OUTPUT_LINES: usize = 4;
const MAX_OUTPUT_BYTES: usize = 256;

pub(super) struct Context<'a> {
    failed_stage: &'a str,
    dockerfile_location: &'a str,
    failure_output: Option<Vec<&'a str>>,
}

impl Context<'_> {
    pub(super) fn add_to(&self, header: &mut serde_json::Map<String, serde_json::Value>) {
        header.insert("failed_stage".into(), self.failed_stage.into());
        header.insert(
            "dockerfile_location".into(),
            self.dockerfile_location.into(),
        );
        if let Some(output) = &self.failure_output {
            header.insert("failure_output".into(), serde_json::json!(output));
        }
    }
}

pub(super) fn is_summary(line: &str) -> bool {
    scope::valid_line(line)
        && (line.starts_with("ERROR: failed to build: failed to solve:")
            || line.starts_with("ERROR: failed to solve:"))
}

pub(super) fn context<'a>(lines: &[&'a str]) -> Option<Context<'a>> {
    let terminal = lines.iter().rposition(|raw| {
        let line = raw.strip_suffix('\n').unwrap_or(raw);
        !line.is_empty()
            && !line.starts_with("View build details: ")
            && !scope::is_exit_anchor(line)
    })?;
    if !is_summary(lines[terminal].trim_end_matches('\n')) {
        return None;
    }

    let mut locations = lines[..terminal]
        .iter()
        .enumerate()
        .filter_map(|(index, &raw)| {
            let location = scope::complete(raw)?;
            let number = location.strip_prefix("Dockerfile:")?;
            is_number(number).then_some((index, location, number))
        });
    let (location_index, dockerfile_location, number) = locations.next()?;
    if locations.next().is_some() {
        return None;
    }

    let end = location_index.checked_sub(1)?;
    if lines[end] != "------\n" {
        return None;
    }
    let start = lines[..end].iter().rposition(|&raw| raw == "------\n")?;
    let failed_stage = stage(scope::complete(lines.get(start + 1)?)?)?;
    let mut highlights = lines[location_index + 1..terminal]
        .iter()
        .filter_map(|raw| highlighted_line(raw));
    if highlights.next() != Some(number) || highlights.next().is_some() {
        return None;
    }

    let excerpt = lines.get(start + 2..end)?;
    let failure_output = if (1..=MAX_OUTPUT_LINES).contains(&excerpt.len()) {
        excerpt
            .iter()
            .map(|raw| scope::complete(raw).filter(|line| scope::valid_line(line)))
            .collect::<Option<Vec<_>>>()
            .filter(|lines| lines.iter().map(|line| line.len()).sum::<usize>() <= MAX_OUTPUT_BYTES)
    } else {
        None
    };
    Some(Context {
        failed_stage,
        dockerfile_location,
        failure_output,
    })
}

fn stage(title: &str) -> Option<&str> {
    let (label, instruction) = title.strip_prefix(" > [")?.split_once("] ")?;
    if !instruction.ends_with(':')
        || !(instruction.starts_with("RUN ") || instruction.starts_with("COPY "))
    {
        return None;
    }
    let mut fields = label.split_ascii_whitespace();
    let stage = fields.next()?;
    let (index, total) = fields.next()?.split_once('/')?;
    (fields.next().is_none()
        && stage
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'-' | b'_'))
        && is_number(index)
        && is_number(total))
    .then_some(stage)
}

fn highlighted_line(raw: &str) -> Option<&str> {
    let line = scope::complete(raw)?;
    let (number, source) = line.split_once('|')?;
    let number = number.trim();
    let source = source.trim_start().strip_prefix(">>> ")?;
    (!source.trim().is_empty() && is_number(number)).then_some(number)
}
