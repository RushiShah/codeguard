export const COOKIE_NAME = "cg_token";

const DEFAULT_BACKEND_URL = "http://127.0.0.1:8000";

/** Backend base URL (server-side only), without trailing slashes. */
export function backendUrl(): string {
  const raw = process.env.BACKEND_URL?.trim() || DEFAULT_BACKEND_URL;
  return raw.replace(/\/+$/, "");
}
