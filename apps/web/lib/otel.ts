/**
 * Server-side tracing switch (read by `instrumentation.ts`).
 *
 * Tracing is on when an OTLP endpoint is configured (`OTEL_EXPORTER_OTLP_ENDPOINT` or
 * `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`) or `OTEL_ENABLED=true`, and always off with
 * `OTEL_SDK_DISABLED=true` — the same rules as the API (`app/telemetry.py`).
 */
type Env = Record<string, string | undefined>;

const TRUE = new Set(["1", "true", "yes", "on"]);

function flag(env: Env, name: string): boolean {
  return TRUE.has((env[name] ?? "").trim().toLowerCase());
}

export function otelEnabled(env: Env): boolean {
  if (flag(env, "OTEL_SDK_DISABLED")) return false;
  if (flag(env, "OTEL_ENABLED")) return true;
  return Boolean(
    (env.OTEL_EXPORTER_OTLP_ENDPOINT ?? "").trim() ||
    (env.OTEL_EXPORTER_OTLP_TRACES_ENDPOINT ?? "").trim(),
  );
}

export const WEB_SERVICE_NAME = "docairag-web";
