"use client";

import { useRef, useState, type FormEvent } from "react";

import {
  ingestUrl as defaultIngestUrl,
  uploadDocument as defaultUploadDocument,
  type DocumentInfo,
  type IngestResult,
} from "@/lib/api";
import type { Role } from "@/lib/auth";
import { SUPPORTED_EXTENSIONS, documentErrorText, isSupportedFile } from "@/lib/documents";

interface Props {
  role: Role;
  /** Called with each document the API accepted (new or already present). */
  onAdded?: (doc: DocumentInfo) => void;
  /** Injected in tests; default to the real API client. */
  uploadDocument?: (file: File) => Promise<IngestResult>;
  ingestUrl?: (url: string) => Promise<IngestResult>;
}

type Busy = "file" | "url" | null;

const inputClass =
  "min-w-0 flex-1 rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-indigo-500 focus:outline-none focus:ring-2 focus:ring-indigo-500/30 disabled:bg-slate-100 dark:border-slate-700 dark:bg-slate-950 dark:disabled:bg-slate-800";
const buttonClass =
  "rounded-lg bg-indigo-600 px-4 py-2 text-sm font-medium text-white hover:bg-indigo-700 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-600 disabled:cursor-not-allowed disabled:bg-indigo-300 dark:disabled:bg-indigo-900";

function addedText(result: IngestResult, what: string): string {
  return result.created
    ? `Added “${what}”. It will be searchable once processing finishes.`
    : `“${what}” is already in the library.`;
}

/** File upload + URL ingest. Owner only: renders nothing for the read-only demo role. */
export default function UploadForm({
  role,
  onAdded,
  uploadDocument = defaultUploadDocument,
  ingestUrl = defaultIngestUrl,
}: Props) {
  const [file, setFile] = useState<File | null>(null);
  const [url, setUrl] = useState("");
  const [busy, setBusy] = useState<Busy>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  if (role !== "owner") return null;

  const run = async (kind: "file" | "url", label: string, call: () => Promise<IngestResult>) => {
    setBusy(kind);
    setError(null);
    setNotice(null);
    try {
      const result = await call();
      setNotice(addedText(result, label));
      onAdded?.(result.document);
      if (kind === "file") {
        setFile(null);
        if (fileRef.current) fileRef.current.value = "";
      } else {
        setUrl("");
      }
    } catch (err) {
      setError(documentErrorText(err, kind === "file" ? "upload" : "url"));
    } finally {
      setBusy(null);
    }
  };

  const onUpload = (e: FormEvent) => {
    e.preventDefault();
    if (!file || busy) return;
    if (!isSupportedFile(file.name)) {
      setNotice(null);
      setError("Unsupported file type. Upload PDF, DOCX, Markdown, HTML or plain text.");
      return;
    }
    const chosen = file;
    void run("file", chosen.name, () => uploadDocument(chosen));
  };

  const onIngest = (e: FormEvent) => {
    e.preventDefault();
    const target = url.trim();
    if (!target || busy) return;
    void run("url", target, () => ingestUrl(target));
  };

  return (
    <section
      aria-labelledby="add-heading"
      className="flex flex-col gap-4 rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-900"
    >
      <h2 id="add-heading" className="text-sm font-semibold">
        Add documents
      </h2>

      <form onSubmit={onUpload} className="flex flex-col gap-2">
        <label htmlFor="upload-file" className="text-sm font-medium">
          Choose a file
          <span className="ml-1 font-normal text-slate-500 dark:text-slate-400">
            (PDF, DOCX, Markdown, HTML or text)
          </span>
        </label>
        <div className="flex flex-col gap-2 sm:flex-row">
          <input
            id="upload-file"
            ref={fileRef}
            type="file"
            accept={SUPPORTED_EXTENSIONS.join(",")}
            onChange={(e) => setFile(e.target.files?.[0] ?? null)}
            disabled={busy !== null}
            className={`${inputClass} file:mr-3 file:rounded-md file:border-0 file:bg-slate-100 file:px-3 file:py-1 file:text-sm dark:file:bg-slate-800 dark:file:text-slate-200`}
          />
          <button type="submit" disabled={!file || busy !== null} className={buttonClass}>
            {busy === "file" ? "Uploading…" : "Upload"}
          </button>
        </div>
      </form>

      <form onSubmit={onIngest} className="flex flex-col gap-2">
        <label htmlFor="ingest-url" className="text-sm font-medium">
          Page URL
        </label>
        <div className="flex flex-col gap-2 sm:flex-row">
          <input
            id="ingest-url"
            type="url"
            inputMode="url"
            placeholder="https://example.com/article"
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            disabled={busy !== null}
            className={inputClass}
          />
          <button type="submit" disabled={!url.trim() || busy !== null} className={buttonClass}>
            {busy === "url" ? "Fetching…" : "Add URL"}
          </button>
        </div>
      </form>

      <div aria-live="polite" className="min-h-5 text-sm">
        {error && (
          <p role="alert" className="text-red-700 dark:text-red-300">
            {error}
          </p>
        )}
        {notice && !error && (
          <p role="status" className="text-emerald-700 dark:text-emerald-300">
            {notice}
          </p>
        )}
      </div>
    </section>
  );
}
