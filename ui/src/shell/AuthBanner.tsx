// The sign-in number banner: a full-width bar over every tab while auth.banner is set, with the number to match at
// about 96 px, the lane it is for and what the sign-in is. Owner: fe-shell.
import type { JSX } from "react";
import type { AuthState } from "../api/types";
import "./shell.css";

export function AuthBanner(p: { auth: AuthState | null }): JSX.Element | null {
  const b = p.auth?.banner;
  if (!b) return null;
  return (
    <div className="auth-banner" role="alert" aria-live="assertive" data-auth-id={b.id}>
      <span className="auth-banner-label">sign-in number</span>
      <span className="auth-banner-match" style={{ fontSize: "var(--banner-number, 96px)" }}>
        {b.match}
      </span>
      <span className="auth-banner-what">
        <strong>{b.what}</strong>
        <span className="auth-banner-for">for {b.for}</span>
      </span>
    </div>
  );
}
