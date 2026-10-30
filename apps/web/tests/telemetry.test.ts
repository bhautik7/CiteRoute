import { afterEach, describe, expect, it, vi } from "vitest";

import { otelEnabled } from "@/lib/otel";
import { reportVital, vitalsPayload, type VitalsMetric } from "@/lib/vitals";

const lcp: VitalsMetric = { id: "v1-1", name: "LCP", value: 1234.56, rating: "good" };

describe("otelEnabled", () => {
  it("is off without an endpoint and on with one", () => {
    expect(otelEnabled({})).toBe(false);
    expect(otelEnabled({ OTEL_EXPORTER_OTLP_ENDPOINT: "  " })).toBe(false);
    expect(otelEnabled({ OTEL_EXPORTER_OTLP_ENDPOINT: "http://localhost:4318" })).toBe(true);
    expect(otelEnabled({ OTEL_EXPORTER_OTLP_TRACES_ENDPOINT: "http://c/v1/traces" })).toBe(true);
    expect(otelEnabled({ OTEL_ENABLED: "true" })).toBe(true);
  });

  it("lets OTEL_SDK_DISABLED win", () => {
    expect(
      otelEnabled({ OTEL_SDK_DISABLED: "true", OTEL_EXPORTER_OTLP_ENDPOINT: "http://c:4318" }),
    ).toBe(false);
  });
});

describe("reportVital", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("sends nothing without a configured URL", () => {
    const beacon = vi.fn(() => true);
    vi.stubGlobal("navigator", { sendBeacon: beacon });
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    reportVital(lcp, { dev: false, path: "/" });
    expect(beacon).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("beacons one JSON payload to the configured URL", async () => {
    const beacon = vi.fn<(url: string, body: Blob) => boolean>(() => true);
    vi.stubGlobal("navigator", { sendBeacon: beacon });
    reportVital(lcp, { url: "https://vitals.example/rum", dev: false, path: "/library" });
    expect(beacon).toHaveBeenCalledTimes(1);
    const [url, body] = beacon.mock.calls[0]!;
    expect(url).toBe("https://vitals.example/rum");
    expect(JSON.parse(await body.text())).toEqual({
      id: "v1-1",
      name: "LCP",
      value: 1235,
      rating: "good",
      path: "/library",
    });
  });

  it("falls back to fetch keepalive when the beacon is refused", () => {
    vi.stubGlobal("navigator", { sendBeacon: () => false });
    const fetchMock = vi.fn(() => Promise.resolve(new Response(null, { status: 204 })));
    vi.stubGlobal("fetch", fetchMock);
    reportVital(lcp, { url: "https://vitals.example/rum", dev: false, path: "/" });
    expect(fetchMock).toHaveBeenCalledWith(
      "https://vitals.example/rum",
      expect.objectContaining({ method: "POST", keepalive: true }),
    );
  });

  it("logs to the console in development", () => {
    const debug = vi.spyOn(console, "debug").mockImplementation(() => undefined);
    reportVital(lcp, { dev: true, path: "/" });
    expect(debug).toHaveBeenCalledWith("[web-vitals]", "LCP", 1234.56, "good");
  });

  it("keeps CLS precision", () => {
    expect(JSON.parse(vitalsPayload({ id: "c", name: "CLS", value: 0.123456 }, "/")).value).toBe(
      0.1235,
    );
  });
});
