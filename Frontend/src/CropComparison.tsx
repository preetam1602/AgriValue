import { useEffect, useRef, useState, type FormEvent } from 'react';
import { api, errorMessage, type Harvest } from './api';
import type { CalculationHistory, CalculationResult, ComparisonContext, MarketChoice, OptionTerms, QuotedValue } from './comparisonTypes';
import { expenseFields, label, priceAgeLabel, quoteEvidence, quotedValues, reasonText, valueFields } from './comparisonInputs';
import ComparisonResult from './ComparisonResult';

type Quote = { source: string; from: string; until: string; open: boolean };
const emptyQuote = (): Quote => ({ source: '', from: '', until: '', open: false });
type AddedOption = { id: number; name: string; months: number; terms: OptionTerms; gaps: Record<string, string> };

function QuoteFields({ id, value, change }: { id: string; value: Quote; change: (q: Quote) => void }) {
  return <div className="comparison-fields">
    <label htmlFor={`${id}-source`}>Source of your values / quote<input id={`${id}-source`} value={value.source} maxLength={1000} onChange={e => change({ ...value, source: e.target.value })} /></label>
    <label htmlFor={`${id}-from`}>Effective from<input id={`${id}-from`} type="date" value={value.from} onChange={e => change({ ...value, from: e.target.value })} /></label>
    <label htmlFor={`${id}-until`}>Effective through<input id={`${id}-until`} type="date" value={value.until} disabled={value.open} onChange={e => change({ ...value, until: e.target.value })} /></label>
    <label className="comparison-checkbox"><input type="checkbox" checked={value.open} onChange={e => change({ ...value, open: e.target.checked })} />The quote has no stated end date</label>
  </div>;
}

export default function CropComparison({ harvest, harvests, selectHarvest, close }: { harvest: Harvest; harvests: Harvest[]; selectHarvest: (id: number) => void; close: () => void }) {
  const [radius, setRadius] = useState('100');
  const [offset, setOffset] = useState(0);
  const [market, setMarket] = useState<MarketChoice | null>(null);
  const [months, setMonths] = useState(0);
  const [context, setContext] = useState<ComparisonContext | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [reload, setReload] = useState(0);
  const [error, setError] = useState('');
  const [draft, setDraft] = useState<Record<string, string>>({});
  const [distanceBasis, setDistanceBasis] = useState('');
  const [quote, setQuote] = useState<Quote>(emptyQuote);
  const [expenseDates, setExpenseDates] = useState<Record<string, string>>({});
  const [finance, setFinance] = useState('');
  const [financeCost, setFinanceCost] = useState('');
  const [options, setOptions] = useState<AddedOption[]>([]);
  const [cash, setCash] = useState('');
  const [budget, setBudget] = useState('');
  const [resourceQuote, setResourceQuote] = useState<Quote>(emptyQuote);
  const [result, setResult] = useState<CalculationResult | null>(null);
  const [history, setHistory] = useState<CalculationHistory | null>(null);
  const [historyError, setHistoryError] = useState('');
  const [historyLoading, setHistoryLoading] = useState(false);
  const request = useRef(0);
  const contextRequest = useRef(0);
  const historyRequest = useRef(0);
  const errorRef = useRef<HTMLDivElement>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const radiusValid = radius.trim() !== '' && Number.isFinite(Number(radius)) && Number(radius) > 0 && Number(radius) <= 500;
  useEffect(() => { if (error) errorRef.current?.focus(); }, [error]);
  useEffect(() => { headingRef.current?.focus(); }, []);
  useEffect(() => () => { request.current++; contextRequest.current++; historyRequest.current++; }, []);
  useEffect(() => {
    const id = ++contextRequest.current;
    if (!radiusValid) { setContext(null); setLoading(false); setError('Enter a radius greater than zero and at most 500 km.'); return; }
    setLoading(true); setError('');
    void api.comparisonContext(harvest.id, { radius_km: radius, offset, ...(market ? { market_id: market.id, source_id: market.source_id } : {}) })
      .then(value => { if (id === contextRequest.current) setContext(value); })
      .catch(e => { if (id === contextRequest.current) { setContext(null); setError(errorMessage(e)); } })
      .finally(() => { if (id === contextRequest.current) setLoading(false); });
    return () => { contextRequest.current++; };
  }, [harvest.id, radius, radiusValid, offset, market, reload]);
  useEffect(() => { void loadHistory(); }, [harvest.id]);

  async function loadHistory(before?: number) {
    const id = ++historyRequest.current;
    setHistoryError(''); setHistoryLoading(true);
    try {
      const page = await api.calculationHistory(harvest.id, before);
      if (id === historyRequest.current) setHistory(previous => before && previous ? { ...page, items: [...previous.items, ...page.items] } : page);
    } catch (e) { if (id === historyRequest.current) setHistoryError(errorMessage(e)); }
    finally { if (id === historyRequest.current) setHistoryLoading(false); }
  }
  function resetEditor() {
    setDraft({}); setExpenseDates({}); setQuote(emptyQuote()); setFinance(''); setFinanceCost(''); setDistanceBasis(''); setResult(null);
  }
  const action = context?.status === 'available' && context?.selected?.market.id === market?.id ? context?.selected?.actions.find(a => a.storage_months === months) : undefined;

  async function addOption(event: FormEvent) {
    event.preventDefault();
    if (!market || !action || busy || loading) return;
    const id = ++request.current;
    setBusy(true); setError('');
    try {
      const hasOwnValues = [...Object.values(draft), ...Object.values(expenseDates), finance, financeCost].some(value => value.trim() !== '');
      const evidence = hasOwnValues ? quoteEvidence(quote.source, quote.from, quote.until, quote.open) : undefined;
      const values = evidence ? quotedValues(draft, evidence) : {};
      const saved = await api.saveComparisonInputs(harvest.id, { source_id: market.source_id, market_id: market.id, storage_months: months,
        quantity_qtl: harvest.quantity_qtl,
        ...(distanceBasis ? { distance_basis: distanceBasis } : {}), values });
      if (id !== request.current) return;
      if (saved.requires_revalidation) throw new Error('Inputs changed while saving. Reload the available options and enter a fresh quote.');
      const dates: Record<string, QuotedValue> = {};
      if (evidence) for (const [name, value] of Object.entries(expenseDates)) if (value) dates[name] = { value, unit: 'date', evidence };
      const terms: OptionTerms = { snapshot_id: saved.id, expense_dates: dates };
      if (finance && evidence) terms.payment_finance_applicable = { value: finance === 'true', unit: 'boolean', evidence };
      if (financeCost !== '' && evidence) terms.payment_finance_cost = { value: financeCost, unit: 'INR/lot', evidence };
      setOptions(previous => [...previous, { id: saved.id, name: market.names.join(' / '), months, terms, gaps: saved.validation.input_gaps }]);
      setResult(null);
    } catch (e) { if (id === request.current) setError(errorMessage(e)); }
    finally { if (id === request.current) setBusy(false); }
  }
  async function calculate() {
    const id = ++request.current; setBusy(true); setError('');
    try {
      const evidence = cash !== '' || budget !== '' ? quoteEvidence(resourceQuote.source, resourceQuote.from, resourceQuote.until, resourceQuote.open) : undefined;
      const value = await api.calculateCrop(harvest.id, { options: options.map(o => o.terms), radius_km: radius,
        ...(cash !== '' && evidence ? { available_cash: { value: cash, unit: 'INR', evidence } } : {}),
        ...(budget !== '' && evidence ? { transport_budget: { value: budget, unit: 'INR', evidence } } : {}) });
      if (id === request.current) { setResult(value); void loadHistory(); }
    } catch (e) { if (id === request.current) setError(errorMessage(e)); }
    finally { if (id === request.current) setBusy(false); }
  }
  async function openSaved(runId: number) {
    const id = ++request.current; setBusy(true); setError('');
    try { const value = await api.savedCalculation(harvest.id, runId); if (id === request.current) setResult(value); }
    catch (e) { if (id === request.current) setError(errorMessage(e)); }
    finally { if (id === request.current) setBusy(false); }
  }

  return <section className="crop-comparison dashboard-panel" aria-labelledby="crop-comparison-title">
    <header className="dashboard-panel-heading"><div><h2 ref={headingRef} tabIndex={-1} id="crop-comparison-title">Compare selling or storing</h2><p>Use this harvest's recorded variety, grade, full quantity and sale deadline.</p></div><button className="button" type="button" onClick={close}>Close comparison</button></header>
    <div className="comparison-content">
      <fieldset disabled={busy} className="comparison-fields">
        <label>Crop<select value={harvest.crop} onChange={e => { const next = harvests.find(h => h.crop === e.target.value); if (next) selectHarvest(next.id); }}>{[...new Set(harvests.map(h => h.crop))].map(crop => <option key={crop}>{crop}</option>)}</select></label>
        <label>Harvest<select value={harvest.id} onChange={e => selectHarvest(Number(e.target.value))}>{harvests.filter(h => h.crop === harvest.crop).map(h => <option key={h.id} value={h.id}>#{h.id} · {h.variety} · {h.grade} · {h.quantity_qtl} qtl</option>)}</select></label>
        <label>Market radius (km)<input type="number" min="1" max="500" step="1" value={radius} onChange={e => { setRadius(e.target.value); setOffset(0); setMarket(null); resetEditor(); }} /></label>
      </fieldset>
      <p>{harvest.quantity_qtl} qtl · {harvest.variety} · {harvest.grade} · Latest sale {harvest.latest_sale_date}{harvest.cash_needed ? ` · Cash needed ₹${harvest.cash_needed} by ${harvest.cash_needed_by}` : ''}</p>
      <p className="field-help">Crop choices come from your loaded harvest records. Load older harvests below to use another recorded crop. No crop, grade or source equivalence is assumed.</p>
      {error && <div ref={errorRef} tabIndex={-1} role="alert"><p>{error}</p><button className="button" disabled={busy} onClick={() => setReload(n => n + 1)}>Reload available options</button></div>}
      {loading && <p role="status">Checking verified markets and saved forecasts…</p>}
      {context && context.status !== 'available' && <p className="storage-warning" role="status">{reasonText(context.status)}</p>}
      {context && context.status === 'available' && <>
        <label htmlFor="comparison-market">Verified market<select id="comparison-market" disabled={busy || loading} value={market?.id ?? ''} onChange={e => { setMarket(context.items.find(m => m.id === e.target.value) ?? null); resetEditor(); }}>
          <option value="">Choose a market</option>{context.items.map(m => <option key={m.id} value={m.id}>{m.names.join(' / ')} ({m.source_id}){m.distance_km == null ? ' · coordinates unavailable' : ` · ${m.distance_km.toFixed(1)} km`}</option>)}</select></label>
        <div className="session-actions"><button className="button" disabled={!offset || loading || busy} onClick={() => { setOffset(Math.max(0, offset - 100)); setMarket(null); resetEditor(); }}>Previous markets</button><button className="button" disabled={!context.has_more || loading || busy} onClick={() => { setOffset(offset + 100); setMarket(null); resetEditor(); }}>Next markets</button></div>
      </>}
      {action && !loading && <>
        <label>Sale timing<select disabled={busy} value={months} onChange={e => { setMonths(Number(e.target.value)); resetEditor(); }}><option value={0}>Sell now</option><option value={1}>Store one month</option></select></label>
        <p>Sale date {action.sale_date} · Checked {context?.as_of}</p>
        {Object.entries(action.support_gaps).map(([field, reason]) => <p className="storage-warning" key={field}>{label(field)}: {reasonText(reason)}</p>)}
        {action.provenance.current_price && <p>Observed price date: {action.provenance.current_price.reporting_date ?? 'Unknown'} · {priceAgeLabel(action.provenance.current_price.reporting_age_days)}</p>}
        {action.provenance.forecast && <p>Approved saved forecast for {action.provenance.forecast.target_month}; data through {action.provenance.forecast.data_through}.</p>}
        {!action.supported && <p>These data do not support this option. Saving costs cannot make an unsupported price or forecast eligible.</p>}
        <form onSubmit={addOption}><fieldset disabled={busy || !action.supported}>
          <h3>Costs and storage inputs</h3><p>Leave unknown values blank. Enter an explicit zero only for a known zero charge. Blank overrides use a verified reference only where one is listed.</p>
          <label>Distance basis<select value={distanceBasis} onChange={e => setDistanceBasis(e.target.value)}><option value="">Not provided</option><option value="road_quote">Road distance quote</option><option value="straight_line_estimate">Straight-line estimate</option></select></label>
          <div className="comparison-fields">{valueFields.filter((_, index) => months === 1 || index < 7).map(([name, title, unit, kind]) => <label key={name} htmlFor={`comparison-${name}`}>{title} {unit !== 'boolean' && unit !== 'description' && <span>({unit})</span>}
            {kind === 'boolean' ? <select id={`comparison-${name}`} value={draft[name] ?? ''} onChange={e => setDraft({ ...draft, [name]: e.target.value })}><option value="">Not provided</option><option value="true">Yes</option><option value="false">No</option></select>
              : <input id={`comparison-${name}`} type={kind === 'text' ? 'text' : 'number'} min={kind === 'text' ? undefined : '0'} step={kind === 'integer' ? '1' : '0.000001'} value={draft[name] ?? ''} onChange={e => setDraft({ ...draft, [name]: e.target.value })} />}
            {action.values[name] && <small className="field-help">Reference: {String(action.values[name]!.value)} {action.values[name]!.unit} · {action.values[name]!.evidence.source}</small>}
          </label>)}</div>
          <details><summary>When costs are paid and delayed-payment financing</summary><p>Positive costs need explicit payment dates. No same-day cash or free credit is assumed.</p>
            <div className="comparison-fields">{expenseFields.filter(name => months || !['storage', 'storage_handling'].includes(name)).map(name => <label key={name}>{label(name)} payment date<input type="date" value={expenseDates[name] ?? ''} onChange={e => setExpenseDates({ ...expenseDates, [name]: e.target.value })} /></label>)}</div>
            <label>Financing applies to delayed sale payment?<select value={finance} onChange={e => setFinance(e.target.value)}><option value="">Not provided</option><option value="true">Yes</option><option value="false">No</option></select></label>
            {finance === 'true' && <label>Financing cost (INR/lot)<input type="number" min="0" step="0.01" value={financeCost} onChange={e => setFinanceCost(e.target.value)} /></label>}
          </details>
          <h3>Source and dates for your entered terms</h3><p>These are recorded as your values, not independently verified references. Include the source for every term covered by this declaration.</p>
          <QuoteFields id="option-quote" value={quote} change={setQuote} />
          <button className="button" type="submit">Save and add this option</button>
        </fieldset></form>
      </>}
      <h3>Options in this comparison</h3>
      {!options.length && <p>Add an option after choosing a supported market and timing.</p>}
      <ul>{options.map(o => <li key={o.id}>{o.name} · {o.months ? 'Store one month' : 'Sell now'} · Saved input #{o.id}
        {Object.entries(o.gaps).map(([name, reason]) => <p key={name}>{label(name)}: {reasonText(reason)}</p>)}
        <button className="button" disabled={busy} onClick={() => { setOptions(previous => previous.filter(v => v.id !== o.id)); setResult(null); }}>Remove from comparison</button></li>)}</ul>
      <details><summary>Cash available and optional transport budget</summary><fieldset disabled={busy}>
        <p>Leave unknown amounts blank. Available cash is required when dated costs create a funding shortfall.</p>
        <div className="comparison-fields"><label>Uncommitted available cash (INR)<input type="number" min="0" step="0.01" value={cash} onChange={e => { setCash(e.target.value); setResult(null); }} /></label><label>Transport budget (INR, optional)<input type="number" min="0" step="0.01" value={budget} onChange={e => { setBudget(e.target.value); setResult(null); }} /></label></div>
        <QuoteFields id="resource-quote" value={resourceQuote} change={setResourceQuote} />
      </fieldset></details>
      <button className="button primary" disabled={busy || loading || !radiusValid || !options.length} onClick={() => void calculate()}>{busy ? 'Saving / checking…' : 'Compare and save results'}</button>
      {busy && <p role="status">Checking saved inputs, observed prices and evaluated forecasts. No models are trained during this request.</p>}
      {result && <ComparisonResult result={result} />}
      <h3>Saved comparisons for this harvest</h3>
      {historyLoading && <p role="status">Loading saved comparisons…</p>}
      {historyError && <p role="alert">{historyError} <button className="button" onClick={() => void loadHistory()}>Retry history</button></p>}
      {history && !history.items.length && <p>No saved comparisons yet.</p>}
      <ul>{history?.items.map(run => <li key={run.run_id}><button className="button" disabled={busy} onClick={() => void openSaved(run.run_id)}>Open comparison #{run.run_id} · {run.as_of} · {run.feasible_options} feasible options</button></li>)}</ul>
      {history?.has_more && <button className="button" disabled={busy || historyLoading} onClick={() => void loadHistory(history.next_before_id ?? undefined)}>Load older comparisons</button>}
    </div>
  </section>;
}
