# Snapshot PNG Validation Examples

## Accepted containers

A minimal truecolor image is accepted:

- IHDR with width 1, height 1, bit depth 8, color type 2.
- One non-empty IDAT chunk.
- An empty IEND chunk with no trailing bytes.

An indexed image is accepted when a PLTE chunk with 1 to 2^bit-depth entries
appears after IHDR and before the first IDAT chunk. Consecutive IDAT chunks and
ancillary chunks before or after the IDAT run are accepted.

## Rejected headers

These headers are rejected even when chunk CRCs and framing are valid:

- Width 0 or height 0.
- Bit depth 3 for truecolor or bit depth 16 for indexed color.
- Unknown color type, compression method, filter method, or interlace value.
- A 12-byte or 14-byte IHDR payload.

## Rejected palettes and chunk order

- Indexed image without PLTE.
- PLTE after the first IDAT chunk.
- Duplicate PLTE chunks in one image.
- Indexed PLTE with more entries than the bit depth allows.
- Grayscale or grayscale-alpha image carrying PLTE.
- Non-letter chunk type bytes such as `ID1T`, `ID T`, or a NUL byte.
- IDAT, another chunk, then a later IDAT.
- Non-empty IEND, missing IEND, truncated chunk, or trailing bytes.

## Reference name examples

Accepted: `good.png`, `subdir/ref.PNG`, `a/b/c.png`.

Rejected and skipped: `./good.png`, `a//b.png`, `a/./b.png`, `../good.png`,
`a/../b.png`, `/workspace/good.png`, `C:secret.png`, `sub\\ref.png`,
`bad\n.png`, `bad\x7f.png`, and `dir\x85/ref.png`.
