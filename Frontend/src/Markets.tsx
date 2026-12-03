import { useEffect, useRef, useState } from 'react';
import { api, ApiError, errorMessage } from './api';
import type { MarketDirectory, Prices } from './marketTypes';

export default function Markets() {
  const [location, setLocation] = useState<{ latitude: number; longitude: number; accuracy: number } | null>(null);
  const [radius, setRadius] = useState(5);
  const [offset, setOffset] = useState(0);
  const [directory, setDirectory] = useState<MarketDirectory | null>(null);
  const [market, setMarket] = useState('');
  const [result, setResult] = useState<Prices | null>(null);
  const [priceCursors, setPriceCursors] = useState<(string | undefined)[]>([undefined]);
  const [pricePage, setPricePage] = useState(0);
  const [priceError, setPriceError] = useState('');
  const [priceStale, setPriceStale] = useState(false);
  const [error, setError] = useState('');
  const [locationError, setLocationError] = useState('');
  const [busy, setBusy] = useState(false);
  const [pricesBusy, setPricesBusy] = useState(false);
  const [locating, setLocating] = useState(false);
  const [retry, setRetry] = useState(0);
  const [quantity, setQuantity] = useState(1);
  const [costs, setCosts] = useState<Record<string, string>>({});
  const priceRequest = useRef(0);
  const locationRequest = useRef(0);

  useEffect(() => {
    let cancelled = false;
    priceRequest.current += 1;
    setBusy(true); setPricesBusy(false); setError(''); setResult(null); setDirectory(null); setMarket(''); setPriceCursors([undefined]); setPricePage(0); setPriceError(''); setPriceStale(false);
    const params = location ? { latitude: location.latitude, longitude: location.longitude, radius_km: radius } : {};
    void api.markets({ ...params, limit: 100, offset }).then(page => {
      if (!cancelled) setDirectory(page);
    }).catch(error => { if (!cancelled) setError(errorMessage(error)); })
      .finally(() => { if (!cancelled) setBusy(false); });
    return () => { cancelled = true; priceRequest.current += 1; };
  }, [location, radius, offset, retry]);
  useEffect(() => () => { locationRequest.current += 1; }, []);

  function locate() {
    if (!window.isSecureContext || !navigator.geolocation) {
      setLocationError('Current location requires HTTPS or localhost and a browser with location support. You can still browse all markets.');
      return;
    }
    const request = ++locationRequest.current;
    setLocating(true); setLocationError('');
    navigator.geolocation.getCurrentPosition(position => {
      if (request !== locationRequest.current) return;
      setLocation({ latitude: position.coords.latitude, longitude: position.coords.longitude, accuracy: position.coords.accuracy });
      setOffset(0); setLocating(false);
    }, error => {
      if (request !== locationRequest.current) return;
      setLocationError(error.code === 1 ? 'Location permission was denied. Enable location access for this site and retry, or browse all markets.'
        : error.code === 3 ? 'Finding your location timed out. Try again from an open area, or browse all markets.'
        : 'Your device could not find its location. Check device location services and retry, or browse all markets.');
      setLocating(false);
    }, { enableHighAccuracy: true, timeout: 20000, maximumAge: 60000 });
  }
  function browseAll() {
    locationRequest.current += 1;
    setLocating(false); setLocationError(''); setLocation(null); setOffset(0);
  }
  async function load(cursor?: string, targetPage = 0) {
    if (!market || pricesBusy) return;
    const request = ++priceRequest.current;
    setPricesBusy(true); setPriceError('');
    try {
      const prices = await api.marketPrices('latest', { market_id: market, limit: 100, pagination: 'cursor', cursor });
      if (request === priceRequest.current) {
        setResult(prices); setPriceStale(false); setPricePage(targetPage);
        setPriceCursors(previous => targetPage === 0 ? [prices.page_cursor]
          : [...previous.slice(0, targetPage), prices.page_cursor ?? cursor]);
      }
    } catch (error) {
      if (request === priceRequest.current) {
        setPriceError(errorMessage(error));
        if (error instanceof ApiError && ['CURSOR_STALE', 'CURSOR_INVALID'].includes(error.code)) setPriceStale(true);
      }
    } finally { if (request === priceRequest.current) setPricesBusy(false); }
  }

  return <>
    <header className="dashboard-page-heading"><div><h1>Markets near you</h1><p>Find reported markets within a straight-line distance of your current location.</p></div></header>
    <section className="dashboard-panel market-filters">
      <p className="field-help">Use your current location to search nearby markets. Location is sent to the AgriValue backend to calculate distances.</p>
      <div className="session-actions">
        <button className="button" type="button" onClick={locate} disabled={locating}>{locating ? 'Finding your location?' : location ? 'Update my current location' : 'Use my current location'}</button>
        {(location || locating || locationError) && <button className="button" type="button" onClick={browseAll}>Browse all markets</button>}
      </div>
      {locationError && <p role="alert">{locationError}</p>}
      <div className="market-filter-grid">
        <div><label htmlFor="nearby-radius">Search radius</label><select id="nearby-radius" value={radius} disabled={!location || locating} onChange={event => { setRadius(Number(event.target.value)); setOffset(0); }}>
          {[5, 10, 25, 50].map(km => <option key={km} value={km}>{km} km</option>)}
        </select></div>
        <div><label htmlFor="nearby-market">Market</label><select id="nearby-market" value={market} disabled={busy || locating} onChange={event => { priceRequest.current += 1; setMarket(event.target.value); setResult(null); setPricesBusy(false); setPriceCursors([undefined]); setPricePage(0); setPriceError(''); setPriceStale(false); }}>
          <option value="">Choose market</option>
          {directory?.items.map(item => <option key={item.id} value={item.id}>{item.names.join(' / ')} ({item.source_id}){item.distance_km != null ? ` ? ${item.distance_km.toFixed(1)} km` : ''}</option>)}
        </select></div>
      </div>
      <div className="market-search-status" role="status" aria-live="polite">
        {busy && <p>Loading markets?</p>}
        {!location && <p>Browsing all imported markets. Use your location to apply the radius.</p>}
        {location && <p>Searching within {radius} km. Device location accuracy: about {Math.ceil(location.accuracy)} metres. Distances are straight-line estimates, not road distances.</p>}
        {directory && location && Boolean(directory.markets_without_coordinates) && <p>{directory.markets_without_coordinates} markets have missing, invalid or conflicting coordinates and cannot be included in nearby search.</p>}
        {directory && !directory.items.length && <p>{location && directory.total_markets === 0 ? 'No imported market data is available. Import the market dataset first.'
          : location && directory.markets_with_coordinates === 0 ? 'None of the imported markets has usable coordinates. Browse all markets; increasing the radius cannot resolve missing coordinates.'
          : location ? 'No markets found on this page within the selected radius. Increase the radius or browse all markets.'
          : 'No imported markets are available on this page.'}</p>}
      </div>
      {error && <p role="alert">{error} <button className="button" onClick={() => setRetry(value => value + 1)}>Retry market search</button></p>}
      <div className="market-actions">
        <button className="button primary" disabled={!market || busy || pricesBusy || locating} onClick={() => void load()}>{pricesBusy ? 'Loading reports?' : 'Load latest reports'}</button>
        <div className="session-actions market-pagination">
        <button className="button" disabled={!offset || busy || locating} onClick={() => setOffset(Math.max(0, offset - 100))}>Previous markets</button>
        <button className="button" disabled={!directory?.has_more || busy || locating} onClick={() => setOffset(offset + 100)}>Next markets</button>
        </div>
      </div>
    </section>
    {priceError && <p role="alert">{priceError} <button className="button" disabled={pricesBusy || !market} onClick={() => void load()}>Reload reports</button></p>}
    {result && <section className="dashboard-panel market-results" aria-labelledby="market-results-heading">
      <div className="market-results-intro">
        <div>
          <h2 id="market-results-heading">Latest market reports</h2>
          <p className="field-help" id="market-earnings-help">Estimated earnings use modal prices less your total transport and market fees. Include the return trip. Compare matching crops, grades, units and dates.</p>
        </div>
        <div className="market-quantity">
          <label htmlFor="market-quantity">Quantity in reported units (quintals for INR/quintal)</label>
          <input id="market-quantity" aria-describedby="market-earnings-help" type="number" min="0" value={quantity} onChange={event => setQuantity(Math.max(0, Number(event.target.value)))} />
        </div>
      </div>
      {result.items.map(price => <article className="market-report" key={price.observation_id}>
        <div className="market-report-details">
          <h3>{price.crop_name} / {price.variety_name}</h3>
          <p>{price.market_name} &middot; {price.reporting_date}</p>
          <p className="market-report-price">{price.modal_price} {price.unit}</p>
          {price.quality_flags.length > 0 && <p className="market-warning">{price.quality_flags.join(', ')}</p>}
        </div>
        <div className="market-report-costs">
          <label htmlFor={`market-cost-${price.observation_id}`}>Total transport and fees (INR)</label>
          <input id={`market-cost-${price.observation_id}`} type="number" min="0" value={costs[price.observation_id] ?? ''} onChange={event => setCosts({ ...costs, [price.observation_id]: event.target.value })} />
          {price.comparison_eligible && price.modal_price && quantity > 0 && costs[price.observation_id] && <p className="market-earnings">Estimated earnings: INR {(Number(price.modal_price) * quantity - Math.max(0, Number(costs[price.observation_id]))).toFixed(2)}</p>}
        </div>
      </article>)}
      <div className="session-actions market-pagination" aria-label="Price report pages">
        <button className="button" disabled={pricePage === 0 || pricesBusy || priceStale} onClick={() => void load(priceCursors[pricePage - 1], pricePage - 1)}>Previous reports</button>
        <span role="status">Page {pricePage + 1}{pricesBusy ? ' ? loading...' : ''}</span>
        <button className="button" disabled={!result.has_more || !result.next_cursor || pricesBusy || priceStale} onClick={() => void load(result.next_cursor ?? undefined, pricePage + 1)}>Next reports</button>
      </div>
    </section>}
  </>;
}
