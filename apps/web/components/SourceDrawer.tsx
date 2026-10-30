"use client";

import { useEffect, useId, useRef } from "react";

import { headingLabel } from "@/components/CitationList";
import type { Citation } from "@/lib/sse";

interface Props {
  citation: Citation;
  index: number;
  onClose: () => void;
}

const FOCUSABLE = 'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])';

/**
 * Modal side panel with one source's details. Focus moves to the close button on open,
 * Tab stays inside, Escape or the backdrop closes it and focus returns to the opener.
 * The snippet is untrusted document text and is rendered as plain text only.
 */
export default function SourceDrawer({ citation, index, onClose }: Props) {
  const titleId = useId();
  const panelRef = useRef<HTMLDivElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const onCloseRef = useRef(onClose);

  useEffect(() => {
    onCloseRef.current = onClose;
  }, [onClose]);

  useEffect(() => {
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    closeRef.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        onCloseRef.current();
        return;
      }
      if (e.key !== "Tab" || !panelRef.current) return;
      const items = Array.from(panelRef.current.querySelectorAll<HTMLElement>(FOCUSABLE));
      const first = items[0];
      const last = items.at(-1);
      if (!first || !last) return;
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    };
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("keydown", onKey);
      if (opener?.isConnected) opener.focus();
    };
  }, []);

  const heading = headingLabel(citation);
  return (
    <div className="fixed inset-0 z-40 flex justify-end">
      <div className="absolute inset-0 bg-slate-900/40" aria-hidden="true" onClick={onClose} />
      <div
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        className="relative z-50 flex h-full w-full max-w-md flex-col overflow-y-auto bg-white p-5 shadow-xl dark:bg-slate-900"
      >
        <div className="flex items-start justify-between gap-3">
          <div className="min-w-0">
            <p className="font-mono text-xs text-slate-500 dark:text-slate-400">Source [{index + 1}]</p>
            <h2 id={titleId} className="text-lg font-semibold text-slate-900 dark:text-slate-100">
              {citation.title || "Untitled"}
            </h2>
            {heading && <p className="mt-0.5 text-sm text-slate-600 dark:text-slate-300">{heading}</p>}
          </div>
          <button
            ref={closeRef}
            type="button"
            onClick={onClose}
            aria-label="Close source"
            className="rounded-md p-1.5 text-slate-500 hover:bg-slate-100 hover:text-slate-900 focus-visible:outline-2 focus-visible:outline-indigo-600 dark:hover:bg-slate-800 dark:hover:text-slate-100"
          >
            <span aria-hidden="true" className="block text-xl leading-none">×</span>
          </button>
        </div>
        <blockquote className="mt-4 whitespace-pre-wrap break-words rounded-md border-l-4 border-indigo-300 bg-slate-50 p-3 text-sm leading-relaxed text-slate-800 dark:border-indigo-700 dark:bg-slate-800 dark:text-slate-200">
          {citation.snippet}
        </blockquote>
        <dl className="mt-4 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-xs text-slate-600 dark:text-slate-400">
          <dt className="font-medium">Document</dt>
          <dd className="break-all font-mono">{citation.doc_id}</dd>
          <dt className="font-medium">Chunk</dt>
          <dd className="break-all font-mono">{citation.chunk_id}</dd>
        </dl>
      </div>
    </div>
  );
}
