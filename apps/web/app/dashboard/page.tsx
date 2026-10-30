"use client";

import AppHeader from "@/components/AppHeader";
import RoutingDashboard from "@/components/RoutingDashboard";
import { useRequireAuth } from "@/lib/useRequireAuth";

export default function DashboardPage() {
  const { auth, signOut } = useRequireAuth();

  if (!auth) {
    return (
      <main className="flex min-h-dvh items-center justify-center text-sm text-slate-500" aria-busy="true">
        Loading…
      </main>
    );
  }

  return (
    <div className="flex min-h-dvh flex-col">
      <AppHeader role={auth.role} current="/dashboard" onSignOut={signOut} />
      <main className="mx-auto flex w-full max-w-5xl flex-col gap-6 px-4 py-6">
        <div>
          <h1 className="text-xl font-semibold">Routing dashboard</h1>
          <p className="mt-1 text-sm text-slate-600 dark:text-slate-400">
            How often the router picked the strong or the weak model, what that cost and how fast answers
            were saved.
          </p>
        </div>
        <RoutingDashboard role={auth.role} />
      </main>
    </div>
  );
}
