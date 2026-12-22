/** Full page load (so the middleware sees cookie changes). Isolated for tests. */
export function navigate(url: string): void {
  window.location.assign(url);
}
