const graphemes = new Intl.Segmenter(undefined, { granularity: "grapheme" });

/** Return the longest prefix of whole graphemes within a code-point limit. */
export function truncateText(text: string, maxCodePoints: number): string {
  let codePoints = 0;
  for (const { segment, index } of graphemes.segment(text)) {
    for (const _ of segment) {
      if (codePoints >= maxCodePoints) return text.slice(0, index);
      codePoints++;
    }
  }
  return text;
}
