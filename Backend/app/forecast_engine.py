"""Deterministic monthly forecasting; no random splits or filled target prices."""
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
import hashlib
import json
import math
from statistics import mean, median
from pathlib import Path

VERSION = 'monthly-v1'
ENGINE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
MODELS = {'last_price': 'last-price-v1', 'seasonal': 'same-month-last-year-v1',
          'ses': 'ses-alpha-0.3-v1', 'holt_winters': 'additive-hw-0.3-0.1-0.1-v1'}
POLICY = dict(min_train_months=36, max_missing_fraction=0.20, test_months=12,
              selection_months=12, min_scored_months=9, min_calibration_errors=20,
              nominal_coverage=0.80, min_coverage=0.70, max_relative_width=0.75,
              max_wape=0.25, challenger_improvement=0.05, min_days_per_month=5)


def month_number(day):
    return day.year * 12 + day.month - 1


def month_date(number):
    return date(number // 12, number % 12 + 1, 1)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     default=str).encode()).hexdigest()


def identity(row):
    return {key: row.get(key) for key in
            ('source_id', 'market_id', 'crop_id', 'variety_id', 'grade', 'origin', 'unit')}


class MonthlySeries:
    """Aggregate only verified compatible daily modal prices; no arrival weighting."""
    def __init__(self, series, today):
        self.series, self.today = series, today
        self.days = defaultdict(list)
        self.excluded = Counter()
        self.rows = 0
        self.fingerprints = []
        self.reported_months = set()
        self.quality_flags = Counter()

    def add(self, row):
        self.rows += 1
        self.fingerprints.append(row['observation_id'])
        day = date.fromisoformat(row['reporting_date']) if row.get('reporting_date') else None
        self.quality_flags.update(row.get('quality_flags', []))
        if day is not None:
            self.reported_months.add(month_number(day))
        if day is None:
            self.excluded['missing_reporting_date'] += 1
        elif month_number(day) >= month_number(self.today):
            self.excluded['incomplete_or_future_month'] += 1
        elif not row.get('comparison_eligible'):
            self.excluded['ineligible_source_record'] += 1
        else:
            self.days[day].append(Decimal(row['modal_price']))

    def finish(self):
        grouped = defaultdict(list)
        for day, values in self.days.items():
            # Multiple surviving versions on one reporting day are ambiguous even
            # if equal. Never average a conflicting day into a training target.
            if len(values) != 1:
                self.excluded['ambiguous_day'] += len(values)
            else:
                grouped[month_number(day)].append(values[0])
        months = {m: median(values) for m, values in grouped.items()
                  if len(values) >= POLICY['min_days_per_month']}
        flags = []
        if not self.series['grade']:
            flags.append('unknown_grade')
        if not self.series['unit']:
            flags.append('unknown_unit')
        if not self.series['variety_id']:
            flags.append('unknown_variety')
        numbers = sorted(months)
        start, end = (numbers[0], numbers[-1]) if numbers else (None, None)
        span = end - start + 1 if numbers else 0
        missing = 1 - len(months) / span if span else 1.0
        if span < POLICY['min_train_months']:
            flags.append('insufficient_monthly_history')
        if missing > POLICY['max_missing_fraction'] + 1e-12:
            flags.append('too_many_missing_months')
        eligibility = dict(eligible=not flags, flags=flags, source_records=self.rows,
            excluded_records=dict(self.excluded), monthly_observations=len(months), calendar_months=span,
            reported_months=len(self.reported_months), source_quality_flags=dict(self.quality_flags),
            missing_fraction=missing, first_month=month_date(start).isoformat() if numbers else None,
            last_month=month_date(end).isoformat() if numbers else None,
            stale=end != month_number(self.today) - 1,
            thin_months=sum(len(v) < POLICY['min_days_per_month'] for v in grouped.values()),
            input_fingerprint=digest(sorted(self.fingerprints)),
            aggregation='median of verified daily modal prices; at least five reporting days per month')
        return months, eligibility


def training_ok(values):
    return len(values) >= POLICY['min_train_months'] and (
        sum(v is None for v in values) / len(values) <= POLICY['max_missing_fraction'] + 1e-12)


def predict(values, horizon, model):
    """values are consecutive calendar months; None advances time without an update."""
    observed = [float(v) for v in values if v is not None]
    if not observed or values[-1] is None:
        return None
    if model == 'last_price':
        return observed[-1]
    if model == 'seasonal':
        reference = len(values) + horizon - 1 - 12
        return float(values[reference]) if reference >= 0 and values[reference] is not None else None
    if model == 'ses':
        level = observed[0]
        for value in values[1:]:
            if value is not None:
                level = 0.3 * float(value) + 0.7 * level
        return level
    if model != 'holt_winters':
        raise ValueError('Unknown model')
    # Initialization uses only the first 24 training months. Season effects are
    # fixed calendar positions, never learned from future validation/test targets.
    initial = values[:24]
    first = [float(v) for v in initial[:12] if v is not None]
    second = [float(v) for v in initial[12:] if v is not None]
    if not first or not second:
        return None
    center = mean(float(v) for v in initial if v is not None)
    trend = (mean(second) - mean(first)) / 12
    season = []
    for position in range(12):
        seen = [float(initial[i]) - trend * (i - 11.5)
                for i in (position, position + 12) if initial[i] is not None]
        if not seen:
            return None
        season.append(mean(seen) - center)
    seasonal_center = mean(season)
    season = [value - seasonal_center for value in season]
    level = center + trend * 11.5
    for index, value in enumerate(values[24:], 24):
        old = level
        if value is None:
            level += trend
            continue
        value = float(value)
        level = 0.3 * (value - season[index % 12]) + 0.7 * (level + trend)
        trend = 0.1 * (level - old) + 0.9 * trend
        season[index % 12] = 0.1 * (value - level) + 0.9 * season[index % 12]
    return level + horizon * trend + season[(len(values) + horizon - 1) % 12]


def interval(prediction, residuals):
    if len(residuals) < POLICY['min_calibration_errors']:
        return None
    ordered = sorted(abs(error) for error in residuals)
    # Finite-sample absolute-error quantile. Temporal dependence means this is
    # an empirically assessed 80% interval, not a distribution-free guarantee.
    rank = min(len(ordered), math.ceil((len(ordered) + 1) * POLICY['nominal_coverage']))
    radius = ordered[rank - 1]
    return prediction - radius, prediction + radius


def metrics(rows):
    if not rows:
        return dict(n=0, mae=None, rmse=None, wape=None, interval_n=0,
                    coverage=None, mean_width=None, relative_width=None, interval_score=None)
    errors = [r['actual'] - r['prediction'] for r in rows]
    bounded = [r for r in rows if r['interval'] is not None]
    scores = []
    for row in bounded:
        lo, hi = row['interval']
        actual = row['actual']
        penalty = 2 / (1 - POLICY['nominal_coverage'])
        scores.append(hi - lo + penalty * max(lo - actual, 0) + penalty * max(actual - hi, 0))
    return dict(n=len(rows), mae=mean(abs(e) for e in errors), rmse=math.sqrt(mean(e * e for e in errors)),
        wape=sum(abs(e) for e in errors) / sum(abs(r['actual']) for r in rows), interval_n=len(bounded),
        coverage=mean(lo <= r['actual'] <= hi for r in bounded for lo, hi in [r['interval']]) if bounded else None,
        mean_width=mean(r['interval'][1] - r['interval'][0] for r in bounded) if bounded else None,
        relative_width=mean((r['interval'][1] - r['interval'][0]) / r['actual'] for r in bounded) if bounded else None,
        interval_score=mean(scores) if scores else None)


def evaluate_months(months, eligibility, horizons=range(1, 7)):
    if not eligibility['eligible']:
        return [], []
    start, end = min(months), max(months)
    values = [months.get(m) for m in range(start, end + 1)]
    results, forecasts = [], []
    for horizon in horizons:
        if horizon not in range(1, 7):
            raise ValueError('Horizon must be 1..6 months')
        traces = {model: [] for model in MODELS}
        # Every fold predicts an observed target from training ending h months
        # earlier. Scores compare identical target dates across all four models.
        for target in range(POLICY['min_train_months'] + horizon - 1, len(values)):
            origin = target - horizon
            train = values[:origin + 1]
            if values[target] is None or not training_ok(train):
                continue
            predictions = {model: predict(train, horizon, model) for model in MODELS}
            if any(p is None or not math.isfinite(p) for p in predictions.values()):
                continue
            for model, prediction in predictions.items():
                matured = [r['actual'] - r['prediction'] for r in traces[model] if r['target_index'] <= origin]
                bounds = interval(prediction, matured)
                traces[model].append(dict(origin_month=month_date(start + origin).isoformat(),
                    target_month=month_date(start + target).isoformat(), target_index=target,
                    prediction=prediction, actual=float(values[target]), interval=bounds,
                    calibration_n=len(matured), calibration_last_target=max(
                        (r['target_month'] for r in traces[model] if r['target_index'] <= origin), default=None)))
        # Selection precedes an untouched final 12-calendar-month test period.
        test_start, selection_start = end - 11, end - 23
        summaries = {}
        for model, rows in traces.items():
            selection = [r for r in rows if selection_start <= month_number(date.fromisoformat(r['target_month'])) < test_start]
            test = [r for r in rows if month_number(date.fromisoformat(r['target_month'])) >= test_start]
            summaries[model] = dict(version=MODELS[model], selection=metrics(selection), test=metrics(test),
                                    backtest=test)
        baseline = min(('last_price', 'seasonal'), key=lambda m: summaries[m]['selection']['mae']
                       if summaries[m]['selection']['mae'] is not None else math.inf)
        champion = min(MODELS, key=lambda m: summaries[m]['selection']['mae']
                       if summaries[m]['selection']['mae'] is not None else math.inf)
        base_selection = summaries[baseline]['selection']['mae']
        if champion not in ('last_price', 'seasonal') and (base_selection is None or
                summaries[champion]['selection']['mae'] > base_selection * (1 - POLICY['challenger_improvement'])):
            champion = baseline
        selection, test = summaries[champion]['selection'], summaries[champion]['test']
        flags = []
        if selection['n'] < POLICY['min_scored_months'] or test['n'] < POLICY['min_scored_months']:
            flags.append('insufficient_backtest_targets')
        if test['interval_n'] < POLICY['min_scored_months']:
            flags.append('insufficient_interval_calibration')
        if test['wape'] is None or test['wape'] > POLICY['max_wape']:
            flags.append('point_error_too_high')
        if test['coverage'] is None or test['coverage'] < POLICY['min_coverage']:
            flags.append('interval_undercoverage')
        if test['relative_width'] is None or test['relative_width'] > POLICY['max_relative_width']:
            flags.append('interval_too_wide')
        base_test = summaries[baseline]['test']
        if champion not in ('last_price', 'seasonal') and (base_test['mae'] is None or
                test['mae'] > base_test['mae'] * (1 - POLICY['challenger_improvement']) or base_test['interval_score'] is None or
                test['interval_score'] is None or test['interval_score'] > base_test['interval_score']):
            flags.append('challenger_did_not_beat_baseline')
        if champion in ('last_price', 'seasonal'):
            other = 'seasonal' if champion == 'last_price' else 'last_price'
            other_mae = summaries[other]['test']['mae']
            if other_mae is not None and test['mae'] is not None and test['mae'] > other_mae * 1.05:
                flags.append('baseline_failed_holdout')
        if eligibility['stale']:
            flags.append('stale_latest_month')
        prediction = predict(values, horizon, champion)
        bounds = interval(prediction, [r['actual'] - r['prediction'] for r in traces[champion]]) if prediction is not None else None
        if (prediction is None or bounds is None or not all(math.isfinite(x) and x > 0 for x in (prediction, *bounds))
                or not bounds[0] <= prediction <= bounds[1]
                or any(abs(x) >= 10 ** 16 for x in (prediction, *bounds))):
            flags.append('invalid_final_forecast')
        elif (bounds[1] - bounds[0]) / prediction > POLICY['max_relative_width']:
            flags.append('final_interval_too_wide')
        result = dict(horizon_months=horizon, selected_model=champion, model_version=MODELS[champion],
            baseline=baseline, supported=not flags, flags=flags, models=summaries,
            selection_start=month_date(selection_start).isoformat(), test_start=month_date(test_start).isoformat(),
            test_end=month_date(end).isoformat())
        results.append(result)
        if not flags:
            forecasts.append(dict(horizon_months=horizon, target_month=month_date(end + horizon).isoformat(),
                model=champion, model_version=MODELS[champion], point_price=str(Decimal(str(prediction)).quantize(Decimal('.00000001'))),
                lower=str(Decimal(str(bounds[0])).quantize(Decimal('.00000001'))),
                upper=str(Decimal(str(bounds[1])).quantize(Decimal('.00000001'))), nominal_coverage=0.8))
    return results, forecasts
