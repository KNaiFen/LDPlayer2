import type { RuntimeMetricsRange, RuntimeMetricsRequestParams } from "./types";
import { toDateInputValue } from "./features/shared/date";

export function runtimeMetricsRequestParams(range: RuntimeMetricsRange): RuntimeMetricsRequestParams {
  if (range === "yesterday") {
    const day = new Date();
    day.setDate(day.getDate() - 1);
    return {
      range: "day",
      day: toDateInputValue(day),
    };
  }
  return { range };
}

export function formatMetricCount(value: number): string {
  if (!Number.isFinite(value)) return "0";
  const rounded = Math.round(value * 100) / 100;
  if (Number.isInteger(rounded)) return String(rounded);
  return rounded.toFixed(2).replace(/0+$/, "").replace(/\.$/, "");
}
