"""Synthetic fixtures only: never report these scores as crop research results."""
from copy import deepcopy
from datetime import date
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import experiment_one_month as experiment


class OneMonthTests(unittest.TestCase):
    def setUp(self):
        self.config=json.loads((experiment.ROOT/'ForecastingScope/ONE_MONTH_EXPERIMENT.json').read_text())
        # Small fixed grids test mechanics, not the actual experiment settings.
        self.config['ann']['hidden_units']=[3]
        self.config['elm']['hidden_units']=[3]
        self.config['svr']['C']=[1]
        start=experiment.engine.month_number(date(2019,1,1))
        self.values={start+i:100.0 for i in range(84)}

    def test_common_targets_and_calendar_lags_leave_gaps_unfilled(self):
        target=max(self.values)
        values=dict(self.values)
        del values[target-2]
        self.assertEqual(experiment.fold_reason(values,target,self.config),'missing_calendar_lag')
        _,x,_=experiment.supervised(values,self.config['lags'])
        self.assertLess(len(x),len(values)-12)
        self.assertNotIn(target-2,values)

    def test_scaling_and_training_exclude_target_and_future_prices(self):
        target=max(self.values)-3
        a=dict(self.values)
        b={m:(1e9 if m>=target else v) for m,v in self.values.items()}
        for model in ('ann','svr','elm'):
            params=experiment.configurations(model,self.config)[0]
            one,diagnostics=experiment.forecast_one(a,target,model,params,self.config)
            two,other=experiment.forecast_one(b,target,model,params,self.config)
            self.assertAlmostEqual(one,two,places=10)
            self.assertEqual(diagnostics,other)
            self.assertEqual(diagnostics['y_mean'],100)
            self.assertTrue(all(date.fromisoformat(m)<experiment.engine.month_date(target)
                                for m in diagnostics['training_target_months']))

    def test_all_five_models_compare_identical_targets_and_freeze_validation_choice(self):
        result=experiment.compare_series(self.values,self.config)
        self.assertEqual(result['status'],'evaluated_research_only')
        self.assertEqual(result['validation_winner'],'last_price')
        for model in experiment.MODELS:
            for phase in ('validation','test'):
                self.assertEqual(result['models'][model][phase]['n'],12)
                self.assertEqual(result['models'][model][phase]['mape_n'],12)
                self.assertEqual([r['target_month'] for r in result['models'][model][phase+'_predictions']],
                                 result['common_targets'][phase])
        self.assertEqual(result['publication_status'],'withheld_research_only_no_interval_evaluation')

    def test_test_outcomes_cannot_change_tuning_or_selected_model(self):
        # Cheap deterministic forecasting stub isolates the split/selection logic.
        def predict(values,target,model,params,config):
            return (values[target-1] if model=='last_price' else 101.0),{}
        changed=dict(self.values)
        test_start=max(changed)-11
        for m in changed:
            if m>=test_start:
                changed[m]=500.0
        with patch.object(experiment,'forecast_one',side_effect=predict):
            first=experiment.compare_series(self.values,self.config)
            second=experiment.compare_series(changed,self.config)
        self.assertEqual(first['validation_winner'],second['validation_winner'])
        self.assertEqual(first['tuning'],second['tuning'])
        self.assertNotEqual(first['models']['seasonal']['test'],second['models']['seasonal']['test'])

    def test_failed_holdout_does_not_silently_drop_different_model_targets(self):
        boundary=max(self.values)-11
        def predict(values,target,model,params,config):
            if model=='elm' and target>=boundary:
                raise ValueError('synthetic_failure')
            return 100.0,{}
        with patch.object(experiment,'forecast_one',side_effect=predict):
            result=experiment.compare_series(self.values,self.config)
        self.assertEqual(result['status'],'model_unavailable_on_test')
        self.assertTrue(all('test' not in r for r in result['models'].values()))
        self.assertEqual(result['validation_winner'],'last_price')

    def test_short_history_does_not_fit_anything(self):
        values=dict(list(self.values.items())[:36])
        with patch.object(experiment,'forecast_one',side_effect=AssertionError('must not fit')):
            result=experiment.compare_series(values,self.config)
        self.assertEqual(result['status'],'insufficient_common_targets')
        self.assertIsNone(result['validation_winner'])

    def test_metrics_are_original_unit_mae_and_percentage_mape(self):
        result=experiment.metrics([dict(actual=100,prediction=90),dict(actual=200,prediction=220)])
        self.assertEqual(result,dict(n=2,mae=15,mape_percent=10,mape_n=2))
        self.assertIsNone(experiment.metrics([])['mae'])
        with self.assertRaisesRegex(ValueError,'positive'):
            experiment.metrics([dict(actual=0,prediction=1)])

    def test_empty_artifact_records_blocker_and_never_fits_or_overwrites(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            coverage=root/'coverage';coverage.mkdir()
            (coverage/'eligible_research_series.csv').write_text('series_id\n')
            (coverage/'coverage_matrix.csv').write_text('series_id,source_id,commodity_id,eligibility_flags\ns,source,crop,"[""unknown_unit""]"\n')
            prep=dict(as_of='2026-12-03',policy=experiment.engine.POLICY,
                output_hashes={p.name:experiment.sha256(p) for p in coverage.iterdir()})
            (coverage/'report.json').write_text(json.dumps(prep))
            verification=root/'verification.json'
            verification.write_text(json.dumps(dict(verified=True,report_sha256=experiment.sha256(coverage/'report.json'))))
            config=root/'config.json';config.write_text(json.dumps(self.config))
            output=root/'experiment'
            with patch.object(experiment,'verify_coverage',return_value=dict(verified=True)), \
                 patch.object(experiment,'forecast_one',side_effect=AssertionError('must not fit')):
                report=experiment.run(coverage,verification,output,config)
            self.assertEqual(report['status'],'completed_no_eligible_series')
            self.assertEqual(report['future_forecasts'],0)
            self.assertEqual(report['intervals'],0)
            self.assertEqual(experiment.read(output/'historical_predictions.csv'),[])
            self.assertEqual(experiment.read(output/'metrics.csv'),[])
            with self.assertRaisesRegex(ValueError,'NEW'):
                experiment.run(coverage,verification,output,config)
            verification.write_text(json.dumps(dict(verified=True,report_sha256='wrong')))
            with self.assertRaisesRegex(ValueError,'does not match'):
                experiment.run(coverage,verification,root/'other',config)
            self.assertFalse((root/'other').exists())


if __name__=='__main__':
    unittest.main()
