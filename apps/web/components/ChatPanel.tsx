"use client";

import { useCallback, useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from "react";

import AnswerText from "@/components/AnswerText";
import CitationList from "@/components/CitationList";
import SourceDrawer from "@/components/SourceDrawer";
import { ApiError, streamChat as defaultStreamChat, type StreamChatFn } from "@/lib/api";
import type { ChatEvent, Citation, ErrorCode } from "@/lib/sse";

type Problem = ErrorCode | "network" | "http" | "session_not_found" | "unauthorized";
type Status = "streaming" | "complete" | "truncated" | "interrupted" | "stopped" | "error";

interface UserMessage {
  id: string;
  role: "user";
  text: string;
}

interface AssistantMessage {
  id: string;
  role: "assistant";
  text: string;
  status: Status;
  route?: { tier: string; model: string };
  citations: Citation[];
  problem?: Problem;
}

type Message = UserMessage | AssistantMessage;
type Phase = "idle" | "connecting" | "waiting" | "streaming";

const PROBLEM_TEXT: Record<Problem, string> = {
  retrieval_failed: "Couldn’t search your documents right now. Please try again.",
  llm_unavailable: "The language models are unavailable right now. Please try again shortly.",
  llm_stream_interrupted: "The connection to the model was interrupted - answer may be incomplete.",
  internal_error: "Something went wrong on our side. Please try again.",
  network: "Couldn’t reach the server. Check your connection and try again.",
  http: "The server could not handle this request. Please try again.",
  session_not_found: "This chat no longer exists. Your next question starts a new chat.",
  unauthorized: "Your session has expired. Please sign in again.",
};

let nextId = 0;
const newId = () => `m${++nextId}`;

function isAbort(err: unknown): boolean {
  return err instanceof DOMException && err.name === "AbortError";
}

interface Props {
  /** Injected in tests; defaults to the real `POST /chat/stream` client. */
  streamChat?: StreamChatFn;
  /** Show the "waking up the server" note when the first byte takes longer than this. */
  coldStartMs?: number;
}

export default function ChatPanel({ streamChat = defaultStreamChat, coldStartMs = 3000 }: Props) {
  const [messages, setMessages] = useState<Message[]>([]);
  const [draft, setDraft] = useState("");
  const [phase, setPhase] = useState<Phase>("idle");
  const [slow, setSlow] = useState(false);
  const [source, setSource] = useState<{ citation: Citation; index: number } | null>(null);
  const sessionId = useRef<string | undefined>(undefined);
  const abortRef = useRef<AbortController | null>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const endRef = useRef<HTMLDivElement>(null);
  const busy = phase !== "idle";

  useEffect(() => {
    if (!busy) inputRef.current?.focus();
  }, [busy]);

  useEffect(() => {
    endRef.current?.scrollIntoView?.({ block: "end" });
  }, [messages]);

  // abort an in-flight answer when the panel goes away (navigation, sign-out)
  useEffect(() => () => abortRef.current?.abort(), []);

  const update = useCallback((id: string, fn: (m: AssistantMessage) => AssistantMessage) => {
    setMessages((all) => all.map((m) => (m.id === id && m.role === "assistant" ? fn(m) : m)));
  }, []);

  const send = useCallback(
    async (raw: string) => {
      const text = raw.trim();
      if (!text || abortRef.current) return;
      const controller = new AbortController();
      abortRef.current = controller;
      const answerId = newId();
      setMessages((all) => [
        ...all,
        { id: newId(), role: "user", text },
        { id: answerId, role: "assistant", text: "", status: "streaming", citations: [] },
      ]);
      setDraft("");
      setPhase("connecting");
      setSlow(false);
      const timer = setTimeout(() => setSlow(true), coldStartMs);
      const firstByte = () => {
        clearTimeout(timer);
        setSlow(false);
      };

      const onEvent = (e: ChatEvent) => {
        firstByte();
        setPhase("streaming");
        switch (e.type) {
          case "route":
            update(answerId, (m) => ({ ...m, route: { tier: e.tier, model: e.model } }));
            break;
          case "token":
            update(answerId, (m) => ({ ...m, text: m.text + e.text }));
            break;
          case "citations":
            update(answerId, (m) => ({ ...m, citations: e.citations }));
            break;
          case "done":
            sessionId.current = e.session_id;
            update(answerId, (m) => ({ ...m, status: e.truncated ? "truncated" : "complete" }));
            break;
          case "error":
            update(answerId, (m) => ({
              ...m,
              status: e.code === "llm_stream_interrupted" && m.text ? "interrupted" : "error",
              problem: e.code,
            }));
            break;
        }
      };

      try {
        await streamChat(text, sessionId.current, onEvent, {
          signal: controller.signal,
          onOpen: () => {
            firstByte();
            setPhase((p) => (p === "connecting" ? "waiting" : p));
          },
          onSessionId: (id) => {
            sessionId.current = id;
          },
        });
        // the stream ended without done/error: the connection dropped mid-answer
        update(answerId, (m) =>
          m.status === "streaming" ? { ...m, status: m.text ? "interrupted" : "error", problem: m.text ? undefined : "network" } : m,
        );
      } catch (err) {
        let status: Status = "error";
        let problem: Problem | undefined = "network";
        if (isAbort(err)) {
          status = "stopped";
          problem = undefined;
        } else if (err instanceof ApiError) {
          if (err.status === 401) problem = "unauthorized";
          else if (err.status === 404) {
            problem = "session_not_found";
            sessionId.current = undefined;
          } else problem = "http";
        }
        update(answerId, (m) => (m.status === "streaming" ? { ...m, status, problem } : m));
      } finally {
        clearTimeout(timer);
        abortRef.current = null;
        setSlow(false);
        setPhase("idle");
      }
    },
    [coldStartMs, streamChat, update],
  );

  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    void send(draft);
  };

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      void send(draft);
    }
  };

  const newChat = () => {
    abortRef.current?.abort();
    sessionId.current = undefined;
    setMessages([]);
    setSource(null);
  };

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div
        role="log"
        aria-live="polite"
        aria-busy={busy}
        aria-label="Conversation"
        className="min-h-0 flex-1 overflow-y-auto px-4 py-6"
      >
        <div className="mx-auto flex max-w-3xl flex-col gap-5">
          {messages.length === 0 && (
            <div className="mt-16 text-center text-slate-500 dark:text-slate-400">
              <p className="text-lg font-medium text-slate-700 dark:text-slate-200">Ask anything about your documents</p>
              <p className="mt-1 text-sm">Answers cite their sources; click a [n] marker or a source to read it.</p>
            </div>
          )}
          {messages.map((m) =>
            m.role === "user" ? (
              <div key={m.id} className="self-end whitespace-pre-wrap rounded-2xl bg-indigo-600 px-4 py-2.5 text-white sm:max-w-[80%]">
                <span className="sr-only">You: </span>
                {m.text}
              </div>
            ) : (
              <AssistantBubble
                key={m.id}
                message={m}
                phase={m.status === "streaming" ? phase : "idle"}
                slow={m.status === "streaming" && slow}
                onCite={(index) => {
                  const citation = m.citations[index];
                  if (citation) setSource({ citation, index });
                }}
              />
            ),
          )}
          <div ref={endRef} />
        </div>
      </div>

      <form onSubmit={onSubmit} className="border-t border-slate-200 bg-white px-4 py-3 dark:border-slate-800 dark:bg-slate-950">
        <div className="mx-auto flex max-w-3xl items-end gap-2">
          <label htmlFor="chat-input" className="sr-only">
            Ask a question
          </label>
          <textarea
            id="chat-input"
            ref={inputRef}
            rows={2}
            value={draft}
            maxLength={4000}
            disabled={busy}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={onKeyDown}
            placeholder={busy ? "Answering…" : "Ask a question (Enter to send, Shift+Enter for a new line)"}
            className="min-h-11 flex-1 resize-none rounded-xl border border-slate-300 bg-white px-3 py-2 text-slate-900 placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none focus:ring-2 focus:ring-indigo-500/30 disabled:bg-slate-100 disabled:text-slate-500 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100 dark:disabled:bg-slate-800"
          />
          {busy ? (
            <button
              type="button"
              onClick={() => abortRef.current?.abort()}
              className="h-11 rounded-xl border border-slate-300 px-4 font-medium text-slate-700 hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-indigo-600 dark:border-slate-600 dark:text-slate-200 dark:hover:bg-slate-800"
            >
              Stop
            </button>
          ) : (
            <button
              type="submit"
              disabled={!draft.trim()}
              className="h-11 rounded-xl bg-indigo-600 px-4 font-medium text-white hover:bg-indigo-700 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-600 disabled:cursor-not-allowed disabled:bg-indigo-300 dark:disabled:bg-indigo-900"
            >
              Send
            </button>
          )}
        </div>
        <div className="mx-auto mt-2 flex max-w-3xl justify-end">
          <button
            type="button"
            onClick={newChat}
            disabled={messages.length === 0}
            className="text-xs text-slate-500 underline-offset-2 hover:underline disabled:invisible dark:text-slate-400"
          >
            New chat
          </button>
        </div>
      </form>

      {source && <SourceDrawer citation={source.citation} index={source.index} onClose={() => setSource(null)} />}
    </div>
  );
}

function AssistantBubble({
  message: m,
  phase,
  slow,
  onCite,
}: {
  message: AssistantMessage;
  phase: Phase;
  slow: boolean;
  onCite: (index: number) => void;
}) {
  const sourcesOnly = m.route?.tier === "none" && m.route.model === "retrieval-only";
  const incomplete = m.status === "truncated" || m.status === "interrupted" || m.status === "stopped";
  return (
    <div
      data-testid="assistant-message"
      className="rounded-2xl border border-slate-200 bg-white px-4 py-3 text-slate-900 shadow-sm dark:border-slate-800 dark:bg-slate-900 dark:text-slate-100"
    >
      <span className="sr-only">Assistant: </span>
      {m.route && (
        <div className="mb-2 flex flex-wrap items-center gap-2">
          {sourcesOnly ? (
            <span className="rounded-full bg-amber-100 px-2 py-0.5 text-xs font-medium text-amber-900 dark:bg-amber-900/40 dark:text-amber-200">
              Sources only - models unavailable
            </span>
          ) : (
            <span
              className="rounded-full bg-slate-100 px-2 py-0.5 font-mono text-xs text-slate-600 dark:bg-slate-800 dark:text-slate-300"
              title="Routing tier and the model that answered"
            >
              {m.route.tier} · {m.route.model}
            </span>
          )}
        </div>
      )}

      {m.status === "streaming" && !m.text && (
        <p className="text-sm text-slate-500 dark:text-slate-400">
          {slow
            ? "Waking up the server - the free tier sleeps when idle, this can take up to a minute…"
            : phase === "connecting"
              ? "Connecting…"
              : "Searching your documents…"}
        </p>
      )}

      {m.text && <AnswerText text={m.text} citations={m.citations} onCite={onCite} />}

      {m.status === "error" && m.problem && (
        <p role="alert" className="mt-2 rounded-md bg-red-50 px-3 py-2 text-sm text-red-800 dark:bg-red-950 dark:text-red-200">
          {PROBLEM_TEXT[m.problem]}
        </p>
      )}
      {incomplete && (
        <p className="mt-2 rounded-md bg-amber-50 px-3 py-2 text-sm text-amber-900 dark:bg-amber-950 dark:text-amber-200">
          {m.status === "stopped"
            ? "Stopped - the answer may be incomplete."
            : m.status === "interrupted"
              ? PROBLEM_TEXT.llm_stream_interrupted
              : "The model stopped early - answer may be incomplete."}
        </p>
      )}

      <CitationList citations={m.citations} onSelect={onCite} />
    </div>
  );
}
