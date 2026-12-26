// The lane checks for OpenCode (issue #1127): before each shell command it asks lib/fleet_role_guard.py `hook lane`, the
// checks a Claude or Codex lane gets from its own hook. OpenCode runs a plugin for its built-in helpers too. The rules
// live only in the guard; this file just asks. lib/fleet_opencode_compact.py puts it in the lane's config, so an
// OpenCode started outside a lane never loads it.
// An answer, or none, is treated the way Claude Code treats a hook's, and OpenCode's log gets a line when there is none.
import { spawn } from "node:child_process"
import { fileURLToPath } from "node:url"

const LIMIT = 10_000 // ms, as the Claude hook's timeout
const GUARD = fileURLToPath(new URL("fleet_role_guard.py", import.meta.url))

// The refusal's text, or "" to let the command run. `say` gets the reason when it runs unchecked.
function ask(command, say) {
  return new Promise((resolve) => {
    let out = "", err = "", done = false
    const answer = (why) => {
      done = true
      clearTimeout(timer)
      resolve(why)
    }
    const p = spawn("python3", [GUARD, "hook", "lane"], { stdio: ["pipe", "pipe", "pipe"] })
    const open = (why) => {
      if (done) return
      say(`fleet lane guard: a command ran unchecked (${why})`)
      answer("")
    }
    const timer = setTimeout(() => {
      open("no answer in time")
      p.kill("SIGKILL")
    }, LIMIT)
    p.on("error", (e) => open(e.message))
    p.stdin.on("error", () => {})
    p.stdout.on("data", (d) => (out += d))
    p.stderr.on("data", (d) => (err += d))
    p.on("close", (code) => {
      if (done) return
      if (code === 2) return answer(err.trim() || "the fleet lane guard refused it")
      if (code !== 0) return open(`exit ${code}`)
      try {
        const h = out.trim() ? JSON.parse(out).hookSpecificOutput : {}
        answer(h.permissionDecision === "deny" ? h.permissionDecisionReason : "")
      } catch {
        open("an answer it can't read")
      }
    })
    p.stdin.end(JSON.stringify({ tool_name: "Bash", tool_input: { command } }))
  })
}

export default {
  id: "fleet-lane-guard",
  server: async ({ client } = {}) => ({
    "tool.execute.before": async (input, output) => {
      if (input.tool !== "bash" || typeof output.args?.command !== "string") return
      const why = await ask(output.args.command, (message) => {
        client?.app?.log({ body: { service: "fleet-lane-guard", level: "warn", message } })?.catch?.(() => {})
      })
      if (why) throw new Error(why)
    },
  }),
}
