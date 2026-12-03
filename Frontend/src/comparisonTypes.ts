import type { Farm, Harvest } from './api';

export type Evidence = { kind: 'farmer_input' | 'verified_reference'; source: string; effective_from: string; effective_to: string | null; verified_by?: string; verified_on?: string };
export type QuotedValue = { value: string | number | boolean; unit: string; evidence: Evidence };
export type QuotedValues = Record<string, QuotedValue | null>;
export type MarketChoice = { id: string; source_id: string; names: string[]; distance_km: number | null };
export type Provenance = {
  market_names?: string[];
  current_price?: { market_name?: string; reporting_date: string | null; reporting_age_days: number | null; modal_price: string | null; source_verified: boolean; observation_id: string; quality_flags: string[] };
  forecast?: { target_month: string; data_through: string; model_version: string; run_id: number; point_price: string; generated_at: string };
  warnings?: string[]; reporting_dates?: string[]; straight_line_distance_km?: number;
  values?: QuotedValues; mapping?: { evidence: Evidence }; input_snapshot_id?: number;
};
export type ComparisonContext = { status: string; as_of: string; context: { farm: Farm; harvest: Harvest }; items: MarketChoice[]; has_more: boolean; mapping_exclusions: string[];
  selected: null | { market: MarketChoice; actions: { storage_months: number; supported: boolean; support_gaps: Record<string, string>; input_gaps: Record<string, string>; values: QuotedValues; provenance: Provenance; sale_date: string }[] } };
export type OptionTerms = { snapshot_id: number; expense_dates: Record<string, QuotedValue>; payment_finance_applicable?: QuotedValue; payment_finance_cost?: QuotedValue };
export type CalculationRequest = { options: OptionTerms[]; radius_km: string; available_cash?: QuotedValue; transport_budget?: QuotedValue };
export type CalculationOption = { snapshot_id: number; source_id: string; market_id: string; storage_months: number; sale_date: string; payment_date: string | null; status: string;
  reasons: Record<string, string>; provenance: Provenance; assumptions: string[]; rank?: number;
  quantity_qtl?: string; saleable_quantity_qtl?: string; price_per_qtl?: string; trips?: number; revenue?: string;
  costs?: Record<string, string | null>; waiting_opportunity_cost?: string; net_cash_return?: string; net_return?: string;
  minimum_initial_cash_required?: string; cash_available_for_need_by_deadline?: string; formulas?: Record<string, string>;
  cash_events?: { date: string; amount: string; kind: string }[] };
export type CalculationResult = { run_id: number; saved_at: string; entered_by: number; as_of: string; harvest_id: number; requires_recalculation: boolean;
  context: { harvest: Harvest; farm: Farm }; options: CalculationOption[]; ranked_snapshot_ids: number[]; calculation_digest: string;
  calculator_version: string; forecast_run_id: number | null; request: CalculationRequest; limitations: string[]; explanation: string };
export type CalculationHistory = { items: { run_id: number; saved_at: string; as_of: string; feasible_options: number }[]; has_more: boolean; next_before_id: number | null };
export type InputSnapshot = { id: number; requires_revalidation: boolean; validation: { input_complete: boolean; input_gaps: Record<string, string> } };
