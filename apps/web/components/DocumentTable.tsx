"use client";

import { useEffect, useState } from "react";

import {
  ApiError,
  deleteDocument as defaultDeleteDocument,
  listDocuments as defaultListDocuments,
  type DocumentInfo,
  type DocumentStatus,
} from "@/lib/api";
import type { Role } from "@/lib/auth";
import { STATUS_LABEL, documentErrorText, failureReason, isActive, typeLabel } from "@/lib/documents";

const MAX_BACKOFF_MS = 30_000;

const STATUS_STYLE: Record<DocumentStatus, string> = {
  pending: "bg-amber-100 text-amber-900 dark:bg-amber-900/40 dark:text-amber-200",
  processing: "bg-sky-100 text-sky-900 dark:bg-sky-900/40 dark:text-sky-200",
  ready: "bg-emerald-100 text-emerald-900 dark:bg-emerald-900/40 dark:text-emerald-200",
  failed: "bg-red-100 text-red-900 dark:bg-red-900/40 dark:text-red-200",
};

const dateFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });

function formatDate(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "" : dateFormat.format(d);
}

function isAbort(err: unknown): boolean {
  return err instanceof DOMException && err.name === "AbortError";
}

interface Props {
  role: Role;
  /** Injected in tests; default to the real API client. */
  listDocuments?: (signal?: AbortSignal) => Promise<DocumentInfo[]>;
  deleteDocument?: (id: string) => Promise<void>;
  /** Poll interval while any document is pending/processing. */
  pollMs?: number;
  /** Change it to reload now (e.g. after an upload). */
  reloadKey?: number;
}

export default function DocumentTable({
  role,
  listDocuments = defaultListDocuments,
  deleteDocument = defaultDeleteDocument,
  pollMs = 3000,
  reloadKey = 0,
}: Props) {
  const [docs, setDocs] = useState<DocumentInfo[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<string | null>(null);

  // Load, then keep polling only while something is still pending/processing. Errors
  // back off exponentially (capped); a 401 stops (the page redirects to sign-in).
  useEffect(() => {
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let controller: AbortController | undefined;
    let failures = 0;

    const load = async () => {
      timer = undefined;
      controller = new AbortController();
      try {
        const next = await listDocuments(controller.signal);
        if (cancelled) return;
        failures = 0;
        setDocs(next);
        setLoadError(null);
        if (next.some(isActive)) timer = setTimeout(load, pollMs);
      } catch (err) {
        if (cancelled || isAbort(err)) return;
        if (err instanceof ApiError && err.status === 401) return;
        failures += 1;
        setLoadError(documentErrorText(err, "list"));
        timer = setTimeout(load, Math.min(pollMs * 2 ** failures, MAX_BACKOFF_MS));
      }
    };
    void load();

    return () => {
      cancelled = true;
      if (timer !== undefined) clearTimeout(timer);
      controller?.abort();
    };
  }, [listDocuments, pollMs, reloadKey]);

  const remove = async (doc: DocumentInfo) => {
    if (deleting) return;
    if (!window.confirm(`Delete “${doc.title}”? Its chunks are removed from search.`)) return;
    setDeleting(doc.id);
    setActionError(null);
    try {
      await deleteDocument(doc.id);
      setDocs((all) => all?.filter((d) => d.id !== doc.id) ?? null);
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) {
        setDocs((all) => all?.filter((d) => d.id !== doc.id) ?? null);
      } else {
        setActionError(documentErrorText(err, "delete"));
      }
    } finally {
      setDeleting(null);
    }
  };

  const error = actionError ?? loadError;
  const owner = role === "owner";

  return (
    <section aria-labelledby="documents-heading" className="flex flex-col gap-3">
      <h2 id="documents-heading" className="text-sm font-semibold">
        Documents{docs ? ` (${docs.length})` : ""}
      </h2>

      {error && (
        <p
          role="alert"
          className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-800 dark:border-red-900 dark:bg-red-950/50 dark:text-red-200"
        >
          {error}
        </p>
      )}

      {docs === null ? (
        !loadError && (
          <p className="text-sm text-slate-500 dark:text-slate-400" aria-busy="true">
            Loading documents…
          </p>
        )
      ) : docs.length === 0 ? (
        <p className="rounded-lg border border-dashed border-slate-300 px-4 py-8 text-center text-sm text-slate-500 dark:border-slate-700 dark:text-slate-400">
          {owner ? "No documents yet. Upload a file or add a URL above." : "No documents in the demo library yet."}
        </p>
      ) : (
        <div className="overflow-x-auto rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900">
          <table className="w-full text-left text-sm">
            <thead className="border-b border-slate-200 text-xs uppercase tracking-wide text-slate-500 dark:border-slate-800 dark:text-slate-400">
              <tr>
                <th scope="col" className="px-3 py-2 font-medium">Title</th>
                <th scope="col" className="px-3 py-2 font-medium">Type</th>
                <th scope="col" className="px-3 py-2 font-medium">Status</th>
                <th scope="col" className="hidden px-3 py-2 font-medium sm:table-cell">Added</th>
                {owner && (
                  <th scope="col" className="px-3 py-2 font-medium">
                    <span className="sr-only">Actions</span>
                  </th>
                )}
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
              {docs.map((doc) => (
                <tr key={doc.id} className="align-top">
                  <td className="max-w-40 px-3 py-2 sm:max-w-xs">
                    <span className="block truncate font-medium" title={doc.title}>
                      {doc.title}
                    </span>
                    {doc.source_type === "url" && doc.source_uri && doc.source_uri !== doc.title && (
                      <span className="block truncate text-xs text-slate-500 dark:text-slate-400" title={doc.source_uri}>
                        {doc.source_uri}
                      </span>
                    )}
                  </td>
                  <td className="whitespace-nowrap px-3 py-2 text-xs text-slate-600 dark:text-slate-300">
                    {typeLabel(doc)}
                  </td>
                  <td className="whitespace-nowrap px-3 py-2">
                    <span className={`rounded-full px-2 py-0.5 text-xs font-medium ${STATUS_STYLE[doc.status]}`}>
                      {STATUS_LABEL[doc.status] ?? doc.status}
                    </span>
                    {doc.status === "failed" && (
                      <span className="mt-1 block whitespace-normal text-xs text-red-700 dark:text-red-300">
                        {failureReason(doc.error)}
                      </span>
                    )}
                  </td>
                  <td className="hidden whitespace-nowrap px-3 py-2 text-xs text-slate-600 dark:text-slate-300 sm:table-cell">
                    <time dateTime={doc.created_at}>{formatDate(doc.created_at)}</time>
                  </td>
                  {owner && (
                    <td className="whitespace-nowrap px-3 py-2 text-right">
                      <button
                        type="button"
                        onClick={() => void remove(doc)}
                        disabled={deleting !== null}
                        aria-label={`Delete ${doc.title}`}
                        className="rounded-md px-2 py-1 text-xs text-red-700 hover:bg-red-50 focus-visible:outline-2 focus-visible:outline-red-600 disabled:cursor-not-allowed disabled:opacity-50 dark:text-red-300 dark:hover:bg-red-950/50"
                      >
                        {deleting === doc.id ? "Deleting…" : "Delete"}
                      </button>
                    </td>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
