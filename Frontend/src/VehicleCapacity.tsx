import { useEffect, useRef, useState } from 'react';
import { loadCapacityQtl, tripsForLoad } from './transportCapacity';

export default function VehicleCapacity({ initialCapacity = '', quantityQtl }: {
  initialCapacity?: string; quantityQtl: number;
}) {
  const [method, setMethod] = useState<'weight' | 'bags' | 'later'>(Number(initialCapacity) > 0 ? 'weight' : 'later');
  const [weight, setWeight] = useState(Number(initialCapacity) > 0 ? initialCapacity : '');
  const [unit, setUnit] = useState<'qtl' | 'kg'>('qtl');
  const [bags, setBags] = useState('');
  const [bagWeight, setBagWeight] = useState('');
  const capacity = method === 'later' ? '0' : loadCapacityQtl(method === 'bags' ? bags : weight, method === 'bags' ? 'bags' : unit, bagWeight);
  const trips = capacity ? tripsForLoad(quantityQtl, capacity) : null;
  const loadInput = useRef<HTMLInputElement>(null);
  useEffect(() => {
    loadInput.current?.setCustomValidity(capacity ? '' : 'Enter a valid load below 10 billion quintals. For bags, enter a whole bag count and a positive weight per bag.');
  }, [capacity, method]);

  return <div className="vehicle-capacity">
    <h3>How much can you carry per trip?</h3>
    <p className="field-help">For your own or a locally hired vehicle, use the load confirmed by its owner. You can add this later if transport is not arranged yet.</p>
    <label htmlFor="capacity-method">How would you like to enter capacity?</label>
    <select id="capacity-method" value={method} onChange={event => setMethod(event.target.value as typeof method)}>
      <option value="later">Arrange transport later / capacity unknown</option>
      <option value="weight">I know the load weight</option>
      <option value="bags">I know how many bags fit per trip</option>
    </select>
    {method === 'weight' && <div className="field-row">
      <div><label htmlFor="vehicle-load">Load per trip</label><input ref={loadInput} id="vehicle-load" type="number" min={unit === 'kg' ? '0.0001' : '0.000001'} max={unit === 'kg' ? '999999999999' : '9999999999.999999'} step="0.000001" required value={weight} onChange={event => setWeight(event.target.value)} aria-describedby="capacity-help" /></div>
      <div><label htmlFor="vehicle-unit">Load unit</label><select id="vehicle-unit" value={unit} onChange={event => {
        const next = event.target.value as typeof unit;
        if (weight && Number.isFinite(Number(weight))) setWeight(String(Number((Number(weight) * (next === 'kg' ? 100 : 0.01)).toFixed(6))));
        setUnit(next);
      }}><option value="qtl">Quintals</option><option value="kg">Kilograms</option></select></div>
    </div>}
    {method === 'bags' && <div className="field-row">
      <div><label htmlFor="vehicle-bags">Bags per trip</label><input ref={loadInput} id="vehicle-bags" type="number" min="1" max="1000000" step="1" required value={bags} onChange={event => setBags(event.target.value)} /></div>
      <div><label htmlFor="vehicle-bag-weight">Weight of each bag (kg)</label><input id="vehicle-bag-weight" type="number" min="0.0001" max="1000000" step="0.000001" required value={bagWeight} onChange={event => setBagWeight(event.target.value)} /></div>
    </div>}
    <input type="hidden" name="vehicle" value={capacity} />
    <p id="capacity-help" className="field-help">1 quintal = 100 kg. Use the permitted load the vehicle can carry on your route. For straw, also check how much fits by volume.</p>
    <p className="quantity-conversion" role="status" aria-live="polite">{method === 'later'
      ? 'Capacity unknown. You can save this harvest and arrange transport later.'
      : capacity ? `${Number(capacity)} quintals per trip.${trips !== null ? ` Estimated trips for this harvest: ${trips}.` : ' Enter your harvest quantity to estimate trips.'}`
      : 'Enter a valid load to calculate capacity.'}</p>
    {method !== 'later' && <p className="field-help">This estimate uses the capacity you entered. Confirm vehicle availability and cost with the owner.</p>}
  </div>;
}
