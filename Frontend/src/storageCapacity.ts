export function storageOverflow(quantityQtl: number, storageQtl: string) {
  if (!storageQtl.trim()) return null;
  const capacity = Number(storageQtl);
  if (!Number.isFinite(quantityQtl) || quantityQtl <= 0 || !Number.isFinite(capacity) || capacity < 0) return null;
  const quantity = Number(quantityQtl.toFixed(6));
  const excess = Number((quantity - capacity).toFixed(6));
  return excess > 0 ? { quantity, capacity, excess } : null;
}
