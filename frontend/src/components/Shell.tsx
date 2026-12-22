"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useState, type ReactNode } from "react";
import { NAV_ITEMS, navigate } from "@/lib/nav";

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
          {NAV_ITEMS.map((item) => {
            const current = item.href === "/" ? pathname === "/" : pathname === item.href || !!pathname?.startsWith(`${item.href}/`);
            return (
              <Link key={item.href} href={item.href} aria-current={current ? "page" : undefined}>
                {item.label}
              </Link>
            );
          })}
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
