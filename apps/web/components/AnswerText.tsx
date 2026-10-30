"use client";

import { createContext, useContext, useMemo, type ReactNode } from "react";
import Markdown, { type Components } from "react-markdown";

import type { Citation } from "@/lib/sse";

/**
 * Model output rendered as Markdown, safely: no raw HTML (shown as inert text), no
 * images, and links only to http(s) URLs, opened with rel="noopener noreferrer".
 * `[n]` markers become buttons for citation n (1-based) once the citations are known.
 */

const CITE_PREFIX = "#cite-";
const MARKER = /\[(\d{1,3})\]/g;

interface MdNode {
  type: string;
  value?: string;
  url?: string;
  children?: MdNode[];
}

function splitMarkers(value: string): MdNode[] {
  const out: MdNode[] = [];
  let last = 0;
  for (const m of value.matchAll(MARKER)) {
    const at = m.index ?? 0;
    if (at > last) out.push({ type: "text", value: value.slice(last, at) });
    out.push({ type: "link", url: `${CITE_PREFIX}${m[1]}`, children: [{ type: "text", value: m[0] }] });
    last = at + m[0].length;
  }
  if (last < value.length) out.push({ type: "text", value: value.slice(last) });
  return out;
}

function transform(node: MdNode): void {
  if (!node.children) return;
  const merged: MdNode[] = [];
  for (const child of node.children) {
    // raw HTML is never rendered as markup: keep it visible as plain text
    const c = child.type === "html" ? { type: "text", value: child.value ?? "" } : child;
    const prev = merged.at(-1);
    if (c.type === "text" && prev?.type === "text") prev.value = (prev.value ?? "") + (c.value ?? "");
    else merged.push(c);
  }
  const next: MdNode[] = [];
  for (const child of merged) {
    if (child.type === "text") next.push(...splitMarkers(child.value ?? ""));
    else {
      if (child.type !== "link" && child.type !== "linkReference") transform(child);
      next.push(child);
    }
  }
  node.children = next;
}

function remarkSafeCitations() {
  return (tree: MdNode) => transform(tree);
}

function safeUrl(url: string): string | null {
  if (/^#cite-\d{1,3}$/.test(url)) return url;
  try {
    const parsed = new URL(url);
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.href : null;
  } catch {
    return null; // relative or malformed
  }
}

interface CiteContext {
  citations: Citation[];
  onCite: (index: number) => void;
}

const Cites = createContext<CiteContext>({ citations: [], onCite: () => {} });

function CiteButton({ n, children }: { n: number; children: ReactNode }) {
  const { citations, onCite } = useContext(Cites);
  const cite = citations[n - 1];
  if (!cite) return <>{children}</>;
  return (
    <button
      type="button"
      className="ml-0.5 rounded px-0.5 align-baseline text-sm font-medium text-indigo-700 underline decoration-dotted underline-offset-2 hover:bg-indigo-50 focus-visible:outline-2 focus-visible:outline-indigo-600 dark:text-indigo-300 dark:hover:bg-indigo-950"
      aria-label={`Source ${n}: ${cite.title || "Untitled"}`}
      onClick={() => onCite(n - 1)}
    >
      {children}
    </button>
  );
}

// Module-level (stable identity): a new components map per render would remount every
// link and marker on each streamed token.
const COMPONENTS: Components = {
  a({ href, children }) {
    if (href?.startsWith(CITE_PREFIX)) {
      return <CiteButton n={Number(href.slice(CITE_PREFIX.length))}>{children}</CiteButton>;
    }
    if (!href) return <span>{children}</span>;
    return (
      <a href={href} target="_blank" rel="noopener noreferrer" className="text-indigo-700 underline dark:text-indigo-300">
        {children}
      </a>
    );
  },
  img({ alt }) {
    return alt ? <span>{alt}</span> : null;
  },
};

const REMARK_PLUGINS = [remarkSafeCitations];

interface Props {
  text: string;
  citations: Citation[];
  onCite: (index: number) => void;
}

export default function AnswerText({ text, citations, onCite }: Props) {
  const value = useMemo(() => ({ citations, onCite }), [citations, onCite]);
  return (
    <Cites.Provider value={value}>
      <div className="answer-markdown space-y-3 break-words">
        <Markdown remarkPlugins={REMARK_PLUGINS} urlTransform={safeUrl} components={COMPONENTS}>
          {text}
        </Markdown>
      </div>
    </Cites.Provider>
  );
}
