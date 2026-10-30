"use client";

import type { Citation } from "@/lib/sse";

interface Props {
  citations: Citation[];
  onSelect: (index: number) => void;
}

export function headingLabel(c: Citation): string {
  return c.heading_path.join(" › ");
}

/** Numbered sources for one answer; `[n]` in the answer refers to item n. */
export default function CitationList({ citations, onSelect }: Props) {
  if (citations.length === 0) return null;
  return (
    <ol aria-label="Sources" className="mt-3 flex flex-col gap-1.5 border-t border-slate-200 pt-3 dark:border-slate-700">
      {citations.map((c, i) => (
        <li key={`${c.chunk_id}-${i}`}>
          <button
            type="button"
            onClick={() => onSelect(i)}
            className="flex w-full items-baseline gap-2 rounded-md px-2 py-1.5 text-left text-sm hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-indigo-600 dark:hover:bg-slate-800"
          >
            <span className="shrink-0 font-mono text-xs text-slate-500 dark:text-slate-400">[{i + 1}]</span>
            <span className="min-w-0">
              <span className="font-medium text-slate-900 dark:text-slate-100">{c.title || "Untitled"}</span>
              {c.heading_path.length > 0 && (
                <span className="block truncate text-xs text-slate-500 dark:text-slate-400">{headingLabel(c)}</span>
              )}
            </span>
          </button>
        </li>
      ))}
    </ol>
  );
}
