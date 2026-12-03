// Local UI fixture only: synthetic responses, no database or upstream requests.
import { createServer } from 'vite';
let generation = 1;
const server = await createServer({
  configFile: false,
  server: { host: '127.0.0.1', port: 5179, strictPort: true },
  plugins: [{ name: 'pagination-fixture', configureServer(server) {
    server.middlewares.use((req, res, next) => {
      const url = new URL(req.url, 'http://localhost');
      const json = (data, status = 200) => { res.statusCode = status; res.setHeader('Content-Type', 'application/json'); res.end(JSON.stringify(data)); };
      if (url.pathname === '/pagination-qa') {
        res.setHeader('Content-Type', 'text/html');
        return res.end('<!doctype html><html><head><title>Pagination QA</title></head><body><div id="root"></div><script type="module" src="/tests/pagination-fixture.tsx"></script></body></html>');
      }
      if (url.pathname === '/qa/advance') { generation++; return json({ generation }); }
      if (url.pathname === '/api/v1/market-data/markets') return json({
        items: [{ id: 'qa-market', names: ['Synthetic QA market'], source_id: 'qa', quality_flags: [] }], limit: 100, offset: 0, has_more: false,
      });
      if (url.pathname === '/api/v1/market-data/prices/latest') {
        const cursor = url.searchParams.get('cursor');
        if (cursor && Number(cursor.split(':')[1]) !== generation) return json({ code: 'CURSOR_STALE', message: 'Market data changed. Reload reports to start again.' }, 409);
        const second = cursor?.startsWith('second:');
        return json({ items: [{ observation_id: second ? 'second' : 'first', crop_name: second ? 'Page two crop' : 'Page one crop', variety_name: 'Local',
          market_name: 'Synthetic QA market', reporting_date: '2026-11-21', modal_price: '20', unit: 'INR/quintal', quality_flags: [], comparison_eligible: true }],
          limit: 100, offset: 0, has_more: !second, next_cursor: second ? null : `second:${generation}`,
          page_cursor: `${second ? 'second' : 'first'}:${generation}`, as_of: '2026-12-03T00:00:00Z', stale_after_days: 7,
        });
      }
      next();
    });
  } }],
});
await server.listen();
console.log('Synthetic pagination UI: http://127.0.0.1:5179/pagination-qa');
