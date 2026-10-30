import { clearAuth, getToken, notifyUnauthorized } from "@/lib/auth";
import { readChatEvents, type ChatEvent } from "@/lib/sse";

export const API_URL = (process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000").replace(
  /\/+$/,
  "",
);

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message = `Request failed (${status})`,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

export interface StreamOptions {
  signal?: AbortSignal;
  /** Called once the response starts, with its `X-Session-Id` (before any event). */
  onSessionId?: (sessionId: string) => void;
  /** Called when the response headers arrive (the first byte from the server). */
  onOpen?: () => void;
}

export type StreamChatFn = (
  message: string,
  sessionId: string | undefined,
  onEvent: (e: ChatEvent) => void,
  opts?: StreamOptions,
) => Promise<void>;

function authHeaders(): Record<string, string> {
  const token = getToken();
  return token ? { Authorization: `Bearer ${token}` } : {};
}

/** A 401 on an authenticated call: the token is dead, drop it and tell the app. */
function checkAuthorized(res: Response): void {
  if (res.status === 401) {
    clearAuth();
    notifyUnauthorized();
    throw new ApiError(401, "Your session has expired. Please sign in again.");
  }
}

/**
 * POST /chat/stream and dispatch its SSE events. Resolves when the stream ends; rejects
 * with an `AbortError` when `opts.signal` aborts, an `ApiError` on a non-2xx response, or
 * a `TypeError` on a network failure.
 */
export const streamChat: StreamChatFn = async (message, sessionId, onEvent, opts = {}) => {
  const body: { message: string; session_id?: string } = { message };
  if (sessionId) body.session_id = sessionId;
  const res = await fetch(`${API_URL}/chat/stream`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "text/event-stream", ...authHeaders() },
    body: JSON.stringify(body),
    signal: opts.signal,
    cache: "no-store",
  });
  checkAuthorized(res);
  if (!res.ok) throw new ApiError(res.status);
  opts.onOpen?.();
  const sid = res.headers.get("X-Session-Id");
  if (sid) opts.onSessionId?.(sid);
  if (!res.body) return;
  await readChatEvents(res.body, onEvent, opts.signal);
};

async function postForToken(path: string, payload?: unknown): Promise<string> {
  const res = await fetch(`${API_URL}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: payload === undefined ? undefined : JSON.stringify(payload),
    cache: "no-store",
  });
  if (!res.ok) throw new ApiError(res.status);
  const data: unknown = await res.json();
  const token = (data as { token?: unknown } | null)?.token;
  if (typeof token !== "string" || !token) throw new ApiError(res.status, "Malformed token response");
  return token;
}

/** Owner sign-in. A wrong password is an ApiError with status 401. */
export function login(password: string): Promise<string> {
  return postForToken("/auth/login", { password });
}

/** A fresh demo token (each demo visitor gets their own chat sessions). */
export function demoLogin(): Promise<string> {
  return postForToken("/auth/demo");
}
