# Snapshot PNG Validation Contract

`ce_runner.snapshot_images` decides whether a captured reference image can be
injected into the sandbox. `_complete_png` validates the PNG container without
decompressing pixel data. `has_reference_image` accepts a trial record only
when the record is not failed and its base64 payload satisfies that contract.

## Chunk framing

- The payload starts with the eight-byte PNG signature.
- Every chunk type consists of four ASCII letters.
- Each chunk carries a CRC over its type and payload.
- The first chunk is a 13-byte IHDR and no later chunk repeats IHDR.
- IEND is empty, closes the payload exactly, and follows non-empty IDAT data.
- IDAT chunks are consecutive; a second IDAT after another chunk is rejected.

## IHDR constraints

- Width and height are between 1 and 2^31 - 1.
- Bit depth matches the color type: grayscale 1/2/4/8/16, truecolor 8/16,
  indexed 1/2/4/8, grayscale-alpha 8/16, and truecolor-alpha 8/16.
- Compression method, filter method, and interlace method are 0, 0, and 0 or 1.

## Palette constraints

- PLTE is optional for truecolor and truecolor-alpha, and forbidden for
  grayscale and grayscale-alpha.
- Indexed images require PLTE before image data.
- PLTE appears at most once, before IDAT, with 1 to 256 RGB triples.
- Indexed palettes contain at most 2^bit-depth entries.

## Reference names

`sandbox_reference_paths` accepts only relative PNG names with non-empty path
segments. Backslashes, drive letters, absolute paths, empty segments, dot
segments, parent traversal, and C0/DEL/C1 control characters are skipped.
Accepted names are mapped to `/workspace/<name>` in input order.
