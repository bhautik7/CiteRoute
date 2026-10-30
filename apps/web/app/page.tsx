"use client";

import AppHeader from "@/components/AppHeader";
import ChatPanel from "@/components/ChatPanel";
import { useRequireAuth } from "@/lib/useRequireAuth";

export default function ChatPage() {
  const { auth, signOut } = useRequireAuth();

  if (!auth) {
    return (
      <main className="flex min-h-dvh items-center justify-center text-sm text-slate-500" aria-busy="true">
        Loading…
      </main>
    );
  }

  return (
    <div className="flex h-dvh flex-col">
      <AppHeader role={auth.role} current="/" onSignOut={signOut} />
      <main className="flex min-h-0 flex-1 flex-col">
        <h1 className="sr-only">Chat</h1>
        <ChatPanel />
      </main>
    </div>
  );
}
