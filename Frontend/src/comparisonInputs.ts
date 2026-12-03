import type { Evidence, QuotedValues } from './comparisonTypes';

export const valueFields = [
  ['distance', 'One-way distance', 'km', 'number'], ['transport_rate', 'Transport rate', 'INR/vehicle-km', 'number'],
  ['vehicle_capacity', 'Vehicle capacity override (optional)', 'qtl', 'number'],
  ['commission', 'Commission', 'percent/revenue', 'number'], ['market_fee', 'Market fee', 'percent/revenue', 'number'],
  ['labour', 'Market labour', 'INR/qtl', 'number'], ['payment_delay', 'Days until sale payment', 'day', 'integer'],
  ['storage_suitable', 'Suitable for this crop and storage?', 'boolean', 'boolean'],
  ['storage_conditions', 'Describe the storage conditions', 'description', 'text'],
  ['storage_limit', 'Supported storage duration', 'month', 'integer'], ['available_storage', 'Available own storage', 'qtl', 'number'],
  ['loss_rate', 'Monthly quantity loss', 'percent/month', 'number'], ['storage_rate', 'Storage rate', 'INR/qtl/month', 'number'],
  ['storage_handling', 'Storage handling', 'INR/lot', 'number'], ['waiting_applicable', 'Waiting opportunity cost applies?', 'boolean', 'boolean'],
  ['waiting_rate', 'Waiting opportunity cost rate', 'percent/month', 'number'],
] as const;
export const expenseFields = ['transport', 'commission', 'market_fee', 'labour', 'storage', 'storage_handling', 'payment_finance'] as const;
export const label = (value: string) => value.replaceAll('_', ' ').replaceAll(':', ' · ');

export function quoteEvidence(source: string, from: string, until: string, openEnded: boolean): Evidence {
  if (!source.trim() || !from || (!until && !openEnded)) throw new Error('Enter the source and effective dates, or explicitly choose no stated end date.');
  if (until && until < from) throw new Error('The end date cannot be before the start date.');
  return { kind: 'farmer_input', source: source.trim(), effective_from: from, effective_to: openEnded ? null : until };
}

export function quotedValues(draft: Record<string, string>, evidence: Evidence): QuotedValues {
  const result: QuotedValues = {};
  for (const [name, , unit, kind] of valueFields) {
    const raw = draft[name];
    if (raw === undefined || raw.trim() === '') continue; // Unknown is never zero.
    let value: string | number | boolean = raw;
    if (kind === 'boolean') {
      if (!['true', 'false'].includes(raw)) throw new Error('Choose Yes or No.');
      value = raw === 'true';
    } else if (kind === 'integer') {
      if (!/^\d+$/.test(raw) || !Number.isSafeInteger(Number(raw))) throw new Error('Day and month counts must be whole nonnegative numbers.');
      value = Number(raw);
    }
    result[name] = { value, unit, evidence };
  }
  return result;
}

const reasons: Record<string, string> = {
  unsupported_crop: 'This crop has no approved market mapping yet. No substitute crop has been chosen.',
  incompatible_variety_or_grade: 'This recorded variety or grade has no compatible verified source mapping. No other grade has been substituted.',
  no_verified_market_mapping: 'No market mapping is verified for these crop details and dates.',
  missing_or_ambiguous_verified_mapping: 'A unique verified crop, variety and grade mapping is missing.',
  missing_essential_value: 'An essential value has not been provided.',
  missing_source_and_market: 'Choose a verified market.',
  no_unique_current_approved_forecast_for_sale_month: 'Storage is not evaluated: no current approved forecast matches the sale month.',
  price_over_30_days_or_missing_date: 'Excluded: price is over 30 days old or has no usable reporting date.',
  missing_unverified_or_conflicting_latest_price: 'The latest price is missing, unverified or conflicting. An older price has not been substituted.',
  missing_supported_positive_price: 'No supported price is available.',
  stale_harvest_farm_cost_configuration_or_date: 'Inputs changed or expired. Add fresh option inputs and calculate again.',
  missing_conflicting_coordinates_or_outside_radius: 'Market coordinates are unavailable/conflicting, or the market is outside your radius.',
  crop_not_suitable_for_declared_storage: 'This crop is not suitable for the declared storage.',
  no_nonnegative_feasible_submitted_sell_now_base: 'An applicable waiting cost needs a feasible sell-now comparison first.',
  upfront_funding_not_declared: 'Available cash is needed to check payments due before sale proceeds.',
  missing_explicit_cost_payment_date: 'Enter when this positive cost must be paid.',
  option_cannot_release_required_net_cash_by_deadline: 'Net sale receipts cannot cover your cash need by its deadline.',
  old_price_8_to_30_days: 'Older price: this estimate uses a report aged 8–30 days.',
};
export const reasonText = (code: string) => reasons[code] ?? label(code);
export const priceAgeLabel = (age: number | null) => age == null ? 'Reporting date unknown' : age < 0 ? 'Future reporting date' : age > 30 ? 'Price over 30 days old' : age > 7 ? 'Older price (8–30 days)' : 'Current price (0–7 days)';
export const inr = (value?: string | null) => value == null ? 'Not evaluated' : new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR', maximumFractionDigits: 2 }).format(Number(value));
