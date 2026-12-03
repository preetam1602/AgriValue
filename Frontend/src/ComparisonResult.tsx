import type { CalculationResult } from './comparisonTypes';
import { inr, label, reasonText } from './comparisonInputs';

export default function ComparisonResult({ result }: { result: CalculationResult }) {
  const options = [...result.options].sort((a, b) => (a.rank ?? Infinity) - (b.rank ?? Infinity));
  return <section className="comparison-results" aria-labelledby="comparison-result-title">
    <h2 id="comparison-result-title">Saved comparison #{result.run_id} · {result.context.harvest.crop}</h2>
    <p>Saved {new Date(result.saved_at).toLocaleString()} · Data checked {result.as_of}</p>
    <p>Saved harvest: {result.context.harvest.quantity_qtl} qtl · {result.context.harvest.variety} · {result.context.harvest.grade} · Latest sale {result.context.harvest.latest_sale_date}</p>
    {result.context.harvest.cash_needed && <p>Saved cash need: {inr(result.context.harvest.cash_needed)} by {result.context.harvest.cash_needed_by}</p>}
    {result.requires_recalculation && <p className="storage-warning" role="status">Historical result: inputs or data have changed. Add fresh option inputs before calculating again. The saved amounts below have not been updated.</p>}
    <p>Estimates for this full harvest only. No profit probability has been estimated; this ranking does not recommend storage.</p>
    {!result.ranked_snapshot_ids.length && <p className="storage-warning">No feasible comparison yet. Review the missing inputs and exclusions below.</p>}
    <div className="panel-grid comparison-option-grid">{options.map(option => <article className="card" key={option.snapshot_id}>
      <h3>{option.storage_months ? 'Store one month' : 'Sell now'} · {option.provenance.market_names?.join(' / ') ?? option.provenance.current_price?.market_name ?? 'Market details unavailable'}</h3>
      <p>{option.rank ? `Rank ${option.rank} by estimated net return` : option.status === 'infeasible' ? 'Excluded by constraints' : 'Not evaluated'}</p>
      {option.net_return !== undefined && <p className="comparison-return">Estimated net return <strong>{inr(option.net_return)}</strong></p>}
      <p>Sale: {option.sale_date} · Payment: {option.payment_date ?? 'Not provided'}</p>
      {option.provenance.current_price && <p>Observed price date: {option.provenance.current_price.reporting_date ?? 'Unknown'} · {option.provenance.current_price.reporting_age_days ?? 'Unknown'} days old</p>}
      {option.provenance.forecast && <p>Saved forecast for {option.provenance.forecast.target_month}; data through {option.provenance.forecast.data_through}. Monthly estimate, not a guaranteed sale-day price.</p>}
      {option.provenance.warnings?.map(warning => <p key={warning} className="storage-warning">{reasonText(warning)}</p>)}
      {Object.keys(option.reasons).length > 0 && <ul>{Object.entries(option.reasons).map(([field, reason]) => <li key={field}>{label(field)}: {reasonText(reason)}</li>)}</ul>}
      <details><summary>See calculation and sources</summary>
        {option.revenue !== undefined && <dl className="comparison-amounts">
          <dt>Quantity offered</dt><dd>{option.quantity_qtl} qtl</dd><dt>Saleable after loss</dt><dd>{option.saleable_quantity_qtl} qtl</dd>
          <dt>Price used</dt><dd>{inr(option.price_per_qtl)} / qtl</dd><dt>Vehicle trips</dt><dd>{option.trips}</dd>
          <dt>Revenue</dt><dd>{inr(option.revenue)}</dd>
          {Object.entries(option.costs ?? {}).map(([key, value]) => <div className="comparison-amount-line" key={key}><dt>{label(key)}</dt><dd>{inr(value)}</dd></div>)}
          <dt>Waiting opportunity cost</dt><dd>{inr(option.waiting_opportunity_cost)}</dd>
          <dt>Net cash return</dt><dd>{inr(option.net_cash_return)}</dd>
          <dt>Initial funding required</dt><dd>{inr(option.minimum_initial_cash_required)}</dd>
          {option.cash_available_for_need_by_deadline !== undefined && <><dt>Cash releasable by your deadline</dt><dd>{inr(option.cash_available_for_need_by_deadline)}</dd></>}
        </dl>}
        <ul>{option.assumptions.map(assumption => <li key={assumption}>{assumption}</li>)}</ul>
        {option.formulas && <ul>{Object.entries(option.formulas).map(([name, formula]) => <li key={name}>{label(name)}: {formula}</li>)}</ul>}
        {option.cash_events && <ul>{option.cash_events.map((event, index) => <li key={index}>{event.date} · {label(event.kind)} · {inr(event.amount)}</li>)}</ul>}
        <p>Source: {option.source_id} · Saved input #{option.snapshot_id}</p>
        {option.provenance.current_price && <p>Original observation: {option.provenance.current_price.observation_id}. Source verification: {option.provenance.current_price.source_verified ? 'passed' : 'not passed'}.</p>}
        {option.provenance.forecast && <p>Forecast run #{option.provenance.forecast.run_id} · {option.provenance.forecast.model_version} · Generated {option.provenance.forecast.generated_at}</p>}
        {Object.entries(option.provenance.values ?? {}).filter(([, value]) => value !== null).map(([name, value]) => value && <p key={name}>{label(name)}: {String(value.value)} {value.unit} · {value.evidence.kind === 'farmer_input' ? 'User value' : 'Verified reference'}: {value.evidence.source} · Valid {value.evidence.effective_from} to {value.evidence.effective_to ?? 'no stated end date'}</p>)}
      </details>
    </article>)}</div>
    <details><summary>Saved comparison trace</summary><p>Harvest #{result.harvest_id} · Entered by account #{result.entered_by} · {result.calculator_version}</p><p>Digest: {result.calculation_digest}</p>
      {result.request && <p>Declared available cash: {inr(result.request.available_cash?.value == null ? undefined : String(result.request.available_cash.value))} · Transport budget: {result.request.transport_budget ? inr(String(result.request.transport_budget.value)) : 'No limit supplied'}</p>}
    </details>
  </section>;
}
