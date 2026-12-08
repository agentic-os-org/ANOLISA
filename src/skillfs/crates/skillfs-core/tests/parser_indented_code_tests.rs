//! Indented Markdown examples must not contribute to skill contracts.

use skillfs_core::parser::parse_skill_md;

fn skill(body: &str) -> String {
    format!("---\nname: demo\ndescription: Demo\n---\n{body}")
}

#[test]
fn indented_thematic_break_preserves_paragraph_continuation() {
    for section in ["Parameters", "Returns"] {
        for marker in ["---", "***", "___"] {
            assert_fields(
                section,
                &format!("Text\n    {marker}\n    - `actual` (string): Continuation\n"),
                &["actual"],
            );
            assert_fields(
                section,
                &format!("Text\n   {marker}\n    - `example` (string): Code\n"),
                &[],
            );
        }
    }
}

#[test]
fn closed_html_comment_does_not_start_a_paragraph() {
    for section in ["Parameters", "Returns"] {
        for comment in [
            "<!-- example -->",
            "<!--\n\nexample\n-->",
            "   <!-- example -->",
            "Text\n<!-- example -->",
        ] {
            assert_fields(
                section,
                &format!(
                    "{comment}\n    - `example` (string): Code\n\n\
                     - `actual` (string): Real\n"
                ),
                &["actual"],
            );
        }
        // A comment marker indented inside a paragraph remains literal text.
        assert_fields(
            section,
            "Text\n    <!-- example -->\n    - `actual` (string): Continuation\n",
            &["actual"],
        );
    }
}

#[test]
fn html_comment_blocks_respect_list_and_fence_boundaries() {
    for section in ["Parameters", "Returns"] {
        assert_fields(
            section,
            "- <!-- example -->\n      - `example` (string): Code\n\n\
             - `actual` (string): Real\n",
            &["actual"],
        );
        assert_fields(
            section,
            "- <!-- unclosed list comment\n  - `example` (string): Comment\n\n\
             - `actual` (string): Outside the list item\n",
            &["actual"],
        );
        assert_fields(
            section,
            "```markdown\n<!-- unclosed inside code\n```\n\n\
             - `actual` (string): Real\n",
            &["actual"],
        );
        assert_fields(
            section,
            "<!--\n## Examples\n- `example` (string): Comment\n-->\n\n\
             - `actual` (string): Real\n",
            &["actual"],
        );
    }
}

fn assert_fields(section: &str, content: &str, expected: &[&str]) {
    let entry = parse_skill_md(&skill(&format!("## {section}\n\n{content}")), "demo");
    assert!(entry.parse_status.is_ok(), "{:?}", entry.parse_status);
    let names: Vec<_> = if section == "Parameters" {
        entry
            .parameters
            .iter()
            .map(|field| field.name.as_str())
            .collect()
    } else {
        entry
            .returns
            .iter()
            .map(|field| field.name.as_str())
            .collect()
    };
    assert_eq!(names, expected, "{section}: {content}");
}

#[test]
fn indented_examples_do_not_declare_parameters_or_returns() {
    for indent in ["    ", "\t", " \t", "        "] {
        let body = format!(
            "## Parameters\n\n{indent}- `example` (integer, optional): Example input\n\n\
             - `actual` (string, required): Real input\n\n\
             ## Returns\n\n{indent}- `example_output` (integer, optional): Example output\n\n\
             - `output` (string, required): Real output\n"
        );
        let entry = parse_skill_md(&skill(&body), "demo");
        assert!(entry.parse_status.is_ok(), "{:?}", entry.parse_status);
        assert_eq!(entry.parameters.len(), 1, "indent {indent:?}");
        assert_eq!(entry.parameters[0].name, "actual");
        assert_eq!(entry.returns.len(), 1, "indent {indent:?}");
        assert_eq!(entry.returns[0].name, "output");
        assert_eq!(entry.body, body, "examples must remain in the skill body");
    }
}

#[test]
fn ordinary_example_bullets_do_not_degrade_the_skill() {
    let entry = parse_skill_md(
        &skill("## Parameters\n\n    - an ordinary example\n\n## Returns\n\n\t- another example\n"),
        "demo",
    );
    assert!(entry.parse_status.is_ok(), "{:?}", entry.parse_status);
    assert!(entry.parameters.is_empty());
    assert!(entry.returns.is_empty());
}

#[test]
fn indented_headings_and_fence_markers_remain_example_content() {
    let entry = parse_skill_md(
        &skill(concat!(
            "    ## Parameters\n    - `example` (integer, optional): Example\n\n",
            "    ```markdown\n    ## Returns\n    - `example_output` (integer): Example\n\n",
            "## Parameters\n\n- `actual` (string, required): Real input\n",
        )),
        "demo",
    );
    assert!(entry.parse_status.is_ok(), "{:?}", entry.parse_status);
    assert_eq!(entry.parameters.len(), 1);
    assert_eq!(entry.parameters[0].name, "actual");
    assert!(entry.returns.is_empty());
}

#[test]
fn indented_code_is_relative_to_the_list_container() {
    let entry = parse_skill_md(
        &skill(concat!(
            "## Parameters\n\n- `parent` (string): Parent\n\n",
            "      - `example` (string): Example\n\n",
            "    - `child` (string): Nested parameter\n\n",
            "          - `nested_example` (string): Nested example\n\n",
            "- `actual` (string): Real input\n",
        )),
        "demo",
    );
    assert!(entry.parse_status.is_ok(), "{:?}", entry.parse_status);
    let names: Vec<_> = entry.parameters.iter().map(|p| p.name.as_str()).collect();
    assert_eq!(names, ["parent", "child", "actual"]);
}

#[test]
fn wide_marker_spacing_keeps_existing_parameter_syntax() {
    let entry = parse_skill_md(
        &skill(concat!(
            "## Parameters\n\n-     `wide` (string): Wide marker spacing\n\n",
            "- `actual` (string): Real input\n",
        )),
        "demo",
    );
    assert!(entry.parse_status.is_ok(), "{:?}", entry.parse_status);
    let names: Vec<_> = entry.parameters.iter().map(|p| p.name.as_str()).collect();
    assert_eq!(names, ["wide", "actual"]);
}

#[test]
fn indentation_does_not_start_code_inside_a_paragraph() {
    let entry = parse_skill_md(
        &skill(
            "## Parameters\n\nParameter details\n    - `actual` (string): Paragraph continuation\n\n\
             ## Returns\n\n   - `output` (string): Three-space list\n",
        ),
        "demo",
    );
    assert!(entry.parse_status.is_ok(), "{:?}", entry.parse_status);
    assert_eq!(entry.parameters.len(), 1);
    assert_eq!(entry.parameters[0].name, "actual");
    assert_eq!(entry.returns.len(), 1);
    assert_eq!(entry.returns[0].name, "output");
}

#[test]
fn nested_list_lazy_continuation_keeps_contract_fields() {
    for section in ["Parameters", "Returns"] {
        let body = format!(
            "## {section}\n\n{}",
            concat!(
                "- `outer` (string): Outer\n",
                "     - `inner` (string): Inner\n",
                "      - `actual` (string): Actual\n",
            )
        );
        let entry = parse_skill_md(&skill(&body), "demo");
        assert!(entry.parse_status.is_ok(), "{:?}", entry.parse_status);
        let names: Vec<_> = if section == "Parameters" {
            entry
                .parameters
                .iter()
                .map(|field| field.name.as_str())
                .collect()
        } else {
            entry
                .returns
                .iter()
                .map(|field| field.name.as_str())
                .collect()
        };
        assert_eq!(names, ["outer", "inner", "actual"], "{section}");
    }
}

#[test]
fn blank_line_ends_nested_list_lazy_continuation() {
    for section in ["Parameters", "Returns"] {
        let body = format!(
            "## {section}\n\n{}",
            concat!(
                "- `outer` (string): Outer\n",
                "     - `inner` (string): Inner\n\n",
                "      - `actual` (string): Actual\n",
            )
        );
        let entry = parse_skill_md(&skill(&body), "demo");
        assert!(entry.parse_status.is_ok(), "{:?}", entry.parse_status);
        let names: Vec<_> = if section == "Parameters" {
            entry
                .parameters
                .iter()
                .map(|field| field.name.as_str())
                .collect()
        } else {
            entry
                .returns
                .iter()
                .map(|field| field.name.as_str())
                .collect()
        };
        assert_eq!(names, ["outer", "inner"], "{section}");
    }
}
