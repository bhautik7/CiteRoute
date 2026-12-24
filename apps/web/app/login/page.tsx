"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState, type FormEvent } from "react";

import { ApiError, demoLogin, login } from "@/lib/api";
import { setAuth, useAuth, type Role } from "@/lib/auth";

const COLD_START_MS = 3000;

function problemText(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.status === 401) return "Wrong password.";
    if (err.status === 429) return "Too many attempts. Wait a moment and try again.";
    return "Sign-in is unavailable right now. Please try again.";
  }
  return "Couldn’t reach the server. Check your connection and try again.";
}

export default function LoginPage() {
  const router = useRouter();
  const auth = useAuth();
  const [password, setPassword] = useState("");
  const [pending, setPending] = useState<Role | null>(null);
  const [slow, setSlow] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const passwordRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (auth) router.replace("/");
  }, [auth, router]);

  const run = async (role: Role, getToken: () => Promise<string>) => {
    setPending(role);
    setError(null);
    setSlow(false);
    const timer = setTimeout(() => setSlow(true), COLD_START_MS);
    try {
      const token = await getToken();
      setPassword("");
      setAuth(token, role);
      router.replace("/");
    } catch (err) {
      setError(problemText(err));
      if (role === "owner") passwordRef.current?.focus();
    } finally {
      clearTimeout(timer);
      setSlow(false);
      setPending(null);
    }
  };

  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (!password || pending) return;
    void run("owner", () => login(password));
  };

  return (
    <main className="flex min-h-dvh items-center justify-center px-4">
      <div className="w-full max-w-sm rounded-2xl border border-slate-200 bg-white p-6 shadow-sm dark:border-slate-800 dark:bg-slate-900">
        <h1 className="text-xl font-semibold">CiteRoute</h1>
        <p className="mt-1 text-sm text-slate-600 dark:text-slate-400">
          Ask questions about documents and get answers with cited sources.
        </p>

        <form onSubmit={onSubmit} className="mt-6 flex flex-col gap-3">
          <label htmlFor="password" className="text-sm font-medium">
            Owner password
          </label>
          <input
            id="password"
            ref={passwordRef}
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            disabled={pending !== null}
            className="rounded-lg border border-slate-300 bg-white px-3 py-2 focus:border-indigo-500 focus:outline-none focus:ring-2 focus:ring-indigo-500/30 disabled:bg-slate-100 dark:border-slate-700 dark:bg-slate-950 dark:disabled:bg-slate-800"
          />
          <button
            type="submit"
            disabled={!password || pending !== null}
            className="rounded-lg bg-indigo-600 px-4 py-2 font-medium text-white hover:bg-indigo-700 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-600 disabled:cursor-not-allowed disabled:bg-indigo-300 dark:disabled:bg-indigo-900"
          >
            {pending === "owner" ? "Signing in…" : "Sign in"}
          </button>
        </form>

        <div className="my-5 flex items-center gap-3 text-xs text-slate-400">
          <span className="h-px flex-1 bg-slate-200 dark:bg-slate-700" />
          or
          <span className="h-px flex-1 bg-slate-200 dark:bg-slate-700" />
        </div>

        <button
          type="button"
          onClick={() => void run("demo", demoLogin)}
          disabled={pending !== null}
          className="w-full rounded-lg border border-slate-300 px-4 py-2 font-medium hover:bg-slate-50 focus-visible:outline-2 focus-visible:outline-indigo-600 disabled:cursor-not-allowed disabled:opacity-60 dark:border-slate-700 dark:hover:bg-slate-800"
        >
          {pending === "demo" ? "Starting demo…" : "Try the demo"}
        </button>
        <p className="mt-2 text-xs text-slate-500 dark:text-slate-400">
          The demo uses a sample document collection; your questions stay private to this tab.
        </p>

        <div aria-live="polite" className="mt-4 min-h-5 text-sm">
          {error && (
            <p role="alert" className="text-red-700 dark:text-red-300">
              {error}
            </p>
          )}
          {slow && !error && (
            <p className="text-slate-500 dark:text-slate-400">
              Waking up the server - the free tier sleeps when idle, this can take up to a minute…
            </p>
          )}
        </div>
      </div>
    </main>
  );
}
