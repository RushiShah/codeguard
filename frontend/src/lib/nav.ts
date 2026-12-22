/** Full page load (so the middleware sees cookie changes). Isolated for tests. */
export function navigate(url: string): void {
  window.location.assign(url);
}

/** Main navigation entries, in display order. */
export const NAV_ITEMS: readonly { href: string; label: string }[] = [
  { href: "/", label: "Inbox" },
  { href: "/projects", label: "Projects" },
  { href: "/scans", label: "Scans" },
  { href: "/standards", label: "Standards" },
];
