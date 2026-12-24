"use client";

import { useCallback, useState } from "react";

import AppHeader from "@/components/AppHeader";
import DocumentTable from "@/components/DocumentTable";
import UploadForm from "@/components/UploadForm";
import { useRequireAuth } from "@/lib/useRequireAuth";

export default function LibraryPage() {
  const { auth, signOut } = useRequireAuth();
  const [reloadKey, setReloadKey] = useState(0);
  const reload = useCallback(() => setReloadKey((k) => k + 1), []);

  if (!auth) {
    return (
      <main className="flex min-h-dvh items-center justify-center text-sm text-slate-500" aria-busy="true">
        Loading…
      </main>
    );
  }

  const owner = auth.role === "owner";

  return (
    <div className="flex min-h-dvh flex-col">
      <AppHeader role={auth.role} current="/library" onSignOut={signOut} />
      <main className="mx-auto flex w-full max-w-5xl flex-col gap-6 px-4 py-6">
        <div>
          <h1 className="text-xl font-semibold">Library</h1>
          <p className="mt-1 text-sm text-slate-600 dark:text-slate-400">
            {owner
              ? "Upload files or add web pages. New documents become searchable once processing finishes."
              : "The demo uses a fixed sample collection about how CiteRoute works. It is read-only."}
          </p>
        </div>
        <UploadForm role={auth.role} onAdded={reload} />
        <DocumentTable role={auth.role} reloadKey={reloadKey} />
      </main>
    </div>
  );
}
