// UI identity stays outside the draft payload and follows immutable row edits.
const rowKeys = new WeakMap<object, number>();
let nextRowKey = 0;

export function draftRowKey(row: object): number {
  const key = rowKeys.get(row) ?? ++nextRowKey;
  rowKeys.set(row, key);
  return key;
}

export function keepDraftRowKey<T extends object>(row: object, replacement: T): T {
  const key = rowKeys.get(row);
  if (key !== undefined) rowKeys.set(replacement, key);
  return replacement;
}
