# SWE-bench Runner Docker Image References

`image_has_registry()` follows Docker's `splitDockerDomain` rule: a first path
component is an explicit registry when it is `localhost` (any case), contains
`.` or `:`, is a bracketed IPv6 host, or contains an uppercase ASCII letter.
Lowercase single-label namespaces such as `swebench/repo:tag` remain repository
paths. Invalid uppercase hosts such as `Example_/repo:tag` are not treated as
registries.

`build_pull_image_name()` strips that registry component before applying
`--docker-pull-registry`, so `Example/repo:tag` pulls from
`<mirror>/repo:tag` instead of `<mirror>/Example/repo:tag`. Only the first path
component is classified; the repository path is passed through unchanged
(uppercase repository segments and repeated or trailing slashes are preserved).
Surrounding whitespace is stripped before classification, matching the existing
`pull_docker_image()` normalization.

The direct reference helpers reject control characters while allowing
surrounding ASCII whitespace padding on image names and pull-registry
overrides. `normalize_image_name()` raises `ValueError` for embedded control
characters, `get_docker_image_name()` propagates that validation for explicit
fields and derived instance IDs, `image_has_registry()` classifies
control-bearing references as non-registries, and `build_pull_image_name()`
rejects control characters in both the image and the registry override.
Internal ASCII whitespace remains rejected as whitespace rather than silently
trimmed. The workspace and CLI validators remain stricter: `docker.py` rejects
raw control characters before normalization, and
`validate_docker_pull_registry()` rejects all whitespace and control
characters, including surrounding padding.

`--docker-pull-registry` still requires an explicit host marker (`localhost`,
`.`, `:`, or bracketed IPv6), so a single-label override such as `Example` is
rejected by `validate_docker_pull_registry()` even though an uppercase first
component in an image reference is classified as a registry.

Existing behavior is unchanged for lowercase namespaces, dotted hosts,
`host:port`, bracketed IPv6 hosts, blank overrides, and mirror prefixes that
already match the repository path.
