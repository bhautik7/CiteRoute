/**
 * Client auth state. The bearer token lives in sessionStorage only: it is scoped to
 * the tab and cleared when the tab closes, never written to localStorage, cookies or
 * URLs. The API is the authority; a 401 from it clears the token (see lib/api.ts).
 */

import { useMemo, useSyncExternalStore } from "react";

export type Role = "owner" | "demo";

export interface Auth {
  token: string;
  role: Role;
}

const KEY = "docairag.auth";

type Listener = () => void;
const changeListeners = new Set<Listener>();
const unauthorizedListeners = new Set<Listener>();

function storage(): Storage | null {
  try {
    return typeof window === "undefined" ? null : window.sessionStorage;
  } catch {
    return null; // storage disabled (privacy mode, sandboxed frame)
  }
}

export function getAuth(): Auth | null {
  try {
    const raw = storage()?.getItem(KEY);
    if (!raw) return null;
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== "object" || parsed === null) return null;
    const { token, role } = parsed as Record<string, unknown>;
    if (typeof token !== "string" || !token) return null;
    if (role !== "owner" && role !== "demo") return null;
    return { token, role };
  } catch {
    return null;
  }
}

export function getToken(): string | null {
  return getAuth()?.token ?? null;
}

export function setAuth(token: string, role: Role): void {
  try {
    storage()?.setItem(KEY, JSON.stringify({ token, role }));
  } catch {
    // quota / disabled storage: the session simply will not survive a reload
  }
  changeListeners.forEach((l) => l());
}

export function clearAuth(): void {
  try {
    storage()?.removeItem(KEY);
  } catch {
    // ignore
  }
  changeListeners.forEach((l) => l());
}

/** Subscribe to sign-in / sign-out in this tab. Returns an unsubscribe function. */
export function onAuthChange(listener: Listener): () => void {
  changeListeners.add(listener);
  return () => changeListeners.delete(listener);
}

/** Subscribe to "the API rejected our token" (the token is already cleared). */
export function onUnauthorized(listener: Listener): () => void {
  unauthorizedListeners.add(listener);
  return () => unauthorizedListeners.delete(listener);
}

export function notifyUnauthorized(): void {
  unauthorizedListeners.forEach((l) => l());
}

function rawSnapshot(): string | null {
  try {
    return storage()?.getItem(KEY) ?? null;
  } catch {
    return null;
  }
}

/**
 * Current auth for client components: `undefined` while rendering on the server (the
 * token only exists in the browser), `null` when signed out.
 */
export function useAuth(): Auth | null | undefined {
  const raw = useSyncExternalStore(onAuthChange, rawSnapshot, () => undefined);
  // getAuth re-validates the stored value; `raw` is the cache key
  return useMemo(() => (raw === undefined ? undefined : getAuth()), [raw]);
}
