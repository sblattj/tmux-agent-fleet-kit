// Light or dark (#1078): the page follows the system, and the button on the main screen picks the other one for this browser.
export type Theme = "light" | "dark";
const KEY = "fleet-ui-theme";
const system = (): Theme => (window.matchMedia?.("(prefers-color-scheme: light)").matches ? "light" : "dark");

export function themeNow(): Theme {
  const own = document.documentElement.dataset.theme;
  return own === "light" || own === "dark" ? own : system();
}

/** Once, before the page is drawn. */
export function loadTheme(): void {
  try {
    const own = localStorage.getItem(KEY);
    if (own === "light" || own === "dark") document.documentElement.dataset.theme = own;
  } catch {
    // no storage in this browser: it follows the system
  }
}

export function setTheme(t: Theme): void {
  // back to what the system says is no choice of its own, so the page follows the system again
  const own = t === system() ? null : t;
  if (own) document.documentElement.dataset.theme = own;
  else delete document.documentElement.dataset.theme;
  try {
    if (own) localStorage.setItem(KEY, own);
    else localStorage.removeItem(KEY);
  } catch {
    // it holds until the page is loaded again
  }
}
