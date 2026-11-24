import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import ts from 'typescript';

const source = await readFile(new URL('../src/transportCapacity.ts', import.meta.url), 'utf8');
const { outputText } = ts.transpileModule(source, { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext } });
const { loadCapacityQtl, tripsForLoad } = await import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`);

test('known load and bags give the same capacity and whole-trip estimate', () => {
  assert.equal(loadCapacityQtl('600', 'kg'), '6.000000');
  assert.equal(loadCapacityQtl('6', 'qtl'), '6.000000');
  assert.equal(loadCapacityQtl('12', 'bags', '50'), '6.000000');
  assert.equal(tripsForLoad(20, '6.000000'), 4);
  assert.equal(tripsForLoad(12, '6.000000'), 2);
});

test('unknown or invalid capacity never produces a trip estimate', () => {
  for (const value of ['', '0', '-1', 'NaN', 'Infinity', '10000000000']) {
    assert.equal(loadCapacityQtl(value, 'qtl'), '');
    assert.equal(tripsForLoad(20, value), null);
  }
  assert.equal(loadCapacityQtl('1.5', 'bags', '50'), '');
  assert.equal(loadCapacityQtl('10', 'bags', ''), '');
  assert.equal(loadCapacityQtl('10', 'bags', '-2'), '');
  assert.equal(tripsForLoad(0, '6'), null);
  assert.equal(tripsForLoad(NaN, '6'), null);
});

test('trip rounding respects the stored precision without phantom extra trips', () => {
  assert.equal(tripsForLoad(0.07, '0.01'), 7);
  assert.equal(tripsForLoad(0.070001, '0.01'), 8);
  assert.equal(tripsForLoad(9999999999.999998, '9999999999.999997'), 2);
});
