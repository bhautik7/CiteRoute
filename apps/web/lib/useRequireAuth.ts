"use client";

import { useRouter } from "next/navigation";
import { useCallback, useEffect } from "react";

import { clearAuth, onUnauthorized, useAuth, type Auth } from "@/lib/auth";

/**
 * Route guard for signed-in pages: redirects to /login when there is no token or the
 * API rejects it. Returns the auth (`undefined`/`null` while redirecting) and sign-out.
 */
export function useRequireAuth(): { auth: Auth | null | undefined; signOut: () => void } {
  const router = useRouter();
  const auth = useAuth();

  useEffect(() => {
    if (auth === null) router.replace("/login");
  }, [auth, router]);
  useEffect(() => onUnauthorized(() => router.replace("/login")), [router]);

  const signOut = useCallback(() => {
    clearAuth();
    router.replace("/login");
  }, [router]);

  return { auth, signOut };
}
