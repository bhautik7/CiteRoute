import { describe, expect, it, vi } from "vitest";

import { API_URL, ApiError, demoLogin, login, streamChat } from "@/lib/api";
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
