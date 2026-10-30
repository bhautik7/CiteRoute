/** Display helpers for the document library: labels and friendly error messages. */

import { ApiError, type DocumentInfo, type DocumentStatus } from "@/lib/api";

/** Extensions the API's parsers accept (app/ingest/parsers.py SUPPORTED_EXTENSIONS). */
export const SUPPORTED_EXTENSIONS = [".pdf", ".docx", ".md", ".markdown", ".html", ".htm", ".txt"];
const SUPPORTED_LIST = "PDF, DOCX, Markdown, HTML or plain text";

export const STATUS_LABEL: Record<DocumentStatus, string> = {
  pending: "Pending",
  processing: "Processing",
  ready: "Ready",
  failed: "Failed",
};

export function isActive(doc: DocumentInfo): boolean {
  return doc.status === "pending" || doc.status === "processing";
}

export function extensionOf(name: string): string {
  const dot = name.lastIndexOf(".");
  return dot > 0 ? name.slice(dot).toLowerCase() : "";
}

export function isSupportedFile(name: string): boolean {
  return SUPPORTED_EXTENSIONS.includes(extensionOf(name));
}

/** "URL" for fetched pages, else the file extension ("PDF", "MD"), else "File". */
export function typeLabel(doc: DocumentInfo): string {
  if (doc.source_type === "url") return "URL";
  const ext = extensionOf(doc.source_uri ?? "");
  return ext ? ext.slice(1).toUpperCase() : "File";
}

/**
 * A short, generic reason for a failed document. The stored error can carry parser or
 * library text, so it is matched against known causes and never shown verbatim.
 */
export function failureReason(error: string | null): string {
  const e = error ?? "";
  if (/no extractable text/i.test(e)) return "No readable text found";
  if (/password-protected/i.test(e)) return "File is password-protected";
  if (/^could not (parse|open)|does not look like text|unsupported file type/i.test(e))
    return "Couldn’t read this file";
  if (/embedding/i.test(e)) return "Embedding service error";
  if (/vector store/i.test(e)) return "Search index error";
  if (/queue/i.test(e)) return "Couldn’t start processing";
  if (/missing from storage|not stored/i.test(e)) return "Original file is missing";
  return "Processing failed";
}

function megabytes(detail: string | undefined): string | null {
  const bytes = Number(detail?.match(/(\d+)-byte/)?.[1]);
  if (!Number.isFinite(bytes) || bytes <= 0) return null;
  return `${Math.round((bytes / 1_000_000) * 10) / 10} MB`;
}

export type DocumentAction = "list" | "upload" | "url" | "delete";

/** A friendly message for a failed library request. Server text is never shown as-is. */
export function documentErrorText(err: unknown, action: DocumentAction): string {
  if (!(err instanceof ApiError)) {
    return "Couldn’t reach the server. Check your connection and try again.";
  }
  switch (err.status) {
    case 401:
      return "Your session has expired. Please sign in again.";
    case 403:
      return "The demo library is read-only. Sign in as the owner to change documents.";
    case 404:
      return action === "delete" ? "That document was already deleted." : "Not found.";
    case 413: {
      const limit = megabytes(err.detail);
      return limit ? `That file is too large (the limit is ${limit}).` : "That file is too large.";
    }
    case 415:
      return `Unsupported file type. Upload ${SUPPORTED_LIST}.`;
    case 422:
      return action === "url"
        ? "Enter a valid http(s) URL."
        : "That upload couldn’t be read. Choose the file again and retry.";
    case 429:
      return "Too many requests. Wait a moment and try again.";
  }
  if (action === "url") {
    if (err.status === 400) {
      return "That URL can’t be added. Only pages on public http(s) addresses are allowed, and only HTML, PDF, Markdown or plain text.";
    }
    if (err.status === 502) return "Couldn’t fetch that page. Check the address and try again.";
  }
  if (action === "list") return "Couldn’t refresh the library. Retrying…";
  return "The server had a problem. Please try again.";
}
