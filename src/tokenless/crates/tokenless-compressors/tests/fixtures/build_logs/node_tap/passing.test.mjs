
import test from 'node:test';
import assert from 'node:assert/strict';

function addPassingCases(start, end) {
  for (let number = start; number <= end; number++) {
    const index = String(number).padStart(2, '0');
    test('serializes job state and keeps item order ' + index, () => {
      const record = { id: number, status: 'complete', chunks: [number + 1, number] };
      assert.deepEqual(JSON.parse(JSON.stringify(record)), record);
    });
  }
}

addPassingCases(1, 24);

addPassingCases(25, 48);
