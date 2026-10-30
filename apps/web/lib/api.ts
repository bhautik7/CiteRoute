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
    /** The server's `detail` text, when it sent one (for mapping, not for display). */
    readonly detail?: string,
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

// ---- documents -------------------------------------------------------------------

export type DocumentStatus = "pending" | "processing" | "ready" | "failed";

/** `DocumentOut` from the API. */
export interface DocumentInfo {
  id: string;
  workspace: string;
  title: string;
  source_type: string;
  source_uri: string | null;
  status: DocumentStatus;
  error: string | null;
  created_at: string;
}

export interface IngestResult {
  document: DocumentInfo;
  /** false when identical bytes were already in the library (HTTP 200, not 202) */
  created: boolean;
}

async function failure(res: Response): Promise<ApiError> {
  let detail: string | undefined;
  try {
    const body: unknown = await res.json();
    const d = (body as { detail?: unknown } | null)?.detail;
    if (typeof d === "string") detail = d;
  } catch {
    // no JSON body
  }
  return new ApiError(res.status, undefined, detail);
}

type JsonInit = Omit<RequestInit, "headers"> & { headers?: Record<string, string> };

async function documentsFetch(path: string, init: JsonInit = {}): Promise<Response> {
  const res = await fetch(`${API_URL}/documents${path}`, {
    ...init,
    headers: { Accept: "application/json", ...authHeaders(), ...init.headers },
    cache: "no-store",
  });
  checkAuthorized(res);
  if (!res.ok) throw await failure(res);
  return res;
}

async function ingestResult(res: Response): Promise<IngestResult> {
  return { document: (await res.json()) as DocumentInfo, created: res.status !== 200 };
}

/** GET /documents: the caller's workspace, newest first. */
export async function listDocuments(signal?: AbortSignal): Promise<DocumentInfo[]> {
  const res = await documentsFetch("", { signal });
  return (await res.json()) as DocumentInfo[];
}

/** POST /documents (multipart field `file`); owner only. */
export async function uploadDocument(file: File): Promise<IngestResult> {
  const body = new FormData();
  body.append("file", file);
  return ingestResult(await documentsFetch("", { method: "POST", body }));
}

/** POST /documents/url: the API fetches the page (public http(s) addresses only). */
export async function ingestUrl(url: string): Promise<IngestResult> {
  return ingestResult(
    await documentsFetch("/url", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    }),
  );
}

/** DELETE /documents/{id}; owner only. */
export async function deleteDocument(id: string): Promise<void> {
  await documentsFetch(`/${encodeURIComponent(id)}`, { method: "DELETE" });
}

// ---- routing stats ---------------------------------------------------------------

/** One UTC day of `GET /admin/routing-stats` (zero-filled days included). */
export interface DayStats {
  /** YYYY-MM-DD (UTC) */
  date: string;
  total: number;
  strong: number;
  weak: number;
  /** answers that reached no model (no sources / retrieval-only) */
  other: number;
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
  baseline_cost_usd: number;
  cost_saved_usd: number;
}

export interface StatsTotals {
  answers: number;
  strong: number;
  weak: number;
  other: number;
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
  baseline_cost_usd: number;
  cost_saved_usd: number;
}

/** `RoutingStatsOut` from the API: the caller's workspace only. */
export interface RoutingStats {
  days: number;
  /** the all-strong baseline model the savings are measured against */
  baseline_model: string;
  /** strong / (strong + weak), 0..1 */
  strong_share: number;
  /** percent saved vs the all-strong baseline (negative when routing cost more) */
  cost_saved_pct: number;
  p95_latency_ms: number;
  totals: StatsTotals;
  /** oldest first */
  by_day: DayStats[];
}

type JsonObject = Record<string, unknown>;

const isJsonObject = (v: unknown): v is JsonObject =>
  typeof v === "object" && v !== null && !Array.isArray(v);
const isNumber = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);

const COUNT_KEYS = ["strong", "weak", "other", "tokens_in", "tokens_out"] as const;
const COST_KEYS = ["cost_usd", "baseline_cost_usd", "cost_saved_usd"] as const;

/** Copies `keys` from `v` when every one is a finite number; null otherwise. */
function pickNumbers<K extends string>(v: JsonObject, keys: readonly K[]): Record<K, number> | null {
  const out = {} as Record<K, number>;
  for (const k of keys) {
    const n = v[k];
    if (!isNumber(n)) return null;
    out[k] = n;
  }
  return out;
}

function toDayStats(v: unknown): DayStats | null {
  if (!isJsonObject(v) || typeof v.date !== "string") return null;
  const nums = pickNumbers(v, ["total", ...COUNT_KEYS, ...COST_KEYS]);
  return nums && { date: v.date, ...nums };
}

/**
 * A typed `RoutingStats` for a well-formed response body; null when a required field is
 * missing or not a finite number. Malformed `by_day` entries are dropped; unknown fields
 * are ignored.
 */
export function parseRoutingStats(data: unknown): RoutingStats | null {
  if (!isJsonObject(data) || !isJsonObject(data.totals) || !Array.isArray(data.by_day)) return null;
  const top = pickNumbers(data, ["days", "strong_share", "cost_saved_pct", "p95_latency_ms"]);
  const totals = pickNumbers(data.totals, ["answers", ...COUNT_KEYS, ...COST_KEYS]);
  if (!top || !totals) return null;
  return {
    ...top,
    baseline_model: typeof data.baseline_model === "string" ? data.baseline_model : "",
    totals,
    by_day: data.by_day.map(toDayStats).filter((d): d is DayStats => d !== null),
  };
}

/** GET /admin/routing-stats: router and cost stats for the caller's workspace. */
export async function getRoutingStats(days = 30, signal?: AbortSignal): Promise<RoutingStats> {
  const res = await fetch(`${API_URL}/admin/routing-stats?days=${encodeURIComponent(days)}`, {
    headers: { Accept: "application/json", ...authHeaders() },
    signal,
    cache: "no-store",
  });
  checkAuthorized(res);
  if (!res.ok) throw await failure(res);
  const stats = parseRoutingStats(await res.json());
  if (!stats) throw new ApiError(res.status, "Malformed routing stats response");
  return stats;
}
