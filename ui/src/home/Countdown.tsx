// "in 7 s" for an answer that waits in the hub (#1078). It only shows time; the hub does the sending.
import { useEffect, useState, type JSX } from "react";

export function Countdown(p: { at: number | null }): JSX.Element {
  const [now, setNow] = useState(() => performance.now());
  useEffect(() => {
    const t = setInterval(() => setNow(performance.now()), 250);
    return () => clearInterval(t);
  }, []);
  const left = p.at === null ? 0 : Math.ceil((p.at - now) / 1000);
  return <span className="countdown">{left > 0 ? `in ${left} s` : "now"}</span>;
}
