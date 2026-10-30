/**
 * Server-Sent Events for `POST /chat/stream`.
 *
 * EventSource cannot POST or send an Authorization header, so the stream is read with
 * fetch + ReadableStream and parsed here (WHATWG SSE rules: LF, CR or CRLF line ends,
 * `:` comment lines such as the server's `: keep-alive` heartbeat, multi-line `data`,
 * an event is dispatched on a blank line and an unterminated one at EOF is dropped).
 */

export interface Citation {
  doc_id: string;
  title: string;
  chunk_id: string;
  heading_path: string[];
  snippet: string;
}

export const ERROR_CODES = [
  "retrieval_failed",
  "llm_unavailable",
  "llm_stream_interrupted",
  "internal_error",
] as const;
export type ErrorCode = (typeof ERROR_CODES)[number];

export type ChatEvent =
  | { type: "route"; tier: string; model: string }
  | { type: "token"; text: string }
  | { type: "citations"; citations: Citation[] }
  | { type: "done"; message_id: string; session_id: string; truncated: boolean }
  | { type: "error"; code: ErrorCode };

export interface SSEMessage {
  event: string;
  data: string;
}

/** Incremental text-level SSE parser; feed it decoded text in arbitrary pieces. */
export class SSEParser {
  private buffer = "";
  private event = "";
  private data: string[] = [];
  private sawCR = false;

  push(text: string): SSEMessage[] {
    const out: SSEMessage[] = [];
    let input = text;
    // a CRLF split across chunks: the LF belongs to the CR already handled
    if (this.sawCR && input.startsWith("\n")) input = input.slice(1);
    this.sawCR = false;
    this.buffer += input;

    let start = 0;
    for (let i = 0; i < this.buffer.length; i++) {
      const ch = this.buffer[i];
      if (ch !== "\n" && ch !== "\r") continue;
      this.line(this.buffer.slice(start, i), out);
      if (ch === "\r") {
        if (i + 1 < this.buffer.length) {
          if (this.buffer[i + 1] === "\n") i++;
        } else {
          this.sawCR = true;
        }
      }
      start = i + 1;
    }
    this.buffer = this.buffer.slice(start);
    return out;
  }

  private line(line: string, out: SSEMessage[]): void {
    if (line === "") {
      if (this.data.length > 0) out.push({ event: this.event || "message", data: this.data.join("\n") });
      this.event = "";
      this.data = [];
      return;
    }
    if (line.startsWith(":")) return; // comment / heartbeat
    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? "" : line.slice(colon + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    if (field === "event") this.event = value;
    else if (field === "data") this.data.push(value);
    // id / retry / unknown fields are irrelevant here
  }
}

type Json = Record<string, unknown>;

const isObject = (v: unknown): v is Json => typeof v === "object" && v !== null && !Array.isArray(v);
const isString = (v: unknown): v is string => typeof v === "string";

function toCitation(v: unknown): Citation | null {
  if (!isObject(v)) return null;
  const { doc_id, title, chunk_id, heading_path, snippet } = v;
  if (!isString(doc_id) || !isString(chunk_id) || !isString(snippet)) return null;
  return {
    doc_id,
    chunk_id,
    snippet,
    title: isString(title) ? title : "",
    heading_path: Array.isArray(heading_path) ? heading_path.filter(isString) : [],
  };
}

/** A typed ChatEvent for a known, well-formed SSE message; null for anything else. */
export function toChatEvent(msg: SSEMessage): ChatEvent | null {
  let data: unknown;
  try {
    data = JSON.parse(msg.data);
  } catch {
    return null;
  }
  switch (msg.event) {
    case "route":
      if (isObject(data) && isString(data.tier) && isString(data.model)) {
        return { type: "route", tier: data.tier, model: data.model };
      }
      return null;
    case "token":
      return isObject(data) && isString(data.text) ? { type: "token", text: data.text } : null;
    case "citations": {
      if (!Array.isArray(data)) return null;
      const citations = data.map(toCitation).filter((c): c is Citation => c !== null);
      return { type: "citations", citations };
    }
    case "done":
      if (isObject(data) && isString(data.message_id) && isString(data.session_id)) {
        return {
          type: "done",
          message_id: data.message_id,
          session_id: data.session_id,
          truncated: data.truncated === true,
        };
      }
      return null;
    case "error":
      if (isObject(data) && (ERROR_CODES as readonly unknown[]).includes(data.code)) {
        return { type: "error", code: data.code as ErrorCode };
      }
      return null;
    default:
      return null; // unknown events are ignored (forward compatible)
  }
}

/**
 * Reads an SSE byte stream to the end, calling `onEvent` for each known event.
 * Bytes are decoded in streaming mode, so a multi-byte character split across
 * chunks is decoded correctly.
 */
export async function readChatEvents(
  body: ReadableStream<Uint8Array>,
  onEvent: (e: ChatEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const reader = body.getReader();
  const decoder = new TextDecoder("utf-8");
  const parser = new SSEParser();
  const onAbort = () => {
    reader.cancel().catch(() => {});
  };
  signal?.addEventListener("abort", onAbort, { once: true });
  const emit = (messages: SSEMessage[]) => {
    for (const m of messages) {
      if (signal?.aborted) return;
      const event = toChatEvent(m);
      if (event) onEvent(event);
    }
  };
  try {
    for (;;) {
      if (signal?.aborted) break;
      const { done, value } = await reader.read();
      if (done) break;
      emit(parser.push(decoder.decode(value, { stream: true })));
    }
    if (!signal?.aborted) emit(parser.push(decoder.decode()));
  } finally {
    signal?.removeEventListener("abort", onAbort);
    reader.releaseLock();
  }
  if (signal?.aborted) throw new DOMException("The operation was aborted.", "AbortError");
}
