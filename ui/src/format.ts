import { useEffect } from "react";

export function clock(seconds: number | null): string {
  if (seconds === null) return "-";
  const whole = Math.floor(seconds);
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")}`;
}

/** "account_access" reads as "Account access". */
export const label = (key: string) => key.charAt(0).toUpperCase() + key.slice(1).replaceAll("_", " ");

export function sourceName(source: string): string {
  if (source === "softphone") return "Softphone call";
  if (source.startsWith("scenario:")) return `Scenario call: ${source.slice("scenario:".length)}`;
  return "Unknown source";
}

export function when(iso: string): string {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? "-" : date.toLocaleString();
}

export const TONE_COLORS = new Map([
  ["angry", "#c62828"],
  ["disgusted", "#795548"],
  ["fearful", "#7b1fa2"],
  ["happy", "#2e7d32"],
  ["neutral", "#616161"],
  ["sad", "#1565c0"],
  ["surprised", "#b45309"],
]);

export const toneColor = (tone: string | null) => TONE_COLORS.get(tone ?? "") ?? "#9e9e9e";

export function useTitle(title: string) {
  useEffect(() => {
    document.title = `${title} - Call Insights`;
  }, [title]);
}
