// The raw terminal of one lane (GET /lanes/<n>/screen every 0.5 s while active). Placeholder: plain text with the
// ANSI codes stripped. Owner: fe-term.
import { useEffect, useState, type JSX } from "react";
import type { Api } from "../api/client";
import { poll } from "../api/client";

const ANSI = /\u001b\[[0-9;?]*[ -\/]*[@-~]/g;

export function TerminalView(p: { lane: string; api: Api; active: boolean }): JSX.Element {
  const [text, setText] = useState("");
  useEffect(() => {
    if (!p.active) return;
    return poll(() => p.api.screen(p.lane), 500, (s) => setText(s.text.replace(ANSI, "")));
  }, [p.lane, p.api, p.active]);
  return <pre className="terminal">{text}</pre>;
}
