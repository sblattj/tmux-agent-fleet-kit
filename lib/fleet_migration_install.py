"""The 1.0 migration's refresh of the bin links, the rules layer and the role texts, before any desk restarts.

The updater does the same after the migration, but the pane it runs in may be closed by then.
"""

import fleet_update_migration as core


class Refresh(core.Unit):
    def left(self, tree):
        """What a refresh from this tree would still write. Changes nothing. Saved names win, as in fleet update (#540)."""
        code, out, err = self.ctx.run(["env", "FLEET_RULES_KEEP_SAVED=1", "bash", tree / "install/rules.sh", "refresh", "--dry-run"], 15)
        if code:
            reason = (err or out).strip() or "no reason given"
            raise core.Refusal(f"the fleet rules cannot be refreshed: {reason}; correct it and run the update again")
        return [line for line in out.splitlines() if line.startswith(("[dry-run] would write:", "[dry-run] would remove:"))]

    def preflight(self):
        self.left(self.ctx.tree)

    def apply(self):
        code, out, err = self.ctx.run(["bash", self.ctx.install_root / "bin/fleet-update", "--refresh"], 120)
        if code:
            raise core.Refusal(f"the links and fleet rules were not refreshed: {(err or out).strip()}; "
                               "correct it and run the update again")

    def done(self):
        return not self.left(self.ctx.install_root)

    # No undo: these texts belong to the installed files, which a rollback leaves in place. Going back to the
    # earlier files ends with fleet rules refresh, which writes their texts.


def units(ctx):
    return [Refresh(ctx, "install-refresh", "refresh the fleet command links, rules and role texts")]
