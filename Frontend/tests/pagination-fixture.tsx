import { createRoot } from 'react-dom/client';
import Markets from '../src/Markets';
import '../styles.css';

createRoot(document.getElementById('root')!).render(<main>
  <p>Synthetic pagination fixture. No live data.</p>
  <button onClick={() => void fetch('/qa/advance', { method: 'POST' })}>Simulate completed import</button>
  <Markets />
</main>);
