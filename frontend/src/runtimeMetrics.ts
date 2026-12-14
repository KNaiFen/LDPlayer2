import type { RuntimeMetricsRange, RuntimeMetricsRequestParams } from "./types";

export function runtimeMetricsRequestParams(range: RuntimeMetricsRange): RuntimeMetricsRequestParams {
  if (range === "yesterday") {
    const day = new Date();
    day.setDate(day.getDate() - 1);
    return {
      range: "day",
      day: localDateInputValue(day),
    };
  }
  return { range };
}

function localDateInputValue(date: Date): string {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}
