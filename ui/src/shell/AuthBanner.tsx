// The sign-in number banner, drawn big over every tab while auth.banner is set. Owner: fe-shell.
import type { JSX } from "react";
import type { AuthState } from "../api/types";

export function AuthBanner(p: { auth: AuthState | null }): JSX.Element | null {
  const b = p.auth?.banner;
  if (!b) return null;
  return (
    <div className="auth-banner" role="alert">
      <span className="auth-banner-match">{b.match}</span>
      <span className="auth-banner-what">
        {b.what} <span className="muted">for {b.for}</span>
      </span>
    </div>
  );
}
