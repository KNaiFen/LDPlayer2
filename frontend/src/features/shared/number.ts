export function clampNumber(value: number, min: number, max?: number): number {
  if (!Number.isFinite(value)) return min;
  const lower = Math.max(min, Math.trunc(value));
  return max === undefined ? lower : Math.min(max, lower);
}
