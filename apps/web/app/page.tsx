"use client";

import { useRouter } from "next/navigation";
import { useEffect } from "react";

import ChatPanel from "@/components/ChatPanel";
import { clearAuth, onUnauthorized, useAuth } from "@/lib/auth";

export default function ChatPage() {
  const router = useRouter();
  const auth = useAuth();

  // route guard: no token (or the API rejected it) -> sign in
  useEffect(() => {
    if (auth === null) router.replace("/login");
  }, [auth, router]);
  useEffect(() => onUnauthorized(() => router.replace("/login")), [router]);

  if (!auth) {
    return (
      <main className="flex min-h-dvh items-center justify-center text-sm text-slate-500" aria-busy="true">
        Loading…
      </main>
    );
  }

  const signOut = () => {
    clearAuth();
    router.replace("/login");
  };

  return (
    <div className="flex h-dvh flex-col">
      <header className="flex items-center justify-between gap-3 border-b border-slate-200 bg-white px-4 py-2.5 dark:border-slate-800 dark:bg-slate-950">
        <h1 className="text-base font-semibold">DocAIRAG</h1>
        <div className="flex items-center gap-3 text-sm">
          <span
            className={
              auth.role === "owner"
                ? "rounded-full bg-indigo-100 px-2.5 py-0.5 text-xs font-medium text-indigo-800 dark:bg-indigo-900/50 dark:text-indigo-200"
                : "rounded-full bg-emerald-100 px-2.5 py-0.5 text-xs font-medium text-emerald-800 dark:bg-emerald-900/50 dark:text-emerald-200"
            }
          >
            {auth.role === "owner" ? "Owner" : "Demo mode"}
          </span>
          <button
            type="button"
            onClick={signOut}
            className="rounded-md px-2 py-1 text-slate-600 hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-indigo-600 dark:text-slate-300 dark:hover:bg-slate-800"
          >
            Sign out
          </button>
        </div>
      </header>
      <main className="flex min-h-0 flex-1 flex-col">
        <ChatPanel />
      </main>
    </div>
  );
}
