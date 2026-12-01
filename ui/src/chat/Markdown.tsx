// A small Markdown renderer that builds React elements, never HTML strings: raw HTML in the text (a <script> tag,
// an onerror attribute) renders as plain text. Covers what lanes write: paragraphs, headings, fenced code, lists,
// block quotes, inline code, bold, italic and links (http, https and mailto only).
import type { JSX, ReactNode } from "react";

const SAFE_URL = /^(https?:|mailto:)/i;

// One pass over the line: `code`, **bold**, *italic* / _italic_ (a * after a word char, / or . is literal, as in
// src/*.ts), [label](url), bare http(s) URLs.
const INLINE = /(`+)([^`]|[^`][\s\S]*?[^`])\1(?!`)|\*\*([^*]+)\*\*|__([^_]+)__|(?<![\w/.*\\])\*([^*\s](?:[^*]*[^*\s])?)\*(?![\w*])|\b_([^_\s](?:[^_]*[^_\s])?)_\b|\[([^\]]+)\]\(([^)\s]+)\)|(https?:\/\/[^\s<>()]+[^\s<>().,;:!?'"])/g;

export function renderInline(text: string, keyBase = "i"): ReactNode[] {
  const out: ReactNode[] = [];
  let last = 0;
  let k = 0;
  for (const m of text.matchAll(INLINE)) {
    const start = m.index ?? 0;
    if (start > last) out.push(text.slice(last, start));
    const key = `${keyBase}${k++}`;
    if (m[2] !== undefined) out.push(<code key={key}>{m[2]}</code>);
    else if (m[3] !== undefined || m[4] !== undefined) out.push(<strong key={key}>{renderInline(m[3] ?? m[4] ?? "", key)}</strong>);
    else if (m[5] !== undefined || m[6] !== undefined) out.push(<em key={key}>{renderInline(m[5] ?? m[6] ?? "", key)}</em>);
    else if (m[7] !== undefined && m[8] !== undefined) {
      out.push(
        SAFE_URL.test(m[8]) ? (
          <a key={key} href={m[8]} target="_blank" rel="noreferrer noopener">
            {renderInline(m[7], key)}
          </a>
        ) : (
          m[0]
        ),
      );
    } else if (m[9] !== undefined) {
      out.push(
        <a key={key} href={m[9]} target="_blank" rel="noreferrer noopener">
          {m[9]}
        </a>,
      );
    }
    last = start + m[0].length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

const FENCE = /^\s*(```|~~~)\s*([\w+-]*)\s*$/;
const HEADING = /^(#{1,6})\s+(.*)$/;
const BULLET = /^\s*[-*+]\s+(.*)$/;
const ORDERED = /^\s*(\d+)[.)]\s+(.*)$/;
const QUOTE = /^\s*>\s?(.*)$/;

function isBlockStart(line: string): boolean {
  return FENCE.test(line) || HEADING.test(line) || BULLET.test(line) || ORDERED.test(line) || QUOTE.test(line);
}

export function renderBlocks(text: string, keyBase = "b"): ReactNode[] {
  const lines = text.replace(/\r\n?/g, "\n").split("\n");
  const out: ReactNode[] = [];
  let i = 0;
  let k = 0;
  while (i < lines.length) {
    const line = lines[i];
    const key = `${keyBase}${k++}`;
    const fence = FENCE.exec(line);
    if (fence) {
      const body: string[] = [];
      i++;
      while (i < lines.length && !(lines[i].trim().startsWith(fence[1]) && lines[i].trim().replace(fence[1], "") === "")) body.push(lines[i++]);
      i++; // closing fence (or end of text)
      out.push(
        <pre key={key} className="md-code" data-lang={fence[2] || undefined}>
          <code>{body.join("\n")}</code>
        </pre>,
      );
      continue;
    }
    if (line.trim() === "") {
      i++;
      continue;
    }
    const h = HEADING.exec(line);
    if (h) {
      const level = Math.min(h[1].length + 2, 6);
      const Tag = `h${level}` as "h3" | "h4" | "h5" | "h6";
      out.push(<Tag key={key}>{renderInline(h[2], key)}</Tag>);
      i++;
      continue;
    }
    if (BULLET.test(line) || ORDERED.test(line)) {
      const ordered = !BULLET.test(line);
      const re = ordered ? ORDERED : BULLET;
      const items: string[] = [];
      while (i < lines.length && re.test(lines[i])) {
        const mm = re.exec(lines[i]);
        items.push(ordered ? (mm?.[2] ?? "") : (mm?.[1] ?? ""));
        i++;
        // continuation lines indented under the item
        while (i < lines.length && /^\s{2,}\S/.test(lines[i]) && !re.test(lines[i])) items[items.length - 1] += " " + lines[i++].trim();
      }
      const lis = items.map((t, j) => <li key={j}>{renderInline(t, `${key}.${j}`)}</li>);
      const start = ordered ? Number(ORDERED.exec(line)?.[1] ?? 1) : undefined;
      out.push(ordered ? <ol key={key} start={start !== 1 ? start : undefined}>{lis}</ol> : <ul key={key}>{lis}</ul>);
      continue;
    }
    if (QUOTE.test(line)) {
      const body: string[] = [];
      while (i < lines.length && QUOTE.test(lines[i])) body.push(QUOTE.exec(lines[i++])?.[1] ?? "");
      out.push(<blockquote key={key}>{renderBlocks(body.join("\n"), key)}</blockquote>);
      continue;
    }
    const para: string[] = [line];
    i++;
    while (i < lines.length && lines[i].trim() !== "" && !isBlockStart(lines[i])) para.push(lines[i++]);
    const parts: ReactNode[] = [];
    para.forEach((p, j) => {
      if (j) parts.push(<br key={`${key}br${j}`} />);
      parts.push(...renderInline(p, `${key}.${j}.`));
    });
    out.push(<p key={key}>{parts}</p>);
  }
  return out;
}

export function Markdown(p: { text: string }): JSX.Element {
  return <div className="md">{renderBlocks(p.text)}</div>;
}
