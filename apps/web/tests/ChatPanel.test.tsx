import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import ChatPanel from "@/components/ChatPanel";
import type { StreamChatFn, StreamOptions } from "@/lib/api";
import type { ChatEvent, Citation } from "@/lib/sse";

interface Call {
  message: string;
  sessionId: string | undefined;
  opts: StreamOptions | undefined;
  emit: (...events: ChatEvent[]) => void;
  finish: () => void;
  fail: (err: unknown) => void;
}

function fakeStream() {
  const calls: Call[] = [];
  const fn: StreamChatFn = (message, sessionId, onEvent, opts) =>
    new Promise<void>((resolve, reject) => {
      opts?.signal?.addEventListener("abort", () =>
        reject(new DOMException("The operation was aborted.", "AbortError")),
      );
      calls.push({
        message,
        sessionId,
        opts,
        emit: (...events) => act(() => events.forEach(onEvent)),
        finish: () => act(() => resolve()),
        fail: (err) => act(() => reject(err)),
      });
    });
  return { fn, calls };
}

const CITES: Citation[] = [
  {
    doc_id: "doc-1",
    title: "Install Guide",
    chunk_id: "chunk-7",
    heading_path: ["Setup", "Linux"],
    snippet: "Run <script>alert(1)</script> make install.",
  },
  {
    doc_id: "doc-2",
    title: "FAQ",
    chunk_id: "chunk-2",
    heading_path: [],
    snippet: "Second source text.",
  },
];

async function ask(text = "How do I install?") {
  const user = userEvent.setup();
  const box = screen.getByLabelText(/ask a question/i);
  await user.type(box, text);
  await user.keyboard("{Enter}");
  return { user, box };
}

function answer() {
  return screen.getAllByTestId("assistant-message").at(-1)!;
}

describe("ChatPanel", () => {
  it("shows_empty_state_before_first_question", () => {
    const { fn } = fakeStream();
    render(<ChatPanel streamChat={fn} />);
    expect(screen.getByText(/ask anything about your documents/i)).toBeInTheDocument();
  });

  it("ChatPanel_renders_tokens_incrementally", async () => {
    const { fn, calls } = fakeStream();
    render(<ChatPanel streamChat={fn} />);
    const { box } = await ask();

    expect(calls).toHaveLength(1);
    expect(calls[0]!.message).toBe("How do I install?");
    expect(calls[0]!.sessionId).toBeUndefined();
    expect(screen.getByText("How do I install?")).toBeInTheDocument();
    expect(box).toBeDisabled();

    calls[0]!.emit({ type: "route", tier: "weak", model: "llama-3.1-8b-instant" });
    calls[0]!.emit({ type: "token", text: "Run " });
    expect(answer()).toHaveTextContent("Run");
    calls[0]!.emit({ type: "token", text: "make install." });
    expect(answer()).toHaveTextContent("Run make install.");
    expect(screen.getByText(/weak · llama-3.1-8b-instant/)).toBeInTheDocument();

    calls[0]!.emit(
      { type: "citations", citations: [] },
      { type: "done", message_id: "m1", session_id: "s1", truncated: false },
    );
    calls[0]!.finish();
    await waitFor(() => expect(box).toBeEnabled());
    expect(box).toHaveValue("");
    expect(box).toHaveFocus();

    // the follow-up continues the same session
    await ask("And on Mac?");
    expect(calls[1]!.sessionId).toBe("s1");
  });

  it("uses_session_id_header_before_done", async () => {
    const { fn, calls } = fakeStream();
    render(<ChatPanel streamChat={fn} />);
    await ask();
    act(() => calls[0]!.opts!.onSessionId!("s-hdr"));
    calls[0]!.emit({ type: "error", code: "internal_error" });
    calls[0]!.finish();
    await waitFor(() => expect(screen.getByLabelText(/ask a question/i)).toBeEnabled());
    await ask("again");
    expect(calls[1]!.sessionId).toBe("s-hdr");
  });

  it("ChatPanel_shows_error_state_on_error_event", async () => {
    const { fn, calls } = fakeStream();
    render(<ChatPanel streamChat={fn} />);
    await ask();
    calls[0]!.emit({ type: "error", code: "retrieval_failed" });
    calls[0]!.finish();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/couldn.t search your documents/i);
    expect(screen.getByLabelText(/ask a question/i)).toBeEnabled();
  });

  it.each([
    ["llm_unavailable", /models are unavailable/i],
    ["internal_error", /something went wrong/i],
  ] as const)("shows_message_for_%s", async (code, text) => {
    const { fn, calls } = fakeStream();
    render(<ChatPanel streamChat={fn} />);
    await ask();
    calls[0]!.emit({ type: "error", code });
    calls[0]!.finish();
    expect(await screen.findByRole("alert")).toHaveTextContent(text);
  });

  it("shows_network_error_when_request_fails", async () => {
    const { fn, calls } = fakeStream();
    render(<ChatPanel streamChat={fn} />);
    await ask();
    calls[0]!.fail(new TypeError("Failed to fetch"));
    expect(await screen.findByRole("alert")).toHaveTextContent(/couldn.t reach the server/i);
  });

  it("keeps_partial_answer_and_warns_when_stream_interrupted", async () => {
    const { fn, calls } = fakeStream();
    render(<ChatPanel streamChat={fn} />);
    await ask();
    calls[0]!.emit(
      { type: "route", tier: "strong", model: "gemini-2.5-flash" },
      { type: "token", text: "Partial text" },
      { type: "error", code: "llm_stream_interrupted" },
    );
    calls[0]!.finish();
    expect(answer()).toHaveTextContent("Partial text");
    expect(await screen.findByText(/answer may be incomplete/i)).toBeInTheDocument();
  });

  it("CitationList_opens_source_drawer_on_click", async () => {
    const { fn, calls } = fakeStream();
    render(<ChatPanel streamChat={fn} />);
    const { user } = await ask();
    calls[0]!.emit(
      { type: "route", tier: "weak", model: "m" },
      { type: "token", text: "Use make [1]." },
      { type: "citations", citations: CITES },
      { type: "done", message_id: "m1", session_id: "s1", truncated: false },
    );
    calls[0]!.finish();

    const sources = within(answer()).getByRole("list", { name: /sources/i });
    const first = within(sources).getByRole("button", { name: /install guide/i });
    expect(first).toHaveTextContent("Setup › Linux");
    await user.click(first);

    const dialog = screen.getByRole("dialog", { name: /install guide/i });
    // untrusted snippet rendered as text, never as markup
    expect(dialog).toHaveTextContent("Run <script>alert(1)</script> make install.");
    expect(dialog.querySelector("script")).toBeNull();
    expect(dialog).toHaveTextContent("doc-1");
    expect(dialog).toHaveTextContent("chunk-7");
    expect(within(dialog).getByRole("button", { name: /close/i })).toHaveFocus();

    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(first).toHaveFocus();
  });

  it("citation_marker_links_to_matching_source", async () => {
    const { fn, calls } = fakeStream();
    render(<ChatPanel streamChat={fn} />);
    const { user } = await ask();
    calls[0]!.emit(
      { type: "route", tier: "weak", model: "m" },
      { type: "token", text: "See the FAQ [2] and the guide [1]. Bogus [9]." },
      { type: "citations", citations: CITES },
      { type: "done", message_id: "m1", session_id: "s1", truncated: false },
    );
    calls[0]!.finish();

    const marker = within(answer()).getByRole("button", { name: /source 2: faq/i });
    expect(marker).toHaveTextContent("[2]");
    // a marker without a matching citation stays plain text
    expect(within(answer()).queryByRole("button", { name: /source 9/i })).toBeNull();
    expect(answer()).toHaveTextContent("Bogus [9].");

    await user.click(marker);
    expect(screen.getByRole("dialog", { name: /faq/i })).toHaveTextContent("Second source text.");
    await user.click(screen.getByRole("button", { name: /close/i }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("shows_sources_only_state_when_models_unavailable", async () => {
    const { fn, calls } = fakeStream();
    render(<ChatPanel streamChat={fn} />);
    await ask();
    calls[0]!.emit(
      { type: "route", tier: "none", model: "retrieval-only" },
      { type: "token", text: "[1] Install Guide > Setup\nRun make install." },
      { type: "citations", citations: CITES },
      { type: "done", message_id: "m1", session_id: "s1", truncated: false },
    );
    calls[0]!.finish();
    expect(await screen.findByText(/sources only - models unavailable/i)).toBeInTheDocument();
  });

  it("shows_truncated_notice", async () => {
    const { fn, calls } = fakeStream();
    render(<ChatPanel streamChat={fn} />);
    await ask();
    calls[0]!.emit(
      { type: "route", tier: "weak", model: "m" },
      { type: "token", text: "Long answer" },
      { type: "citations", citations: [] },
      { type: "done", message_id: "m1", session_id: "s1", truncated: true },
    );
    calls[0]!.finish();
    expect(await screen.findByText(/answer may be incomplete/i)).toBeInTheDocument();
  });

  it("stop_button_aborts_stream", async () => {
    const { fn, calls } = fakeStream();
    render(<ChatPanel streamChat={fn} />);
    const { user, box } = await ask();
    calls[0]!.emit({ type: "route", tier: "weak", model: "m" }, { type: "token", text: "Half" });

    const signal = calls[0]!.opts!.signal!;
    expect(signal.aborted).toBe(false);
    await user.click(screen.getByRole("button", { name: /stop/i }));

    expect(signal.aborted).toBe(true);
    await waitFor(() => expect(box).toBeEnabled());
    expect(answer()).toHaveTextContent("Half");
    expect(screen.getByText(/stopped/i)).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /stop/i })).not.toBeInTheDocument();
  });

  it("enter_sends_and_shift_enter_inserts_newline", async () => {
    const { fn, calls } = fakeStream();
    render(<ChatPanel streamChat={fn} />);
    const user = userEvent.setup();
    const box = screen.getByLabelText(/ask a question/i);
    await user.type(box, "line one");
    await user.keyboard("{Shift>}{Enter}{/Shift}");
    await user.type(box, "line two");
    expect(calls).toHaveLength(0);
    expect(box).toHaveValue("line one\nline two");
    await user.keyboard("{Enter}");
    expect(calls[0]!.message).toBe("line one\nline two");
  });

  it("does_not_send_blank_messages", async () => {
    const { fn, calls } = fakeStream();
    render(<ChatPanel streamChat={fn} />);
    await ask("   ");
    expect(calls).toHaveLength(0);
    expect(screen.getByRole("button", { name: /send/i })).toBeDisabled();
  });

  it("shows_cold_start_message_when_first_byte_is_slow", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const { fn, calls } = fakeStream();
      render(<ChatPanel streamChat={fn} coldStartMs={3000} />);
      await ask();
      expect(screen.queryByText(/waking up/i)).not.toBeInTheDocument();
      act(() => vi.advanceTimersByTime(3100));
      expect(screen.getByText(/waking up/i)).toBeInTheDocument();
      calls[0]!.emit({ type: "route", tier: "weak", model: "m" });
      expect(screen.queryByText(/waking up/i)).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("renders_model_markdown_safely", async () => {
    const { fn, calls } = fakeStream();
    render(<ChatPanel streamChat={fn} />);
    await ask();
    calls[0]!.emit(
      { type: "route", tier: "weak", model: "m" },
      {
        type: "token",
        text:
          "**Bold** [ok](https://example.com/a) [bad](javascript:alert(1)) " +
          '[rel](/admin) <img src=x onerror="alert(1)"> <b>raw</b> ![pic](https://t.example/p.png)',
      },
      { type: "citations", citations: [] },
      { type: "done", message_id: "m1", session_id: "s1", truncated: false },
    );
    calls[0]!.finish();
    const el = answer();
    expect(el.querySelector("strong")).toHaveTextContent("Bold");
    const links = Array.from(el.querySelectorAll("a"));
    expect(links.map((a) => a.getAttribute("href"))).toEqual(["https://example.com/a"]);
    expect(links[0]).toHaveAttribute("rel", "noopener noreferrer");
    expect(links[0]).toHaveAttribute("target", "_blank");
    expect(el).toHaveTextContent("bad");
    expect(el.querySelector("img")).toBeNull();
    expect(el.querySelector("b")).toBeNull();
    // raw HTML is shown as inert text, never parsed into elements or handlers
    expect(el).toHaveTextContent("<b>raw</b>");
    const attrs = Array.from(el.querySelectorAll("*")).flatMap((n) =>
      Array.from(n.attributes).map((a) => `${a.name}=${a.value}`),
    );
    expect(attrs.filter((a) => /^on|javascript:/i.test(a))).toEqual([]);
  });
});
