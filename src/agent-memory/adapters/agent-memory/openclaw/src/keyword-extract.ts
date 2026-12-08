/**
 * BM25 auto-recall keyword extraction, query limits and rank fusion.
 *
 * Long natural-language prompts dilute BM25 signal with stopwords,
 * causing FTS5 to return empty results. This module extracts salient
 * keywords and builds progressively shorter query candidates so the
 * BM25 search can find matching memories. Reciprocal-rank fusion combines
 * those queries without comparing raw scores from different searches.
 */

/** English stopwords filtered before keyword extraction. */
const STOP_WORDS = new Set([
  "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
  "have", "has", "had", "do", "does", "did", "will", "would", "should",
  "could", "may", "might", "must", "shall", "can", "what", "who", "whom",
  "whose", "which", "that", "this", "these", "those", "i", "you", "he",
  "she", "it", "we", "they", "me", "him", "her", "us", "them", "my",
  "your", "his", "its", "our", "their", "to", "of", "in", "on",
  "at", "by", "for", "with", "about", "against", "between", "into",
  "through", "during", "before", "after", "above", "below", "from",
  "up", "down", "out", "off", "over", "under", "again", "further",
  "then", "once", "here", "there", "when", "where", "why", "how", "all",
  "any", "both", "each", "few", "more", "most", "other", "some", "such",
  "no", "nor", "not", "only", "own", "same", "so", "than", "too", "very",
  "just", "also", "and", "but", "or", "if", "because", "as", "until",
  "while", "answer", "tell", "give", "say", "know", "think", "want",
  "need", "like", "get", "got", "make", "made", "go", "going",
]);

/**
 * Maximum keywords retained. Stride-sampled from the full list so later
 * words in the prompt are represented, not just the first N.
 */
const MAX_KEYWORDS = 8;

/**
 * Maximum UTF-8 byte length for any single query candidate.  The
 * server-side memory_search tool rejects queries over 1024 bytes.
 */
export const MAX_QUERY_BYTES = 1024;

/** Raw fallback limit in UTF-16 code units, backing off incomplete code points. */
const MAX_RAW_QUERY_UNITS = 200;

/**
 * Maximum number of results to inject into the prompt.  Aligns with
 * the per-candidate top_k so we never show more than 5 memories.
 */
export const MAX_RESULTS = 5;

/**
 * Reciprocal-rank fusion constant.  Standard RRF uses k=60.
 */
export const RRF_K = 60;

interface RankedRecallHit {
  hit: Record<string, unknown>;
  score: number;
  bestContribution: number;
}

/**
 * Fuse ordered search batches by path using reciprocal ranks. Raw BM25 scores
 * from different queries are incomparable; the best individual rank chooses
 * the payload, while the summed contributions choose the final order.
 */
export class RecallRankFusion {
  private readonly entries = new Map<string, RankedRecallHit>();

  /** Add one candidate's hits in the order returned by memory_search. */
  addBatch(batch: readonly Record<string, unknown>[]): void {
    for (let rank = 0; rank < batch.length; rank++) {
      const hit = batch[rank];
      const contribution = 1 / (RRF_K + rank + 1);
      const key = String(hit.path ?? "") || JSON.stringify(hit);
      const existing = this.entries.get(key);
      if (existing) {
        existing.score += contribution;
        if (contribution > existing.bestContribution) {
          existing.hit = hit;
          existing.bestContribution = contribution;
        }
      } else {
        this.entries.set(key, {
          hit,
          score: contribution,
          bestContribution: contribution,
        });
      }
    }
  }

  /** Top hits, preserving first-occurrence order when fused scores tie. */
  results(): Record<string, unknown>[] {
    return Array.from(this.entries.values())
      .sort((a, b) => b.score - a.score)
      .slice(0, MAX_RESULTS)
      .map((entry) => entry.hit);
  }
}

/**
 * Extract salient keywords from text.
 *
 * Strips non-ASCII characters (emoji, CJK, Cyrillic, accented letters,
 * curly quotes) before tokenising, so English prompts containing a
 * stray emoji or smart-quote still produce useful keywords.  Purely
 * non-ASCII text (e.g. a CJK-only prompt) naturally yields zero
 * keywords, which the caller treats as "no extraction possible" and
 * falls through to the raw-query path.
 *
 * Keywords are lowercased, deduplicated, and filtered to >= 2 chars.
 * While 2-char tokens (AI, ID, UK) cause the BM25 backend to fall back
 * to LIKE search with AND semantics, they are important domain terms
 * that should still be included — other candidates (CJK trigrams,
 * raw query) will also be tried and merged via reciprocal-rank fusion.
 *
 * When the unique keyword count exceeds MAX_KEYWORDS, endpoints-
 * inclusive linear spacing ensures both the first and last keyword
 * are always included.
 */
export function extractKeywords(text: string): string {
  const asciiOnly = text.replace(/[^\x00-\x7F]/g, " ");

  const words = asciiOnly
    .toLowerCase()
    .replace(/[^a-z0-9\s]/g, " ")
    .split(/\s+/)
    .filter((w) => w.length >= 2 && !STOP_WORDS.has(w));

  const seen = new Set<string>();
  const unique = words.filter((w) => {
    if (seen.has(w)) return false;
    seen.add(w);
    return true;
  });

  if (unique.length <= MAX_KEYWORDS) return unique.join(" ");

  // Endpoints-inclusive linear spacing: index 0 is always the first
  // keyword and index (length-1) is always the last.
  return Array.from({ length: MAX_KEYWORDS }, (_, i) =>
    unique[Math.round((i * (unique.length - 1)) / (MAX_KEYWORDS - 1))]
  ).join(" ");
}

/**
 * Extract CJK trigram segments from text for query candidates.
 *
 * CJK text lacks word boundaries (spaces), so a long CJK sentence
 * cannot be meaningfully split into "keywords".  Instead, we extract
 * overlapping trigrams (3 consecutive CJK characters) from the text.
 * Each trigram is >= 3 characters, so the BM25 backend's trigram
 * tokenizer can match them directly without falling into the
 * `search_like()` AND path.
 *
 * Returns an array of trigram strings.  The caller joins them into
 * space-separated query candidates.
 */
export function extractCjkTrigrams(text: string): string[] {
  // Keep only CJK Unified Ideographs (U+4E00..U+9FFF, Extension A
  // U+3400..U+4DBF), Hiragana (U+3040..U+309F), Katakana
  // (U+30A0..U+30FF), CJK Compatibility (U+F900..U+FAFF), the
  // supplementary ideograph planes (Extensions B..I, U+20000..U+2EE5F;
  // Extensions G..H, U+30000..U+323AF), and CJK Compatibility
  // Supplements (U+2F800..U+2FA1F).  The `u` flag is required so the
  // supplementary ranges match whole code points instead of lone
  // surrogates.
  const cjkChars = Array.from(
    text.replace(
      /[^\u4e00-\u9fff\u3400-\u4dbf\u3040-\u309f\u30a0-\u30ff\uf900-\ufaff\u{20000}-\u{2ee5f}\u{2f800}-\u{2fa1f}\u{30000}-\u{323af}]/gu,
      "",
    ),
  );
  if (cjkChars.length < 3) return [];

  // Extract overlapping trigrams from the CJK character sequence.
  // cjkChars holds one code point per element, so supplementary
  // ideographs such as 𠮷 (U+20BB7) count as a single character and
  // never split into lone surrogates inside a trigram.
  const trigrams: string[] = [];
  const seen = new Set<string>();
  for (let i = 0; i < cjkChars.length - 2; i++) {
    const trigram = cjkChars[i] + cjkChars[i + 1] + cjkChars[i + 2];
    if (!seen.has(trigram)) {
      seen.add(trigram);
      trigrams.push(trigram);
    }
  }
  return trigrams;
}

/**
 * Keep a UTF-16 length limit from splitting a surrogate pair.
 */
function truncateToCodeUnitLimit(text: string, limit: number): string {
  let end = Math.max(0, Math.min(text.length, limit));
  if (end > 0 && end < text.length) {
    const previous = text.charCodeAt(end - 1);
    const next = text.charCodeAt(end);
    if (previous >= 0xd800 && previous <= 0xdbff && next >= 0xdc00 && next <= 0xdfff) {
      end--;
    }
  }
  return text.slice(0, end);
}

/**
 * Truncate a string so its UTF-8 encoding does not exceed maxBytes.
 */
function truncateToByteLimit(text: string, maxBytes: number): string {
  if (new TextEncoder().encode(text).byteLength <= maxBytes) return text;

  let lo = 0;
  let hi = text.length;
  while (lo < hi) {
    const mid = Math.ceil((lo + hi) / 2);
    if (new TextEncoder().encode(text.slice(0, mid)).byteLength <= maxBytes) {
      lo = mid;
    } else {
      hi = mid - 1;
    }
  }
  return truncateToCodeUnitLimit(text, lo);
}

/**
 * Fit space-separated keyword tokens within `maxBytes` UTF-8 bytes without
 * letting a single oversized token (e.g. a pasted base64/JWT blob) cause the
 * entire keyword candidate to be dropped by the byte-limit filter.
 */
function fitKeywordsToByteLimit(query: string, maxBytes: number): string {
  if (!query) return "";
  const encoder = new TextEncoder();
  if (encoder.encode(query).byteLength <= maxBytes) return query;

  const words = query.split(" ").filter(Boolean);
  const kept: string[] = [];
  let usedBytes = 0;

  // Prefer normal-sized salient tokens first so one >1KB blob cannot evict
  // real trailing keywords from the recall candidate.
  for (const w of words) {
    const wBytes = encoder.encode(w).byteLength;
    if (wBytes > maxBytes) continue;
    const sepBytes = kept.length > 0 ? 1 : 0;
    if (usedBytes + sepBytes + wBytes <= maxBytes) {
      kept.push(w);
      usedBytes += sepBytes + wBytes;
    }
  }

  if (kept.length > 0) return kept.join(" ");
  return truncateToByteLimit(query, maxBytes);
}

/**
 * Build deduplicated query candidates for BM25 auto-recall.
 *
 * Candidates:
 * 1. Extracted keywords (stride-sampled with tail coverage, <= 8 words).
 * 2. First 3 keywords (shorter fallback for sparse corpora).
 * 3. CJK trigram segments (sampled, <= 8 trigrams) — for CJK prompts
 *    that have no space-separated keywords.  Each trigram is >= 3
 *    chars so the BM25 backend uses trigram matching, not LIKE AND.
 * 4. CJK trigram top-3 — shorter CJK fallback.
 * 5. Truncated raw prompt (up to 200 UTF-16 code units, code-point-safe).
 * 6. Full raw prompt (byte-safe, <= 1024 bytes) — last resort.
 *
 * All candidates are truncated to MAX_QUERY_BYTES (1024) UTF-8 bytes.
 * The list is deduplicated (order-preserving).
 */
export function buildRecallQueries(text: string): string[] {
  const keywords = extractKeywords(text);
  const cjkTrigrams = extractCjkTrigrams(text);

  const truncated = truncateToByteLimit(
    truncateToCodeUnitLimit(text, MAX_RAW_QUERY_UNITS), MAX_QUERY_BYTES,
  );
  const fullText = truncateToByteLimit(text, MAX_QUERY_BYTES);

  const candidates: string[] = [];
  const boundedKeywords = fitKeywordsToByteLimit(keywords, MAX_QUERY_BYTES);
  if (boundedKeywords) candidates.push(boundedKeywords);

  const top3 = boundedKeywords
    ? fitKeywordsToByteLimit(boundedKeywords.split(" ").slice(0, 3).join(" "), MAX_QUERY_BYTES)
    : "";
  if (top3) candidates.push(top3);

  // CJK trigram candidates: stride-sample up to MAX_KEYWORDS trigrams,
  // joined with spaces so each trigram (>= 3 chars) is matched by the
  // BM25 backend's trigram tokenizer.
  if (cjkTrigrams.length > 0) {
    let trigramQuery: string;
    if (cjkTrigrams.length <= MAX_KEYWORDS) {
      trigramQuery = cjkTrigrams.join(" ");
    } else {
      const step = (cjkTrigrams.length - 1) / (MAX_KEYWORDS - 1);
      trigramQuery = Array.from({ length: MAX_KEYWORDS }, (_, i) =>
        cjkTrigrams[Math.round(i * step)]
      ).join(" ");
    }
    candidates.push(trigramQuery);

    // Shorter CJK fallback: first 3 trigrams.
    const trigramTop3 = cjkTrigrams.slice(0, 3).join(" ");
    if (trigramTop3 !== trigramQuery) candidates.push(trigramTop3);
  }

  if (truncated.length >= 2) candidates.push(truncated);
  if (fullText.length >= 2 && fullText !== truncated) candidates.push(fullText);

  const seen = new Set<string>();
  return candidates.filter((q) => {
    if (q.length < 2 || seen.has(q)) return false;
    if (new TextEncoder().encode(q).byteLength > MAX_QUERY_BYTES) return false;
    seen.add(q);
    return true;
  });
}
