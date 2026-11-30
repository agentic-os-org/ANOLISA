'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { pathToFileURL } = require('node:url');

const MODULE_URL = pathToFileURL(
  path.resolve(__dirname, '../src/utils/timeseriesBuckets.ts'),
).href;

test('fillTokenBuckets accumulates token counts when multiple buckets map to the same slot', async () => {
  const { fillTokenBuckets } = await import(MODULE_URL);
  const startNs = 1_700_000_000_000_000_000;
  const endNs = startNs + 10_000_000_000;

  const filled = fillTokenBuckets(
    [
      {
        bucket_start_ns: startNs + 100_000_000,
        input_tokens: 100,
        output_tokens: 20,
        total_tokens: 120,
      },
      {
        bucket_start_ns: startNs + 400_000_000,
        input_tokens: 300,
        output_tokens: 50,
        total_tokens: 350,
      },
    ],
    startNs,
    endNs,
    5,
  );

  assert.equal(filled.length, 5);
  assert.deepEqual(filled[0], {
    bucket_start_ns: startNs,
    input_tokens: 400,
    output_tokens: 70,
    total_tokens: 470,
  });
});

test('fillModelBuckets accumulates per-model totals when multiple buckets map to the same slot', async () => {
  const { fillModelBuckets } = await import(MODULE_URL);
  const startNs = 1_700_000_000_000_000_000;
  const endNs = startNs + 10_000_000_000;

  const filled = fillModelBuckets(
    [
      { bucket_start_ns: startNs + 100_000_000, model: 'qwen', total_tokens: 120 },
      { bucket_start_ns: startNs + 400_000_000, model: 'qwen', total_tokens: 350 },
    ],
    startNs,
    endNs,
    5,
    ['qwen'],
  );

  assert.equal(filled.length, 5);
  assert.deepEqual(filled[0], {
    bucket_start_ns: startNs,
    model: 'qwen',
    total_tokens: 470,
  });
});
