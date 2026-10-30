import { describe, expect, it, vi } from "vitest";

import {
  API_URL,
  ApiError,
  deleteDocument,
  demoLogin,
  getRoutingStats,
  ingestUrl,
  listDocuments,
  login,
  parseRoutingStats,
  streamChat,
  uploadDocument,
} from "@/lib/api";
import { getAuth, onUnauthorized, setAuth } from "@/lib/auth";
import type { ChatEvent } from "@/lib/sse";

const enc = new TextEncoder();

function sseResponse(frames: string[], init: ResponseInit = {}): Response {
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const f of frames) controller.enqueue(enc.encode(f));
      controller.close();
    },
  });
  return new Response(body, {
    status: 200,
    headers: { "Content-Type": "text/event-stream", "X-Session-Id": "s-123" },
    ...init,
  });
}

describe("streamChat", () => {
  it("posts_message_with_bearer_token_and_reports_session_id", async () => {
    setAuth("tok-1", "owner");
    const fetchMock = vi.fn(async () =>
      sseResponse(['event: token\ndata: {"text":"hi"}\n\n']),
    );
    vi.stubGlobal("fetch", fetchMock);
    const events: ChatEvent[] = [];
    const onSessionId = vi.fn();

    await streamChat("What is it?", "s-0", (e) => events.push(e), { onSessionId });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe(`${API_URL}/chat/stream`);
    expect(init.method).toBe("POST");
    const headers = new Headers(init.headers);
    expect(headers.get("Authorization")).toBe("Bearer tok-1");
    expect(headers.get("Content-Type")).toBe("application/json");
    expect(JSON.parse(init.body as string)).toEqual({ message: "What is it?", session_id: "s-0" });
    expect(onSessionId).toHaveBeenCalledWith("s-123");
    expect(events).toEqual([{ type: "token", text: "hi" }]);
  });

  it("omits_session_id_for_a_new_chat", async () => {
    setAuth("tok-1", "demo");
    const fetchMock = vi.fn(async () => sseResponse([]));
    vi.stubGlobal("fetch", fetchMock);
    await streamChat("Hi", undefined, () => {});
    const init = (fetchMock.mock.calls[0] as unknown as [string, RequestInit])[1];
    expect(JSON.parse(init.body as string)).toEqual({ message: "Hi" });
  });

  it("abort_stops_streaming", async () => {
    setAuth("tok-1", "owner");
    let cancelled = false;
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(enc.encode('event: token\ndata: {"text":"one"}\n\n'));
        // never closes: the server is still "generating"
      },
      cancel() {
        cancelled = true;
      },
    });
    vi.stubGlobal("fetch", vi.fn(async () => new Response(body, { status: 200 })));
    const controller = new AbortController();
    const events: ChatEvent[] = [];

    const done = streamChat("q", undefined, (e) => {
      events.push(e);
      controller.abort();
    }, { signal: controller.signal });

    await expect(done).rejects.toMatchObject({ name: "AbortError" });
    expect(events).toEqual([{ type: "token", text: "one" }]);
    expect(cancelled).toBe(true);
  });

  it("401_clears_token_and_notifies", async () => {
    setAuth("expired", "owner");
    const listener = vi.fn();
    const unsubscribe = onUnauthorized(listener);
    vi.stubGlobal("fetch", vi.fn(async () => new Response("{}", { status: 401 })));

    await expect(streamChat("q", undefined, () => {})).rejects.toBeInstanceOf(ApiError);

    expect(getAuth()).toBeNull();
    expect(window.sessionStorage.length).toBe(0);
    expect(listener).toHaveBeenCalledTimes(1);
    unsubscribe();
  });

  it("throws_api_error_with_status_on_other_failures", async () => {
    setAuth("tok", "owner");
    vi.stubGlobal("fetch", vi.fn(async () => new Response("{}", { status: 404 })));
    await expect(streamChat("q", "gone", () => {})).rejects.toMatchObject({ status: 404 });
    expect(getAuth()).not.toBeNull();
  });
});

describe("login", () => {
  it("returns_token_from_owner_login_and_demo", async () => {
    const fetchMock = vi.fn(async (url: string) =>
      Response.json({ token: url.endsWith("/auth/demo") ? "demo-tok" : "owner-tok" }),
    );
    vi.stubGlobal("fetch", fetchMock);
    expect(await login("pw")).toBe("owner-tok");
    const init = (fetchMock.mock.calls[0] as unknown as [string, RequestInit])[1];
    expect(JSON.parse(init.body as string)).toEqual({ password: "pw" });
    expect(await demoLogin()).toBe("demo-tok");
  });

  it("wrong_password_raises_401_without_redirect_notification", async () => {
    const listener = vi.fn();
    const unsubscribe = onUnauthorized(listener);
    vi.stubGlobal("fetch", vi.fn(async () => new Response("{}", { status: 401 })));
    await expect(login("bad")).rejects.toMatchObject({ status: 401 });
    expect(listener).not.toHaveBeenCalled();
    unsubscribe();
  });
});

describe("documents api", () => {
  const DOC = {
    id: "d1",
    workspace: "owner",
    title: "notes",
    source_type: "upload",
    source_uri: "notes.md",
    status: "pending",
    error: null,
    created_at: "2026-10-29T12:00:00Z",
  };

  it("lists_documents_with_bearer_token", async () => {
    setAuth("tok-1", "demo");
    const fetchMock = vi.fn(async () => Response.json([DOC]));
    vi.stubGlobal("fetch", fetchMock);
    expect(await listDocuments()).toEqual([DOC]);
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe(`${API_URL}/documents`);
    expect(new Headers(init.headers).get("Authorization")).toBe("Bearer tok-1");
  });

  it("uploads_multipart_and_reports_created_or_duplicate", async () => {
    setAuth("tok-1", "owner");
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(Response.json(DOC, { status: 202 }))
      .mockResolvedValueOnce(Response.json(DOC, { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    const f = new File(["# hi"], "notes.md");

    expect(await uploadDocument(f)).toEqual({ document: DOC, created: true });
    expect(await uploadDocument(f)).toEqual({ document: DOC, created: false });
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe(`${API_URL}/documents`);
    expect(init.method).toBe("POST");
    expect((init.body as FormData).get("file")).toBeInstanceOf(File);
    // the browser sets the multipart boundary itself
    expect(new Headers(init.headers).has("Content-Type")).toBe(false);
  });

  it("ingests_url_as_json", async () => {
    setAuth("tok-1", "owner");
    const fetchMock = vi.fn(async () => Response.json(DOC, { status: 202 }));
    vi.stubGlobal("fetch", fetchMock);
    expect(await ingestUrl("https://example.com")).toEqual({ document: DOC, created: true });
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe(`${API_URL}/documents/url`);
    expect(JSON.parse(init.body as string)).toEqual({ url: "https://example.com" });
  });

  it("deletes_by_id", async () => {
    setAuth("tok-1", "owner");
    const fetchMock = vi.fn(async () => new Response(null, { status: 204 }));
    vi.stubGlobal("fetch", fetchMock);
    await deleteDocument("a/b");
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe(`${API_URL}/documents/a%2Fb`);
    expect(init.method).toBe("DELETE");
  });

  it("errors_carry_status_and_server_detail", async () => {
    setAuth("tok-1", "owner");
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json({ detail: "File exceeds the 10-byte upload limit" }, { status: 413 })),
    );
    await expect(uploadDocument(new File(["x"], "a.md"))).rejects.toMatchObject({
      status: 413,
      detail: "File exceeds the 10-byte upload limit",
    });
  });

  it("401_on_documents_clears_token_and_notifies", async () => {
    setAuth("expired", "owner");
    const listener = vi.fn();
    const unsubscribe = onUnauthorized(listener);
    vi.stubGlobal("fetch", vi.fn(async () => new Response("{}", { status: 401 })));
    await expect(listDocuments()).rejects.toMatchObject({ status: 401 });
    expect(getAuth()).toBeNull();
    expect(listener).toHaveBeenCalledTimes(1);
    unsubscribe();
  });
});

describe("routing stats", () => {
  const DAY = {
    date: "2026-10-30",
    total: 2,
    strong: 1,
    weak: 1,
    other: 0,
    tokens_in: 2000,
    tokens_out: 400,
    cost_usd: 0.000866,
    baseline_cost_usd: 0.0016,
    cost_saved_usd: 0.000734,
  };
  const TOTALS = {
    answers: 2,
    strong: 1,
    weak: 1,
    other: 0,
    tokens_in: 2000,
    tokens_out: 400,
    cost_usd: 0.000866,
    baseline_cost_usd: 0.0016,
    cost_saved_usd: 0.000734,
  };
  const BODY = {
    days: 1,
    baseline_model: "gemini-2.5-flash",
    strong_share: 0.5,
    cost_saved_pct: 45.875,
    p95_latency_ms: 900,
    totals: TOTALS,
    by_day: [DAY],
  };

  it("gets_stats_for_the_window_with_bearer_token", async () => {
    setAuth("tok-1", "demo");
    const fetchMock = vi.fn(async () => Response.json(BODY));
    vi.stubGlobal("fetch", fetchMock);
    expect(await getRoutingStats(7)).toEqual(BODY);
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe(`${API_URL}/admin/routing-stats?days=7`);
    expect(new Headers(init.headers).get("Authorization")).toBe("Bearer tok-1");
  });

  it("parses_defensively", () => {
    expect(parseRoutingStats(BODY)).toEqual(BODY);
    expect(parseRoutingStats(null)).toBeNull();
    expect(parseRoutingStats([])).toBeNull();
    expect(parseRoutingStats({ ...BODY, strong_share: "0.5" })).toBeNull();
    expect(parseRoutingStats({ ...BODY, p95_latency_ms: Number.NaN })).toBeNull();
    expect(parseRoutingStats({ ...BODY, totals: { ...TOTALS, answers: undefined } })).toBeNull();
    expect(parseRoutingStats({ ...BODY, by_day: "nope" })).toBeNull();
    // malformed days are dropped, extra fields ignored
    const parsed = parseRoutingStats({
      ...BODY,
      extra: 1,
      by_day: [DAY, { date: 5 }, { ...DAY, total: "2" }],
    });
    expect(parsed?.by_day).toEqual([DAY]);
    expect(parsed).not.toHaveProperty("extra");
  });

  it("rejects_a_malformed_body", async () => {
    setAuth("tok-1", "owner");
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ hello: "world" })));
    await expect(getRoutingStats()).rejects.toBeInstanceOf(ApiError);
  });

  it("401_clears_token_and_notifies", async () => {
    setAuth("expired", "owner");
    const listener = vi.fn();
    const unsubscribe = onUnauthorized(listener);
    vi.stubGlobal("fetch", vi.fn(async () => new Response("{}", { status: 401 })));
    await expect(getRoutingStats()).rejects.toMatchObject({ status: 401 });
    expect(getAuth()).toBeNull();
    expect(listener).toHaveBeenCalledTimes(1);
    unsubscribe();
  });

  it("errors_carry_status", async () => {
    setAuth("tok-1", "owner");
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ detail: "x" }, { status: 422 })));
    await expect(getRoutingStats(500)).rejects.toMatchObject({ status: 422 });
  });
});
