import { otelEnabled, WEB_SERVICE_NAME } from "@/lib/otel";

/**
 * Next.js instrumentation hook: server-side OpenTelemetry traces (route handlers,
 * rendering, server `fetch`) via `@vercel/otel`, exported over OTLP/HTTP using the
 * standard `OTEL_EXPORTER_OTLP_*` variables (endpoint, headers, protocol).
 *
 * A no-op unless tracing is enabled (see `lib/otel.ts`): the SDK is imported lazily, so
 * without an endpoint nothing is loaded. Server only; the browser bundle is unaffected.
 */
export async function register(): Promise<void> {
  if (!otelEnabled(process.env)) return;
  const { registerOTel } = await import("@vercel/otel");
  registerOTel({ serviceName: process.env.OTEL_SERVICE_NAME || WEB_SERVICE_NAME });
}
