import { describe, expect, it } from "vitest";

import { readChatEvents, SSEParser, type ChatEvent } from "@/lib/sse";

const enc = new TextEncoder();

function streamOf(chunks: (string | Uint8Array)[]): ReadableStream<Uint8Array> {
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const c of chunks) controller.enqueue(typeof c === "string" ? enc.encode(c) : c);
      controller.close();
    },
  });
}

async function collect(chunks: (string | Uint8Array)[]): Promise<ChatEvent[]> {
  const events: ChatEvent[] = [];
  await readChatEvents(streamOf(chunks), (e) => events.push(e));
  return events;
}

describe("SSE parsing", () => {
  it("parses_split_sse_chunks_into_events", async () => {
    const events = await collect([
      'event: route\ndata: {"tier":"weak","mod',
      'el":"llama-3.1-8b-instant"}\n',
      "\nevent: tok",
      'en\ndata: {"text":"Hel"}\n\nevent: token\ndata: {"text":"lo [1]"}\n\n',
      'event: citations\ndata: [{"doc_id":"d1","title":"Guide","chunk_id":"c1",',
      '"heading_path":["Intro","Setup"],"snippet":"Install it."}]\n\n',
      'event: done\ndata: {"message_id":"m1","session_id":"s1"}\n',
      "\n",
    ]);
    expect(events).toEqual([
      { type: "route", tier: "weak", model: "llama-3.1-8b-instant" },
      { type: "token", text: "Hel" },
      { type: "token", text: "lo [1]" },
      {
        type: "citations",
        citations: [
          {
            doc_id: "d1",
            title: "Guide",
            chunk_id: "c1",
            heading_path: ["Intro", "Setup"],
            snippet: "Install it.",
          },
        ],
      },
      { type: "done", message_id: "m1", session_id: "s1", truncated: false },
    ]);
  });

  it("parses_crlf_line_endings", async () => {
    const events = await collect([
      'event: token\r\ndata: {"text":"a"}\r',
      '\n\r\nevent: done\r\ndata: {"message_id":"m","session_id":"s","truncated":true}\r\n\r\n',
    ]);
    expect(events).toEqual([
      { type: "token", text: "a" },
      { type: "done", message_id: "m", session_id: "s", truncated: true },
    ]);
  });

  it("decodes_multibyte_characters_split_across_chunks", async () => {
    const bytes = enc.encode('event: token\ndata: {"text":"héllo 🙂 日本"}\n\n');
    const emoji = bytes.indexOf(0xf0); // first byte of the 4-byte emoji
    const cuts = [bytes.indexOf(0xc3) + 1, emoji + 1, emoji + 3, bytes.length - 8];
    const chunks: Uint8Array[] = [];
    let start = 0;
    for (const cut of cuts) {
      chunks.push(bytes.slice(start, cut));
      start = cut;
    }
    chunks.push(bytes.slice(start));
    expect(await collect(chunks)).toEqual([{ type: "token", text: "héllo 🙂 日本" }]);
  });

  it("ignores_heartbeat_comment_lines", async () => {
    const events = await collect([
      ": keep-alive\n\n",
      'event: token\n: in-event comment\ndata: {"text":"x"}\n\n',
      ": keep-alive\n\n",
    ]);
    expect(events).toEqual([{ type: "token", text: "x" }]);
  });

  it("ignores_unknown_and_malformed_events", async () => {
    const events = await collect([
      'event: progress\ndata: {"pct":50}\n\n',
      "event: token\ndata: not-json\n\n",
      'event: token\ndata: {"nope":1}\n\n',
      'event: error\ndata: {"code":"made_up"}\n\n',
      'data: {"text":"no event name"}\n\n',
      'event: error\ndata: {"code":"llm_stream_interrupted"}\n\n',
    ]);
    expect(events).toEqual([{ type: "error", code: "llm_stream_interrupted" }]);
  });

  it("joins_multiline_data_and_drops_unterminated_event", () => {
    const parser = new SSEParser();
    const out = parser.push('event: token\ndata: {"text":\ndata: "a"}\n\nevent: token\ndata: {"t');
    expect(out).toEqual([{ event: "token", data: '{"text":\n"a"}' }]);
    expect(parser.push("")).toEqual([]);
  });
});
