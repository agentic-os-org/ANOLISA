# Changelog

[Simplified Chinese](CHANGELOG_zh.md)

User-visible release notes are added when an Omarchy version is cut.

## [Unreleased]

## [0.1.3] - Unreleased

First official release of the ANOLISA Omarchy integration.

### Added

- Add a native top-bar panel for cosh and Qoder, so users can open a work terminal and review local sec-core scans and Tokenless tool-output estimates. The panel defaults to English and offers Simplified Chinese in Settings ([#10513](https://github.com/agentic-os-org/ANOLISA/pull/10513)).
- Add separate account setup for cosh and Qoder, so users can configure a model in cosh and choose Qoder CLI account setup or a saved PAT. Setup can be skipped and reopened from Settings. Qoder is downloaded from its official service; the recommended version is 1.1.84 ([#10513](https://github.com/agentic-os-org/ANOLISA/pull/10513)).
- Provide a prebuilt Linux x86_64 installer with checksum verification and progress messages, so users can install without compiling on their machine. The `help`, `status` and `doctor` commands explain the components and show installation, configuration and service status ([#10513](https://github.com/agentic-os-org/ANOLISA/pull/10513)).

### Fixed

- Prevent mise's missing-command handler from bypassing cosh's AI routing, so natural-language requests can reach the configured model when cosh recognizes them ([#10513](https://github.com/agentic-os-org/ANOLISA/pull/10513)).
- Keep the Help popup open when entered from Home or Settings, so users can read and scroll the instructions in either interface language ([#10513](https://github.com/agentic-os-org/ANOLISA/pull/10513)).
- Bundle Tokenless 0.9.8 and check its compatibility with the packaged Provider before creating an installer, so Qoder enhancement requests no longer fail because the CLI rejects Provider fields ([#11005](https://github.com/agentic-os-org/ANOLISA/pull/11005)).

### Bundled versions

| Component | Version |
| --- | --- |
| AW | 0.2.2 |
| sec-core Provider | 0.2.2 |
| Tokenless Provider | 0.2.2 |
| cosh-ng | 0.30.0 |
| sec-core | 1.2.1 |
| Tokenless | 0.9.8 |

Qoder CLI is downloaded separately and is not included in the installer archive.
