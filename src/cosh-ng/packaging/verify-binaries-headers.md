# cosh-ng raw binary header validation

`src/cosh-ng/packaging/raw/verify-binaries.py` validates prebuilt Linux ELF
and macOS Mach-O binaries before raw packaging accepts them.

## ELF validation

- Files shorter than 20 bytes or without ELF magic fail with
  `not an ELF binary`. Valid ELF magic with an unsupported class or byte
  order fails with `not a 64-bit ELF binary` or
  `not a little-endian ELF binary`.
- The file must contain a complete 64-byte ELF64 header. A valid ELF64
  prefix shorter than 64 bytes fails with `ELF header is truncated`, and
  the machine must match the requested target architecture.
- The ELF identification version must be current (`1`), otherwise the
  verifier reports `invalid ELF identification version`. Only executable
  types `ET_EXEC` and `ET_DYN` are accepted; other types fail with
  `not an executable ELF type: <n>`.
- The header's `e_version` must be `1` and `e_ehsize` must be 64; failures
  report `invalid ELF header version or size`.
- When `e_phnum` is zero, `e_phoff` and `e_phentsize` must both be zero;
  otherwise validation fails with `program header table is missing`.
- When program headers are present, `e_phentsize` must be exactly 56,
  `e_phoff` must not overlap the 64-byte ELF header, and the table must fit
  in the file. Failures report `invalid program header entry size`,
  `program header table overlaps ELF header`, or
  `program header table is truncated`.
- A `PT_DYNAMIC` segment must fit in the file, contain whole 16-byte
  entries, and include a `DT_NULL` terminator. Failures report
  `dynamic segment is truncated`,
  `dynamic segment size is not a multiple of 16`, or
  `dynamic segment is missing DT_NULL`.
- Exactly one `PT_DYNAMIC` segment is allowed; duplicate segments fail
  with `multiple PT_DYNAMIC segments`.
- When `DT_NEEDED` entries are present, `DT_STRTAB` and `DT_STRSZ` are
  required. `DT_STRTAB` must resolve inside a loadable segment whose file
  range fits in the binary; a truncated segment reports
  `loadable segment containing DT_STRTAB is truncated`. The string table
  must fit inside that segment, otherwise validation fails with
  `string table extends outside loadable segment`. Missing metadata fails
  with `DT_NEEDED entries without a string table` or
  `DT_NEEDED entries without a string table size`.
- Every `DT_NEEDED` name must start and end inside `DT_STRSZ`; otherwise
  validation fails with `DT_NEEDED name is outside the string table`.
- Binaries that dynamically link `libssl.so*` or `libcrypto.so*` are
  rejected; cosh-ng must be built with rustls rather than native-tls.

## Mach-O validation

- Files shorter than 4 bytes or files with a valid Mach-O magic but fewer
  than the full 32-byte 64-bit header fail with
  `Mach-O header is truncated`.
- Files with another magic fail with `not a thin 64-bit Mach-O binary`.
- The CPU type must match the requested target architecture (`x86_64` or
  `aarch64`); mismatches report `Mach-O CPU ... does not match ...`.

## Diagnostics

The verifier functions raise `ValueError` for malformed headers, and the
CLI reports failures as `ERROR: <path>: <message>`.
