"""Offline ANN/SVR/ELM comparison; no future forecast or publication writes.

Adapts model families from IEEE Access 2020, not its learned model selector.
Consumes only a completed, independently verified coverage preparation artifact.
"""
import argparse
from collections import Counter, defaultdict
from datetime import date
import importlib.metadata
import json
import math
from pathlib import Path
import platform
from statistics import mean
import warnings

from audit_forecast_coverage import ROOT, engine, write_csv
from prepare_forecast_research import SERIES_FIELDS, sha256
from verify_forecast_coverage import read, verify_coverage
from verify_karnataka import require

MODELS = ('last_price', 'seasonal', 'ann', 'svr', 'elm')


def validate_config(config):
    require(config['horizon_months'] == 1, 'Only one-month horizon is supported')
    require(config['lags'] == [1, 2, 3, 12], 'Version 1 fixes lags before comparison')
    require(config['validation_months'] == engine.POLICY['selection_months'] == 12 and
            config['test_months'] == engine.POLICY['test_months'] == 12, 'Preserve 12-month windows')
    require(type(config['seed']) is int and 0 <= config['seed'] < 2**32, 'An explicit 32-bit seed is required')
    require(config['elm']['activation'] == 'tanh' and
            config['elm']['weight_distribution'] == 'uniform[-1,1]', 'Unsupported ELM feature map')
    for model in ('ann','elm'):
        require(config[model]['hidden_units'] and all(type(n) is int and 1 <= n <= 50
                for n in config[model]['hidden_units']), 'Hidden-unit grid must be bounded 1..50')
    require(config['svr']['C'] and all(0 < c <= 1000 for c in config['svr']['C']), 'Invalid SVR grid')
    require(config['ann']['alpha'] >= 0 and config['ann']['max_iter'] > 0 and
            config['ann']['max_fun'] > 0 and config['ann']['tol'] > 0, 'Invalid ANN controls')
    require(config['svr']['gamma'] == 'scale' and config['svr']['epsilon'] > 0 and
            config['svr']['tol'] > 0 and config['svr']['max_iter'] > 0, 'Invalid SVR controls')
    require(0 < config['elm']['pinv_rcond'] < 1, 'Invalid pseudoinverse tolerance')


def configurations(model, config):
    if model in ('last_price','seasonal'):
        return [{}]
    if model in ('ann','elm'):
        return [dict(hidden_units=n) for n in config[model]['hidden_units']]
    return [dict(C=c) for c in config['svr']['C']]


def supervised(history, lags):
    targets = [m for m in sorted(history) if all(m-lag in history for lag in lags)]
    return targets, [[history[m-lag] for lag in lags] for m in targets], [history[m] for m in targets]


def fold_reason(months, target, config):
    if target not in months:
        return 'missing_actual_target'
    history = {m:v for m,v in months.items() if m < target}
    if not history:
        return 'no_prior_history'
    if not engine.training_ok([history.get(m) for m in range(min(history),target)]):
        return 'history_gate_at_origin'
    if any(target-lag not in history for lag in config['lags']):
        return 'missing_calendar_lag'
    if not supervised(history,config['lags'])[0]:
        return 'no_supervised_training_rows'
    return None


def forecast_one(months, target, model, params, config):
    """Historical one-step prediction. All fitting inputs stop before target."""
    history = {m:v for m,v in months.items() if m < target}
    train_dates, X, y = supervised(history, config['lags'])
    require(all(m < target for m in train_dates), 'Training target leakage')
    diagnostics = dict(training_rows=len(train_dates),training_last_month=engine.month_date(max(history)).isoformat(),
                       training_target_months=[engine.month_date(m).isoformat() for m in train_dates])
    if model in ('last_price','seasonal'):
        return history[target-(1 if model=='last_price' else 12)], diagnostics
    # Numerical dependencies are lazy: no fitting/imports needed for empty input.
    import numpy as np
    from sklearn.preprocessing import StandardScaler
    from sklearn.exceptions import ConvergenceWarning
    from threadpoolctl import threadpool_limits
    train = np.asarray(X,dtype=float)
    target_x = np.asarray([[history[target-lag] for lag in config['lags']]],dtype=float)
    scaler = StandardScaler().fit(train)
    scaled_x = scaler.transform(train)
    test_x = scaler.transform(target_x)
    values = np.asarray(y,dtype=float)
    center, scale = float(values.mean()), float(values.std()) or 1.0
    scaled_y = (values-center)/scale
    diagnostics.update(x_mean=scaler.mean_.tolist(),x_scale=scaler.scale_.tolist(),y_mean=center,y_scale=scale)
    with threadpool_limits(limits=1), warnings.catch_warnings(record=True) as observed:
        warnings.simplefilter('always')
        if model == 'ann':
            from sklearn.neural_network import MLPRegressor
            controls=config['ann']
            estimator=MLPRegressor(hidden_layer_sizes=(params['hidden_units'],),activation='tanh',
                solver='lbfgs',alpha=controls['alpha'],max_iter=controls['max_iter'],
                max_fun=controls['max_fun'],tol=controls['tol'],random_state=config['seed'],
                shuffle=False,early_stopping=False)
            estimator.fit(scaled_x,scaled_y)
            value=float(estimator.predict(test_x)[0])
        elif model == 'svr':
            from sklearn.svm import SVR
            controls=config['svr']
            estimator=SVR(kernel='rbf',C=params['C'],gamma=controls['gamma'],epsilon=controls['epsilon'],
                          tol=controls['tol'],max_iter=controls['max_iter'])
            estimator.fit(scaled_x,scaled_y)
            value=float(estimator.predict(test_x)[0])
        elif model == 'elm':
            random=np.random.default_rng(config['seed'])
            weights=random.uniform(-1,1,(len(config['lags']),params['hidden_units']))
            bias=random.uniform(-1,1,params['hidden_units'])
            hidden=np.tanh(scaled_x @ weights + bias)
            output_weights=np.linalg.pinv(hidden,rcond=config['elm']['pinv_rcond']) @ scaled_y
            value=float((np.tanh(test_x @ weights + bias) @ output_weights)[0])
        else:
            raise ValueError('Unknown model')
        if any(issubclass(w.category,ConvergenceWarning) for w in observed):
            raise ValueError('model_did_not_converge')
        diagnostics['warnings']=[str(w.message) for w in observed]
    value=value*scale+center
    require(math.isfinite(value), 'Nonfinite prediction')
    return value, diagnostics


def metrics(rows):
    if not rows:
        return dict(n=0,mae=None,mape_percent=None,mape_n=0)
    require(all(r['actual'] > 0 for r in rows), 'MAPE requires positive actual prices')
    return dict(n=len(rows),mae=mean(abs(r['prediction']-r['actual']) for r in rows),
        mape_percent=100*mean(abs(r['prediction']-r['actual'])/r['actual'] for r in rows),mape_n=len(rows))


def predict_targets(months, targets, model, params, config):
    rows=[]
    for target in targets:
        try:
            prediction, diagnostics=forecast_one(months,target,model,params,config)
        except (ValueError,ArithmeticError) as exc:
            raise ValueError(f'{engine.month_date(target).isoformat()}: {exc}') from exc
        require(math.isfinite(prediction),'Nonfinite prediction')
        rows.append(dict(target_month=engine.month_date(target).isoformat(),actual=months[target],
                         prediction=prediction,diagnostics=diagnostics))
    return rows


def compare_series(months, config):
    """Tune on validation; freeze choices before inspecting holdout results."""
    end=max(months)
    test_start=end-config['test_months']+1
    validation_start=test_start-config['validation_months']
    skipped=[]
    windows={}
    for phase,first,last in (('validation',validation_start,test_start-1),('test',test_start,end)):
        targets=[]
        for target in range(first,last+1):
            reason=fold_reason(months,target,config)
            if reason:
                skipped.append(dict(phase=phase,target_month=engine.month_date(target).isoformat(),reason=reason))
            else:
                targets.append(target)
        windows[phase]=targets
    result=dict(status='not_evaluated',validation_winner=None,
        splits=dict(initial_train_end=engine.month_date(validation_start-1).isoformat(),
            validation_start=engine.month_date(validation_start).isoformat(),
            validation_end=engine.month_date(test_start-1).isoformat(),
            test_start=engine.month_date(test_start).isoformat(),test_end=engine.month_date(end).isoformat()),
        common_targets={phase:[engine.month_date(m).isoformat() for m in dates] for phase,dates in windows.items()},
        skipped_targets=skipped,tuning=[],models={},publication_status='withheld_research_only_no_interval_evaluation')
    if any(len(dates)<engine.POLICY['min_scored_months'] for dates in windows.values()):
        result['status']='insufficient_common_targets'
        return result
    # Do not use test predictions/metrics to choose parameters or candidate family.
    for model in MODELS:
        successful=[]
        for params in configurations(model,config):
            trial=dict(model=model,parameters=params)
            try:
                rows=predict_targets(months,windows['validation'],model,params,config)
                trial.update(status='completed',metrics=metrics(rows),predictions=rows)
                successful.append(trial)
            except (ValueError,ArithmeticError) as exc:
                trial.update(status='failed',reason=str(exc),metrics=metrics([]))
            result['tuning'].append(trial)
        if not successful:
            result['status']='model_unavailable_on_validation'
            return result
        selected=min(successful,key=lambda t:t['metrics']['mae'])  # Grid order breaks ties.
        result['models'][model]=dict(parameters=selected['parameters'],validation=selected['metrics'],
                                    validation_predictions=selected['predictions'])
    result['validation_winner']=min(MODELS,key=lambda m:result['models'][m]['validation']['mae'])
    # Fixed calendar target set shared by all five models. A failed model fold
    # aborts the series holdout comparison rather than silently changing targets.
    for model in MODELS:
        selected=result['models'][model]
        try:
            rows=predict_targets(months,windows['test'],model,selected['parameters'],config)
            selected.update(test=metrics(rows),test_predictions=rows)
        except (ValueError,ArithmeticError) as exc:
            result.update(status='model_unavailable_on_test',test_failure=dict(model=model,reason=str(exc)))
            for partial in result['models'].values():
                partial.pop('test',None)
                partial.pop('test_predictions',None)
            return result
    result['status']='evaluated_research_only'
    return result


def load_eligible(coverage):
    groups=defaultdict(dict)
    as_of=date.fromisoformat(json.loads((coverage/'report.json').read_text(encoding='utf-8'))['as_of'])
    for row in read(coverage/'eligible_research_series.csv'):
        require(row['series_eligible']=='True','Noneligible series supplied')
        require(row['grade_key'] and row['variety_key'] and row['price_unit'],'Unknown training identity')
        day=date.fromisoformat(row['month'])
        require(day.day==1 and engine.month_number(day)<engine.month_number(as_of),'Incomplete or invalid target month')
        value=float(row['modal_price'])
        require(math.isfinite(value) and value>0,'Invalid training price')
        month=engine.month_number(day)
        require(month not in groups[row['series_id']],'Duplicate training target')
        groups[row['series_id']][month]=value
    for months in groups.values():
        require(engine.training_ok([months.get(m) for m in range(min(months),max(months)+1)]),
                'Prepared series no longer meets history policy')
    return groups


def run(coverage, verification, output, config_path):
    coverage,verification,output,config_path=map(lambda p:Path(p).resolve(),(coverage,verification,output,config_path))
    require(not output.exists(),'Choose a NEW experiment output directory')
    config=json.loads(config_path.read_text(encoding='utf-8'))
    validate_config(config)
    proof=json.loads(verification.read_text(encoding='utf-8'))
    require(proof['verified'] is True and proof['report_sha256']==sha256(coverage/'report.json'),
            'Independent preparation verification does not match')
    verified=verify_coverage(coverage)
    input_files=[coverage/'report.json',verification,config_path,Path(__file__).resolve(),
                 ROOT/'Backend/app/forecast_engine.py',ROOT/'scripts/verify_forecast_coverage.py',
                 ROOT/'scripts/audit_forecast_coverage.py',ROOT/'scripts/prepare_forecast_research.py',
                 ROOT/'ForecastingScope/PAPER_REVIEW.txt',ROOT/'scripts/forecast_experiment_requirements.txt',
                 ROOT/'ForecastingScope/ONE_MONTH_EXPERIMENT.txt']
    prep=json.loads((coverage/'report.json').read_text(encoding='utf-8'))
    require(prep['policy']==engine.POLICY,'Publication policy changed; regenerate preparation before experiment')
    input_files += [coverage/name for name in prep['output_hashes']]
    hashes={str(p):sha256(p) for p in input_files}
    groups=load_eligible(coverage)
    matrix={r['series_id']:r for r in read(coverage/'coverage_matrix.csv')}
    output.mkdir(parents=True,exist_ok=False)
    results=[]
    exclusions=[]
    for sid,row in matrix.items():
        if sid not in groups:
            exclusions.append(dict(series_id=sid,source_id=row['source_id'],commodity_id=row['commodity_id'],
                                   status='data_ineligible',reasons=json.loads(row['eligibility_flags'])))
    metric_rows=[]
    prediction_rows=[]
    for sid,months in sorted(groups.items()):
        result=compare_series(months,config)
        result.update(series_id=sid,series={f:matrix[sid][f] for f in SERIES_FIELDS})
        results.append(result)
        if result['status']!='evaluated_research_only':
            exclusions.append(dict(series_id=sid,source_id=matrix[sid]['source_id'],
                commodity_id=matrix[sid]['commodity_id'],status=result['status'],reasons=result['skipped_targets']))
        for model,record in result['models'].items():
            for phase in ('validation','test'):
                if phase not in record:
                    continue
                metric_rows.append(dict(series_id=sid,**result['series'],model=model,phase=phase,
                    **record[phase],selected_by_validation=model==result['validation_winner']))
                for row in record[phase+'_predictions']:
                    prediction_rows.append(dict(series_id=sid,model=model,phase=phase,parameters=record['parameters'],**row))
    write_csv(output/'metrics.csv',['series_id',*SERIES_FIELDS,'model','phase','n','mae','mape_percent','mape_n','selected_by_validation'],metric_rows)
    write_csv(output/'historical_predictions.csv',['series_id','model','phase','parameters','target_month','actual','prediction','diagnostics'],prediction_rows)
    write_csv(output/'exclusions.csv',['series_id','source_id','commodity_id','status','reasons'],exclusions)
    (output/'series_results.json').write_text(json.dumps(results,indent=2,allow_nan=False)+'\n',encoding='utf-8')
    (output/'configuration.json').write_text(json.dumps(config,indent=2)+'\n',encoding='utf-8')
    for path,digest in hashes.items():
        require(sha256(Path(path))==digest,'Experiment input changed: '+path)
    comparable=sum(r['status']=='evaluated_research_only' for r in results)
    report=dict(completed=True,status='completed_no_eligible_series' if not groups else
        ('completed_with_comparisons' if comparable else 'completed_no_comparable_series'),
        adaptation=True,paper_doi='10.1109/ACCESS.2020.2971591',learned_selector=False,
        eligible_series=len(groups),compared_series=comparable,excluded_series=len(exclusions),
        historical_predictions=len(prediction_rows),model_summaries=[dict(model=m,compared_series=comparable)
            for m in MODELS],publication_status='withheld_research_only',future_forecasts=0,intervals=0,
        data_verification=verified,policy=engine.POLICY,
        environment=dict(python=platform.python_version(),platform=platform.platform(),
            packages={p:importlib.metadata.version(p) for p in ('numpy','scikit-learn','scipy','threadpoolctl')}),
        input_hashes=hashes,output_hashes={p.name:sha256(p) for p in output.iterdir()},
        limitations=['No fitted models or empirical crop metrics when eligible_series is zero.',
            'Retrospective reporting-date data; historical publication-time vintages unavailable.',
            'Initial data snapshot/series eligibility is retrospective; each scored origin independently rechecks prior history.',
            'Previous tests use labelled synthetic fixtures; they are not Karnataka observations.',
            'Validation family selection, grids, lag inputs, scalers and ELM random map are project adaptations, not paper reproduction.',
            'No publication gates changed or evaluated for these new model families; no database/API/interval/future forecast output.'])
    (output/'report.json').write_text(json.dumps(report,indent=2,allow_nan=False)+'\n',encoding='utf-8')
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--coverage',type=Path,required=True)
    parser.add_argument('--verification',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--config',type=Path,default=ROOT/'ForecastingScope/ONE_MONTH_EXPERIMENT.json')
    args=parser.parse_args()
    result=run(args.coverage,args.verification,args.output,args.config)
    print(json.dumps({k:result[k] for k in ('status','eligible_series','compared_series','future_forecasts','intervals')}))
