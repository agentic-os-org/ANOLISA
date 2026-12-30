/**
 * Quote an arbitrary user or model query for an FTS5 MATCH expression.
 *
 * An FTS5 MATCH expression is a C string: a NUL character ends it early, so a
 * query such as `foo\u0000bar` reaches SQLite as `"foo` and fails with
 * "unterminated string" instead of searching. NUL is replaced with a space so
 * the terms on either side stay separate; no other code point has this effect.
 */
export function sanitizeFts5Query(raw: string): string {
  const query = raw.replace(/\u0000/g, " ");
  const parts: string[] = [];
  const phraseRegex = /"([^"]+)"/g;
  let match: RegExpExecArray | null;
  let lastIndex = 0;

  while ((match = phraseRegex.exec(query)) !== null) {
    const before = query.slice(lastIndex, match.index);
    for (const t of before.split(/\s+/).filter(Boolean)) {
      parts.push(`"${t.replace(/"/g, "")}"`);
    }
    const phrase = match[1].replace(/"/g, "").trim();
    if (phrase) {
      parts.push(`"${phrase}"`);
    }
    lastIndex = match.index + match[0].length;
  }

  for (const t of query.slice(lastIndex).split(/\s+/).filter(Boolean)) {
    parts.push(`"${t.replace(/"/g, "")}"`);
  }

  return parts.length > 0 ? parts.join(" ") : '""';
}
