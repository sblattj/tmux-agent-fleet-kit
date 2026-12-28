// A lean probe on OpenCode (lib/fleet_lean_probe.py). OpenCode always loads the global rules file, and no setting leaves
// it out, so this plugin cuts the listed home files from the system prompt. Only an exact match of the whole section
// goes. A file it can't read, or a changed OpenCode, leaves the section in: the probe then starts bigger, never bare.
import { readFileSync } from "node:fs"

export default {
  id: "fleet-lean-probe",
  server: async (_input, options) => ({
    "experimental.chat.system.transform": async (_in, output) => {
      for (const file of options?.files ?? []) {
        let section
        try {
          section = `Instructions from: ${file}\n${readFileSync(file, "utf8")}`
        } catch {
          continue
        }
        for (let i = 0; i < output.system.length; i++) output.system[i] = output.system[i].split(section).join("")
      }
    },
  }),
}
