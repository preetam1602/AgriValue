import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';
import test from 'node:test';
import ts from 'typescript';
import { renderToStaticMarkup } from 'react-dom/server';
import { createElement } from 'react';

const uri = source => `data:text/javascript;base64,${Buffer.from(source).toString('base64')}`;
const source = await readFile(new URL('../src/comparisonInputs.ts', import.meta.url), 'utf8');
const helperUrl = uri(ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } }).outputText);
const helpers = await import(helperUrl);

test('comparison inputs preserve explicit zero/false and omit unknown/reference-only fields', () => {
  const evidence = helpers.quoteEvidence('My declared quote', '2026-12-03', '2027-02-01', false);
  const values = helpers.quotedValues({ labour: '0', loss_rate: '', waiting_applicable: 'false', payment_delay: '0', distance: '12.123456' }, evidence);
  assert.equal(values.labour.value, '0');
  assert.equal(values.waiting_applicable.value, false);
  assert.equal(values.payment_delay.value, 0);
  assert.equal(values.distance.value, '12.123456');
  assert.equal(values.loss_rate, undefined);
  assert.equal(values.commission, undefined);
  assert.equal(values.labour.evidence.kind, 'farmer_input');
});

test('comparison quotes require dates/source and whole payment periods', () => {
  assert.throws(() => helpers.quoteEvidence('', '2026-12-03', '2027-02-01', false));
  assert.throws(() => helpers.quoteEvidence('quote', '2026-12-03', '', false));
  assert.throws(() => helpers.quoteEvidence('quote', '2026-12-03', '2026-11-01', false));
  const evidence = helpers.quoteEvidence('quote', '2026-12-03', '', true);
  assert.equal(evidence.effective_to, null);
  assert.throws(() => helpers.quotedValues({ payment_delay: '1.5' }, evidence));
  assert.throws(() => helpers.quotedValues({ waiting_applicable: 'unknown' }, evidence));
});

test('unsupported and unavailable forecast messages do not imply substituted grades or zero returns', () => {
  assert.match(helpers.reasonText('unsupported_crop'), /no approved market mapping/);
  assert.match(helpers.reasonText('incompatible_variety_or_grade'), /No other grade/);
  assert.match(helpers.reasonText('no_unique_current_approved_forecast_for_sale_month'), /no current approved forecast/);
  assert.equal(helpers.inr(undefined), 'Not evaluated');
  assert.match(helpers.priceAgeLabel(7), /Current/);
  assert.match(helpers.priceAgeLabel(8), /Older/);
  assert.match(helpers.priceAgeLabel(30), /Older/);
  assert.match(helpers.priceAgeLabel(31), /over 30/);
});

test('saved results render historical warnings, exclusions, dates and escaped provenance', async () => {
  const require = createRequire(import.meta.url);
  let compiled = ts.transpileModule(await readFile(new URL('../src/ComparisonResult.tsx', import.meta.url), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  compiled = compiled.replaceAll('"react/jsx-runtime"', JSON.stringify(pathToFileURL(require.resolve('react/jsx-runtime')).href))
    .replace(/(['"])\.\/comparisonInputs\1/g, JSON.stringify(helperUrl));
  const { default: Result } = await import(uri(compiled));
  const value = { run_id: 8, saved_at: '2026-12-03T10:00:00Z', as_of: '2026-12-03', harvest_id: 7, entered_by: 1,
    requires_recalculation: true, ranked_snapshot_ids: [], calculation_digest: 'digest', calculator_version: 'fixture',
    context: { harvest: { crop: 'Fixture crop' } }, options: [{ snapshot_id: 6, source_id: 'fixture', market_id: 'm', storage_months: 1,
      status: 'unevaluable', reasons: { forecast: 'no_unique_current_approved_forecast_for_sale_month' }, assumptions: [],
      sale_date: '2027-01-03', payment_date: null, provenance: { market_names: ['Fixture market'], current_price: {
        observation_id: 'obs-fixture', reporting_date: '2026-11-01', reporting_age_days: 32, source_verified: true },
        values: { labour: { value: '0', unit: 'INR/qtl', evidence: { kind: 'farmer_input', source: '<script>bad()</script>', effective_from: '2026-12-03', effective_to: null } } } } }] };
  const html = renderToStaticMarkup(createElement(Result, { result: value }));
  assert.match(html, /Historical result/);
  assert.match(html, /No feasible comparison yet/);
  assert.match(html, /2026-11-01/);
  assert.match(html, /no current approved forecast/);
  assert.match(html, /User value/);
  assert.ok(!html.includes('<script>'));
  assert.ok(!html.includes('₹0'));
  value.requires_recalculation = false;
  value.ranked_snapshot_ids = [6];
  Object.assign(value.options[0], { status: 'feasible', storage_months: 0, rank: 1, reasons: {},
    revenue: '100.00', costs: { transport: '3.00', commission: '1.00' }, net_return: '96.00',
    net_cash_return: '96.00', quantity_qtl: '1', saleable_quantity_qtl: '1', price_per_qtl: '100', trips: 1,
    waiting_opportunity_cost: '0.00', minimum_initial_cash_required: '0.00' });
  const eligible = renderToStaticMarkup(createElement(Result, { result: value }));
  assert.match(eligible, /Rank 1 by estimated net return/);
  assert.match(eligible, /Estimated net return/);
  assert.match(eligible, /₹96\.00/);
  assert.match(eligible, /Revenue/);
  assert.match(eligible, /commission/);
  assert.ok(!eligible.includes('Historical result'));
});
