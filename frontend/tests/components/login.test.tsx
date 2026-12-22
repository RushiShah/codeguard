import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const navigate = vi.fn();
vi.mock("@/lib/nav", () => ({ navigate: (u: string) => navigate(u) }));

import LoginPage from "@/app/login/page";

function submit(pw = "secret") {
  fireEvent.change(screen.getByLabelText(/password/i), { target: { value: pw } });
  fireEvent.click(screen.getByRole("button", { name: /sign in/i }));
}

describe("login page", () => {
  beforeEach(() => navigate.mockReset());
  afterEach(() => vi.unstubAllGlobals());

  it("password field is a password input with current-password autocomplete", () => {
    render(<LoginPage />);
    const el = screen.getByLabelText(/password/i);
    expect(el).toHaveAttribute("type", "password");
    expect(el).toHaveAttribute("autocomplete", "current-password");
  });

  it("posts password with csrf header and navigates to / on ok", async () => {
    const f = vi.fn().mockResolvedValue(new Response(JSON.stringify({ ok: true }), { status: 200 }));
    vi.stubGlobal("fetch", f);
    render(<LoginPage />);
    submit("pw1");
    await waitFor(() => expect(navigate).toHaveBeenCalledWith("/"));
    const [url, init] = f.mock.calls[0];
    expect(url).toBe("/api/auth/login");
    expect(init.method).toBe("POST");
    expect(init.headers["x-cg-csrf"]).toBe("1");
    expect(JSON.parse(init.body)).toEqual({ password: "pw1" });
  });

  it("shows Invalid password on 401 and re-enables", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: "Invalid password" }), { status: 401 })));
    render(<LoginPage />);
    submit();
    expect(await screen.findByRole("alert")).toHaveTextContent("Invalid password");
    expect(navigate).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: /sign in/i })).not.toBeDisabled();
  });

  it("disables the button while submitting", async () => {
    let resolve!: (r: Response) => void;
    vi.stubGlobal("fetch", vi.fn().mockReturnValue(new Promise<Response>((r) => (resolve = r))));
    render(<LoginPage />);
    submit();
    await waitFor(() => expect(screen.getByRole("button")).toBeDisabled());
    resolve(new Response(JSON.stringify({ ok: true }), { status: 200 }));
    await waitFor(() => expect(navigate).toHaveBeenCalled());
  });

  it("shows an error on network failure", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("down")));
    render(<LoginPage />);
    submit();
    expect(await screen.findByRole("alert")).toBeInTheDocument();
  });
});
