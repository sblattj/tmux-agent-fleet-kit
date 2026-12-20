import { describe, expect, test } from "bun:test";
import { Glob } from "bun";

// The build accepts an unclosed block, and everything after it (the colours too) then lives inside that block.
describe("stylesheets", () => {
  const src = `${import.meta.dir}/..`;
  for (const file of [...new Glob("**/*.css").scanSync(src)].sort()) {
    test(`${file} closes every block it opens`, async () => {
      const css = (await Bun.file(`${src}/${file}`).text()).replace(/\/\*[\s\S]*?\*\//g, "").replace(/"[^"]*"/g, "");
      expect(css.split("{").length).toBe(css.split("}").length);
    });
  }
});
