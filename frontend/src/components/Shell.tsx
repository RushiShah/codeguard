"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useState, type ReactNode } from "react";
import { navigate } from "@/lib/nav";

export function Shell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const [busy, setBusy] = useState(false);
  const [signOutError, setSignOutError] = useState(false);

  // The login page is outside the shell.
  if (pathname === "/login") return <>{children}</>;

  async function signOut() {
    setBusy(true);
    setSignOutError(false);
    try {
      const res = await fetch("/api/auth/logout", { method: "POST", headers: { "x-cg-csrf": "1" } });
      if (res.ok) {
        navigate("/login");
        return;
      }
    } catch {
      // fall through to the error
    }
    setSignOutError(true);
    setBusy(false);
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
        {signOutError && (
          <span role="alert" className="error-box">
            Sign out failed — your session may still be active
          </span>
        )}
      </header>
      <main className="shell-main">{children}</main>
    </>
  );
}
