"use client";

import { useState, type FormEvent } from "react";
import { ErrorBox } from "@/components/ErrorBox";
import { navigate } from "@/lib/nav";

// Deliberately does not use api.*: a 401 there redirects to /login.
export default function LoginPage() {
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<Error | undefined>(undefined);

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(undefined);
    try {
      const res = await fetch("/api/auth/login", {
        method: "POST",
        headers: { "content-type": "application/json", "x-cg-csrf": "1" },
        body: JSON.stringify({ password }),
      });
      if (res.ok) {
        navigate("/");
        return;
      }
      let message = res.status === 401 ? "Invalid password" : "Sign in failed";
      if (res.status === 503) {
        try {
          const body = (await res.json()) as { detail?: unknown };
          if (typeof body?.detail === "string") message = body.detail;
        } catch {
          // keep the fixed message
        }
      }
      setError(new Error(message));
    } catch {
      setError(new Error("Could not reach the server"));
    }
    setBusy(false);
  }

  return (
    <main className="login">
      <form onSubmit={onSubmit}>
        <h1>CodeGuard</h1>
        <label htmlFor="password">Password</label>
        <input
          id="password"
          name="password"
          type="password"
          autoComplete="current-password"
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          required
        />
        <button type="submit" disabled={busy}>
          {busy ? "Signing in…" : "Sign in"}
        </button>
        <ErrorBox error={error} />
      </form>
    </main>
  );
}
