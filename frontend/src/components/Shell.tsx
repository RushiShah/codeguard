"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useState, type ReactNode } from "react";
import { navigate } from "@/lib/nav";

export function Shell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const [busy, setBusy] = useState(false);

  // The login page is outside the shell.
  if (pathname === "/login") return <>{children}</>;

  async function signOut() {
    setBusy(true);
    try {
      await fetch("/api/auth/logout", { method: "POST", headers: { "x-cg-csrf": "1" } });
    } catch {
      // cookie clearing is best-effort; still leave
    }
    navigate("/login");
  }

  return (
    <>
      <header className="shell-header">
        <strong>CodeGuard</strong>
        <nav aria-label="Main">
          <Link href="/">Inbox</Link>
          <Link href="/projects">Projects</Link>
          <Link href="/standards">Standards</Link>
        </nav>
        <button type="button" onClick={signOut} disabled={busy}>
          Sign out
        </button>
      </header>
      <main className="shell-main">{children}</main>
    </>
  );
}
