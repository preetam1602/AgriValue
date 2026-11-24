// Normalized to the same six decimal places used by the farm record.
export function loadCapacityQtl(value: string, unit: 'qtl' | 'kg' | 'bags', bagWeight = ''): string {
  const load = Number(value);
  const kgPerBag = Number(bagWeight);
  if (!Number.isFinite(load) || load <= 0) return '';
  if (unit === 'bags' && (!Number.isInteger(load) || !Number.isFinite(kgPerBag) || kgPerBag <= 0)) return '';
  const qtl = unit === 'qtl' ? load : load * (unit === 'bags' ? kgPerBag : 1) / 100;
  if (!Number.isFinite(qtl) || qtl >= 1e10 || qtl < 0.000001) return '';
  const normalized = qtl.toFixed(6);
  return Number(normalized) < 1e10 ? normalized : '';
}

export function tripsForLoad(quantityQtl: number, capacityQtl: string): number | null {
  const capacity = Number(capacityQtl);
  if (!Number.isFinite(quantityQtl) || quantityQtl <= 0 || quantityQtl >= 1e10 || !Number.isFinite(capacity) || capacity <= 0 || capacity >= 1e10) return null;
  // Integer division avoids an extra trip from floating point rounding (0.07 / 0.01).
  const scaled = (value: number) => BigInt(value.toFixed(6).replace('.', ''));
  const quantityUnits = scaled(quantityQtl);
  const capacityUnits = scaled(capacity);
  if (quantityUnits <= 0n || capacityUnits <= 0n) return null;
  return Number((quantityUnits + capacityUnits - 1n) / capacityUnits);
}
