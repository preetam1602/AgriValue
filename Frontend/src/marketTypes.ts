export type Page<T> = { items: T[]; limit: number; offset: number; has_more: boolean; next_cursor?: string | null; page_cursor?: string; pagination?: 'cursor' | 'offset' };
export type MarketDirectory = Page<DirectoryEntry> & { radius_km?: number; total_markets?: number; markets_with_coordinates?: number; markets_without_coordinates?: number };
export type DirectoryEntry = { distance_km?: number | null; id: string; names: string[]; source_id?: string; districts?: string[]; quality_flags: string[]; first_reporting_date: string; latest_reporting_date: string };
export type MarketFilters = { market_id?: string; crop_id?: string; variety_id?: string; grade?: string; unit?: string; origin?: string; start_date?: string; end_date?: string; reporting_date?: string; limit?: number; offset?: number; pagination?: 'cursor' | 'offset'; cursor?: string };
export type Price = {
  observation_id: string; source_id: string; market_id: string; crop_id: string; variety_id: string;
  market_name: string | null; district: string | null; crop_name: string | null; variety_name: string | null;
  grade: string; origin: string; unit: string | null; reporting_date: string | null;
  min_price: string | null; max_price: string | null; modal_price: string | null;
  quality_flags: string[]; source_verified: boolean; comparison_eligible: boolean;
  provenance: Record<string, unknown>[];
};
export type Prices = Page<Price> & { as_of: string; stale_after_days: number; excluded?: Price[]; reporting_dates_differ?: boolean };
export type Series = { market_id: string; crop_id: string; variety_id: string; grade: string; unit: string; source_id: string; origin?: string };
export type Forecast = { series: Series; generated_at: string; model_version: string; data_through: string; target_month: string; horizon_months: number; point_price: string; lower: string; upper: string; nominal_coverage: number };
export type Forecasts = Page<Forecast> & { status: 'not_evaluated' | 'reevaluation_required' | 'available' | 'withheld' };
export type Evaluation = { series: Series; eligibility: { eligible: boolean; flags: string[] }; horizons: { horizon_months: number; supported: boolean; flags: string[] }[] };
export type Evaluations = Page<Evaluation> & { status?: 'not_evaluated'; generated_at?: string };
