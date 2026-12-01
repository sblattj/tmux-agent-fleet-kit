// The WATCH / LEARN automation switch (issue #142): the line `fleet auto status` prints ("auto: off (since 14:02, back
// on at 16:02)"), and a toggle with a choice of how long to stay off. GET/POST /api/v1/auto; hidden when the hub does
// not list the `auto` feature. Sits above the desk's pane.
import { useEffect, useState, type JSX } from "react";
import type { Api } from "../api/client";
import type { AutoDesk } from "../api/types";
import { poll } from "../api/client";
import { useFeature } from "../api/features";
import { errorNote } from "../compose/errorNote";
import "./shell.css";

export const AUTO_MS = 5000;
export const OFF_FOR = [
  { value: "", label: "until I turn it on" },
  { value: "30m", label: "30m" },
  { value: "2h", label: "2h" },
  { value: "1d", label: "1d" },
] as const;

export function AutoSwitch(p: { desk: "watch" | "learn"; api: Api }): JSX.Element | null {
  const shown = useFeature("auto");
  const [st, setSt] = useState<AutoDesk | null>(null);
  const [span, setSpan] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  useEffect(() => {
    if (!shown) return;
    return poll(
      () => p.api.auto(),
      AUTO_MS,
      (a) => setSt(a.desks.find((d) => d.desk === p.desk) ?? null),
    );
  }, [p.api, p.desk, shown]);

  if (!shown || !st) return null;
  const flip = async () => {
    if (pending) return;
    setPending(true);
    try {
      const r = await p.api.setAuto({ desk: p.desk, on: !st.on, ...(st.on && span ? { for: span } : {}) });
      setSt(r.desks.find((d) => d.desk === p.desk) ?? st);
      setErr(null);
    } catch (e) {
      setErr(errorNote(e));
    } finally {
      setPending(false);
    }
  };
  return (
    <div className="auto-switch" data-desk={p.desk} data-on={st.on} role="group" aria-label={`${p.desk} automation`}>
      <span className={st.on ? "auto-text muted" : "auto-text auto-text-off"}>{st.text}</span>
      {st.on && (
        <select aria-label="turn off for" value={span} onChange={(e) => setSpan(e.target.value)} disabled={pending}>
          {OFF_FOR.map((o) => (
            <option key={o.value} value={o.value}>
              {o.label}
            </option>
          ))}
        </select>
      )}
      <button type="button" className="auto-toggle" onClick={flip} disabled={pending} aria-pressed={st.on}>
        {st.on ? "Turn off" : "Turn on"}
      </button>
      {err && (
        <span className="auto-err" role="alert">
          {err}
        </span>
      )}
    </div>
  );
}
