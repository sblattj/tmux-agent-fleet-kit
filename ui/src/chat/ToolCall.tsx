// Tool calls and thinking in the timeline: a WorkGroup collapses a run of consecutive tool and thinking messages,
// with a one-line row per entry. A click on a row expands it to the input, the output or the diffs.
import { useMemo, useState, type JSX } from "react";
import type { Message, Tool } from "../api/types";
import { DiffCountBadge, DiffView } from "./DiffView";
import { countDiffs, preview } from "./model";

function StatusIcon(p: { status: Tool["status"] }): JSX.Element {
  if (p.status === "running") return <span className="tool-spinner" role="status" aria-label="running" />;
  if (p.status === "error") return <span className="tool-icon tool-icon-error" role="img" aria-label="error">!</span>;
  return <span className="tool-icon tool-icon-ok" role="img" aria-label="ok">{"✓"}</span>;
}

/** The input worth showing when expanded: the command for Bash, else the input object minus what diffs show. */
function inputText(tool: Tool): string | null {
  const cmd = tool.input["command"];
  if (typeof cmd === "string") return cmd;
  if (tool.diffs.length) return null;
  const keys = Object.keys(tool.input);
  if (!keys.length) return null;
  if (keys.length === 1 && typeof tool.input[keys[0]] === "string" && tool.input[keys[0]] === tool.summary) return null;
  return JSON.stringify(tool.input, null, 2);
}

export function ToolRow(p: { message: Message }): JSX.Element | null {
  const [open, setOpen] = useState(false);
  const tool = p.message.tool;
  const diffs = tool?.diffs;
  const counts = useMemo(() => (diffs && diffs.length ? countDiffs(diffs) : null), [diffs]);
  if (!tool) return null;
  const input = open ? inputText(tool) : null;
  return (
    <li className={`tool-row tool-${tool.status}`} data-id={p.message.id} data-status={tool.status}>
      <button type="button" className="tool-line" aria-expanded={open} onClick={() => setOpen(!open)}>
        <StatusIcon status={tool.status} />
        <span className="tool-name">{tool.name}</span>
        <span className="tool-summary">{tool.summary}</span>
        {counts && <DiffCountBadge added={counts.added} removed={counts.removed} />}
      </button>
      {open && (
        <div className="tool-detail">
          {input !== null && <pre className="tool-input">{input}</pre>}
          {tool.diffs.map((d, i) => (
            <DiffView key={i} diff={d} />
          ))}
          {tool.status === "running" ? (
            <div className="tool-pending">running...</div>
          ) : tool.result ? (
            <pre className={tool.status === "error" ? "tool-result tool-result-error" : "tool-result"}>{tool.result}</pre>
          ) : null}
          {tool.truncated && <div className="truncated">output truncated</div>}
        </div>
      )}
    </li>
  );
}

export function ThinkingRow(p: { message: Message }): JSX.Element {
  const [open, setOpen] = useState(false);
  return (
    <li className="thinking-row" data-id={p.message.id}>
      <button type="button" className="tool-line" aria-expanded={open} onClick={() => setOpen(!open)}>
        <span className="tool-icon thinking-icon" aria-hidden="true">~</span>
        <span className="tool-name">Thinking</span>
        <span className="tool-summary">{preview(p.message.text)}</span>
      </button>
      {open && <pre className="thinking-text">{p.message.text}</pre>}
    </li>
  );
}

export function WorkGroup(p: { messages: Message[] }): JSX.Element {
  const [open, setOpen] = useState(true);
  const tools = p.messages.filter((m) => m.kind === "tool");
  const errors = tools.filter((m) => m.tool?.status === "error").length;
  const running = tools.some((m) => m.tool?.status === "running");
  const parts = [`${tools.length} tool${tools.length === 1 ? "" : "s"}`];
  if (errors) parts.push(`${errors} error${errors === 1 ? "" : "s"}`);
  if (running) parts.push("running");
  return (
    <li className={`work-group${errors ? " work-has-error" : ""}`}>
      <button type="button" className="work-head" aria-expanded={open} onClick={() => setOpen(!open)}>
        <span className="work-caret" aria-hidden="true">{open ? "▾" : "▸"}</span>
        Work <span className="work-meta">{parts.join(", ")}</span>
      </button>
      {open && (
        <ul className="work-rows">
          {p.messages.map((m) =>
            m.kind === "tool" ? <ToolRow key={m.id} message={m} /> : <ThinkingRow key={m.id} message={m} />,
          )}
        </ul>
      )}
    </li>
  );
}
