// What ui/dist was built from, so the kit can tell an old page from a current one after an update (#1009).
// lib/fleet_ui.py page_inputs() computes the same value in Python; test/test_ui_page_old.py compares the two.
import { createHash } from "node:crypto";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";

export const STAMP = "built-from.txt";
const INPUTS = ["bun.lock", "index.html", "package.json", "page-stamp.ts", "public", "src", "tsconfig.json", "vite.config.ts"];

function files(root: string, rel: string): string[] {
  if (!statSync(join(root, rel)).isDirectory()) return [rel];
  return readdirSync(join(root, rel))
    .filter((n) => !n.startsWith("."))
    .flatMap((n) => files(root, `${rel}/${n}`));
}

const sha = (data: string | Buffer) => createHash("sha256").update(data).digest("hex");

export function pageInputs(root: string): string {
  const lines = INPUTS.flatMap((rel) => files(root, rel)).map((rel) => `${rel} ${sha(readFileSync(join(root, rel)))}\n`);
  return sha(lines.sort((a, b) => Buffer.compare(Buffer.from(a), Buffer.from(b))).join(""));
}
