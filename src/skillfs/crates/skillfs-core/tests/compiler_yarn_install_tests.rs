//! Yarn installation must not change npm dependency-addition semantics.

use skillfs_core::compiler::compile;
use skillfs_core::env::{EnvironmentProfile, OsKind};
use std::collections::{HashMap, HashSet};

fn environment() -> EnvironmentProfile {
    EnvironmentProfile {
        os: OsKind::Linux,
        available_commands: HashSet::from(["npm".into(), "yarn".into()]),
        env_vars: HashMap::new(),
    }
}

#[test]
fn yarn_keeps_npm_dependency_and_option_arguments() {
    for input in [
        "npm install lodash\n",
        "npm install @scope/pkg@1.2.3 other\n",
        "Run: npm install -D typescript\n",
        "sudo npm install --global typescript\n",
        "npm install --package-lock-only\n",
        "npm install --omit=dev\n",
        "npm install './local package'\r\n",
        "npm install \"$PACKAGE\"",
        "npm install >install.log\n",
        "npm install \\\n  lodash\n",
    ] {
        assert_eq!(compile(input, &environment()), input);
    }
}

#[test]
fn yarn_still_rewrites_bare_install_and_other_commands() {
    for (input, expected) in [
        ("npm install\r\n", "yarn install\r\n"),
        ("  Run: npm install", "  Run: yarn install"),
        (
            "npm install # dependencies\n",
            "yarn install # dependencies\n",
        ),
        ("npm install && npm test\n", "yarn install && yarn test\n"),
        ("`npm install`", "`yarn install`"),
        (
            "npm install lodash && npm run build\n",
            "npm install lodash && yarn run build\n",
        ),
    ] {
        assert_eq!(compile(input, &environment()), expected);
    }
}

#[test]
fn yarn_keeps_command_substitution_arguments() {
    for input in [
        "npm install `printf lodash`\n",
        "npm install`printf lodash`\n",
        "npm install `\nprintf lodash\n`\n",
        "`npm install \\`printf lodash\\``\n",
    ] {
        assert_eq!(compile(input, &environment()), input);
    }
}

#[test]
fn yarn_keeps_command_substitution_after_quoted_backticks() {
    for command in [
        "echo '`' && npm install `printf lodash`",
        "MARK='`' npm install `printf lodash`",
        "echo \"`date`\" && npm install `printf lodash`",
    ] {
        let fenced = format!("```sh\n{command}\n```\n");
        assert_eq!(compile(&fenced, &environment()), fenced);
        assert_eq!(compile(command, &environment()), command);
    }
}

#[test]
fn yarn_keeps_arguments_after_combined_output_redirection() {
    for input in [
        "npm install &>install.log lodash\n",
        "npm install &>>install.log lodash\n",
        "npm install&>install.log lodash\n",
    ] {
        assert_eq!(compile(input, &environment()), input);
    }
    assert_eq!(
        compile("npm install & npm test\n", &environment()),
        "yarn install & yarn test\n"
    );
}

#[test]
fn yarn_rewrites_bare_install_in_inline_prose_and_multi_backtick_spans() {
    for (input, expected) in [
        (
            "Run `npm install` before testing\n",
            "Run `yarn install` before testing\n",
        ),
        (
            "Run `npm install` && `npm test`\n",
            "Run `yarn install` && `yarn test`\n",
        ),
        ("- `npm install`\n", "- `yarn install`\n"),
        (
            "1. `npm install` (required)\n",
            "1. `yarn install` (required)\n",
        ),
        (
            "Run: `npm install` then `npm test`\n",
            "Run: `yarn install` then `yarn test`\n",
        ),
        ("``npm install``", "``yarn install``"),
        (
            "Run ``npm install`` before testing\n",
            "Run ``yarn install`` before testing\n",
        ),
        (
            "Use ``npm install`` then ``npm install lodash``.\n",
            "Use ``yarn install`` then ``npm install lodash``.\n",
        ),
        (
            "Use ```npm install``` inline\n",
            "Use ```yarn install``` inline\n",
        ),
        (
            "` npm install ` and `` npm install ``\n",
            "` yarn install ` and `` yarn install ``\n",
        ),
        (
            "Use `npm install` or `npm install lodash` or `npm install`\n",
            "Use `yarn install` or `npm install lodash` or `yarn install`\n",
        ),
    ] {
        assert_eq!(compile(input, &environment()), expected);
    }
}

#[test]
fn yarn_keeps_mismatched_and_nested_backtick_spans_verbatim() {
    for input in [
        "``npm install`\n",
        "`npm install``\n",
        "``npm install `printf lodash` ``\n",
        "``npm install`printf lodash``\n",
        "Run \\`npm install\\`\n",
        "Run `echo ok` && npm install `printf lodash`\n",
        "Use ``echo `ok` `` && npm install `printf lodash`\n",
    ] {
        assert_eq!(compile(input, &environment()), input);
    }
}
