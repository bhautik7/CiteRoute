/**
 * Web Vitals reporting (TTFB, FCP, LCP, CLS, INP) for `components/WebVitals.tsx`.
 *
 * In development each metric is logged to the console. A metric is sent only when
 * `NEXT_PUBLIC_VITALS_URL` is set at build time: one small JSON beacon per metric
 * (`navigator.sendBeacon`, else `fetch` with `keepalive`), carrying the metric and the
 * page path (no query string, no user data). Failures are ignored.
 */
export interface VitalsMetric {
  id: string;
  name: string;
  value: number;
  rating?: string;
  navigationType?: string;
}

export interface VitalsConfig {
  url?: string;
  dev: boolean;
  path: string;
}

export function vitalsPayload(metric: VitalsMetric, path: string): string {
  return JSON.stringify({
    id: metric.id,
    name: metric.name,
    // CLS is a unitless score; the others are milliseconds
    value: metric.name === "CLS" ? Number(metric.value.toFixed(4)) : Math.round(metric.value),
    rating: metric.rating,
    navigationType: metric.navigationType,
    path,
  });
}

export function reportVital(metric: VitalsMetric, config: VitalsConfig): void {
  if (config.dev) console.debug("[web-vitals]", metric.name, metric.value, metric.rating ?? "");
  const url = config.url?.trim();
  if (!url) return;
  const body = vitalsPayload(metric, config.path);
  try {
    const blob = new Blob([body], { type: "application/json" });
    if (typeof navigator !== "undefined" && navigator.sendBeacon?.(url, blob)) return;
    void fetch(url, {
      method: "POST",
      body,
      keepalive: true,
      headers: { "Content-Type": "application/json" },
    }).catch(() => undefined);
  } catch {
    // reporting must never break the page
  }
}
