// One call in full, over the chat (#989): every option, the free-form box and Snooze, as on the CMD tab. Escape closes.
import { useEffect, useRef, type JSX } from "react";
import type { Api } from "../api/client";
import type { Call } from "../api/types";
import { Card } from "../calls/CallCards";

export function OpenCall(p: { call: Call; api: Api; onClose(): void }): JSX.Element {
  const box = useRef<HTMLElement>(null);
  useEffect(() => {
    const back = document.activeElement as HTMLElement | null;
    box.current?.focus();
    return () => back?.focus?.();
  }, []);
  return (
    <section
      ref={box}
      className="open-call"
      tabIndex={-1}
      aria-label={`${p.call.id} in full`}
      onKeyDown={(e) => {
        if (e.key === "Escape") p.onClose();
      }}
    >
      <Card call={p.call} api={p.api} />
      <button type="button" className="home-quiet" onClick={p.onClose}>
        Close
      </button>
    </section>
  );
}
