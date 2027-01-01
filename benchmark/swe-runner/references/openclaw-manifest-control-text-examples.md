# OpenClaw input-manifest control-text examples

These examples match the expected collector outputs for the control-text
contract in `openclaw-manifest-control-text-contract.md`.

## Text normalization

```text
_normalize_text("prof\nile")           -> None
_normalize_text("  prof-1\t")          -> None
_normalize_text("a\x85b")              -> None
_normalize_text("a\u2028b")            -> None
_normalize_text("a\u202eb")            -> None
_normalize_text("  prof-1  ")          -> "prof-1"
```

## Path resolution

```text
resolve_optional_path("  profile-dir\t") -> None
_normalize_path("dir\u200b")             -> None
_normalize_path("  /valid/profile  ")    -> Path("/valid/profile")
```

## Section and record outputs

A non-OpenClaw run with control-only metadata `{"openclaw_profile": "\x01"}`
returns `sections == {}` and `files == {}`. An OpenClaw run with
`{"openclaw_profile_dir": "  profile-dir\t"}` returns
`files["openclaw_profile_dir"] == {"path": None, "exists": False}` and
`section["profile_dir"] is None`. Valid spaced values are preserved while a
control-bearing sibling is dropped: profile `"  swebench-case-1  "` becomes
`"swebench-case-1"`, and injection mode `"skill\n"` becomes `None`.
