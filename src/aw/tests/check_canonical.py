#!/usr/bin/env python3
"""Check valid AW JSON encoding vectors independently in Python and JavaScript.

This is a vector test, not a production wire decoder. Rejection of duplicate
keys, floats, excessive depth and unsafe integers is tested by Rust.
"""

import hashlib
import json
import subprocess
from decimal import Decimal
from pathlib import Path

vectors = Path(__file__).resolve().parents[1] / "crates/aw-contracts/tests/fixtures/canonical-vectors.json"
loaded = json.loads(vectors.read_text(encoding="utf-8"))
if not isinstance(loaded, list) or not loaded:
    raise ValueError("canonical vectors must be a nonempty list")
for vector in loaded:
    encoded = json.dumps(
        vector["input"], sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    if encoded.decode("utf-8") != vector["canonical"]:
        raise ValueError("Python canonical encoding differs from the vector")
    if hashlib.sha256(encoded).hexdigest() != vector["digest"]:
        raise ValueError("Python canonical digest differs from the vector")

# Service/audit can identify the exact snapshot independently of the host reply.
contracts = vectors.with_name("contracts.json")
approval = json.loads(contracts.read_text(encoding="utf-8"))
request = json.dumps(
    approval["approval-request-v1alpha1"], sort_keys=True, ensure_ascii=False, separators=(",", ":")
).encode("utf-8")
digest_file = vectors.with_name("approval-request.sha256")
if hashlib.sha256(request).hexdigest() != digest_file.read_text().strip():
    raise ValueError("Python approval request digest differs from the audit vector")

# A presenter can render the snapshot directly or retain each number losslessly.
presentation = vectors.with_name("approval-presentation.json")
example = json.loads(presentation.read_text(encoding="utf-8"))
displayed = json.loads(example["rawInputJson"], parse_float=Decimal)
if {key: str(value) for key, value in displayed.items()} != example["numberText"]:
    raise ValueError("Python approval presentation changed a numeric value")

subprocess.run(
    [
        "node",
        "--input-type=module",
        "-e",
        r"""
import { readFileSync } from 'node:fs';
import { createHash } from 'node:crypto';
import assert from 'node:assert/strict';
// Assemble object members directly: JS object enumeration reorders numeric keys.
function encode(value) {
  if (Array.isArray(value)) return '[' + value.map(encode).join(',') + ']';
  if (value !== null && typeof value === 'object') {
    return '{' + Object.keys(value).sort().map(
      key => JSON.stringify(key) + ':' + encode(value[key])
    ).join(',') + '}';
  }
  return JSON.stringify(value);
}
for (const vector of JSON.parse(readFileSync(process.argv[1], 'utf8'))) {
  const encoded = encode(vector.input);
  assert.equal(encoded, vector.canonical);
  assert.equal(createHash('sha256').update(encoded, 'utf8').digest('hex'), vector.digest);
}
const example = JSON.parse(readFileSync(process.argv[4], 'utf8'));
const displayed = JSON.parse(example.rawInputJson, (key, value, context) =>
  typeof value === 'number' ? context.source : value
);
assert.deepEqual(displayed, example.numberText);
const approval = JSON.parse(readFileSync(process.argv[2], 'utf8'));
assert.equal(
  createHash('sha256').update(encode(approval['approval-request-v1alpha1']), 'utf8').digest('hex'),
  readFileSync(process.argv[3], 'utf8').trim()
);
""",
        str(vectors),
        str(contracts),
        str(digest_file),
        str(presentation),
    ],
    check=True,
    timeout=15,
)
print("AW JSON vectors agree in Python and JavaScript; approval display preserves exact numbers")
