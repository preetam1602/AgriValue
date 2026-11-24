import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import ts from 'typescript';

const source = await readFile(new URL('../src/storageCapacity.ts', import.meta.url), 'utf8');
const { outputText } = ts.transpileModule(source, { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext } });
const { storageOverflow } = await import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`);

test('storage warning identifies only excess quantities, including zero storage', () => {
  assert.deepEqual(storageOverflow(25, '20'), { quantity: 25, capacity: 20, excess: 5 });
  assert.deepEqual(storageOverflow(25, '0'), { quantity: 25, capacity: 0, excess: 25 });
  assert.equal(storageOverflow(20, '20'), null);
  assert.equal(storageOverflow(19, '20'), null);
});

test('unit conversions and decimal boundaries do not create false shortages', () => {
  for (const converted of [2500 * 0.01, 2.5 * 10, 50 * 50 / 100]) {
    assert.equal(storageOverflow(converted, '25'), null);
    assert.equal(storageOverflow(converted, '20').excess, 5);
  }
  assert.equal(storageOverflow(0.1 + 0.2, '0.3'), null);
  assert.equal(storageOverflow(0.300001, '0.3').excess, 0.000001);
});

test('incomplete or invalid inputs do not show a warning', () => {
  for (const value of ['', ' ', 'unknown', '-1', 'Infinity']) assert.equal(storageOverflow(25, value), null);
  for (const quantity of [0, -1, NaN, Infinity]) assert.equal(storageOverflow(quantity, '0'), null);
});
