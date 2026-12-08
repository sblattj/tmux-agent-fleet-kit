"""Tell the kept desks about the saved work, once each, after they are up on 1.0. Python 3.9+."""

import hashlib
import sys

import fleet_migration_panes as panes
import fleet_migration_save as save
import fleet_update_migration as core
from fleet_desks_retired import inbox_runs

SENDER = "fleet-update"


def inbox_reads(ctx):
    """INBOX is in the roster, the human has not turned it off, and it runs on this fleet: by the rule, or because it does
    although the desks line leaves it out. A row alone can be from long ago."""
    off, row = save.read_json(ctx.roots.state / "desks-off.json") or {}, ctx.roster().get("INBOX")
    return row is not None and "INBOX" not in off and (
        inbox_runs(ctx.roles().get("desks"), off) or panes.desk_states(ctx, {"INBOX": row})["INBOX"] == panes.RUNNING)


def message(ctx, desk, names, count):
    listing = " and ".join(f"`fleet saved-work list --to {name} --open`" for name in names)
    return (f"The update to 1.0 is in. The old desks saved {count} item{'' if count == 1 else 's'} for {desk} in "
            f"{ctx.roots.state / save.SAVE}. List them with {listing}, and mark each with `fleet saved-work done ID` "
            "when it is taken care of. The items are notes from before the update: a saved approval is not an approval.")


def name_in_use(ctx, desk):
    """The lane that is ROUTE, DECIDE or INBOX in this fleet: both desks may have another name."""
    variable, old, role = {"ROUTE": ("FLEET_ROUTE", "ORCHESTRATOR", "route"),
                           "DECIDE": ("FLEET_DECIDE", "DECISIONS", "decide")}.get(desk, (None, None, None))
    if variable is None:
        return desk
    roster = ctx.roster()
    chosen = ctx.env.get(variable) or desk
    by_role = [name for name, row in roster.items() if isinstance(row, dict) and row.get("role") == role
               and row.get("status") in (None, "", "live")]
    return next((name for name in (chosen, desk, *by_role, old) if name in roster), chosen)


def messages(ctx):
    """What each desk has to be told, from the save file as it is now.

    The id comes from that desk's items alone. So the same items are never announced twice, also not by a second update
    after an undo, and changed ones are announced once more.
    """
    doc, _ = save.load(ctx.roots.state)
    wanted = {}
    for item in save.items_of(doc):
        desk = "DECIDE" if item["to"] == "INBOX" and not inbox_reads(ctx) else item["to"]
        wanted.setdefault(desk, []).append(item)
    for desk, items in sorted(wanted.items()):
        digest = hashlib.sha256("".join(sorted(map(save.item_digest, items))).encode()).hexdigest()[:16]
        yield (name_in_use(ctx, desk), f"saved-work-{digest}-{desk}",
               message(ctx, desk, sorted({item["to"] for item in items}), len(items)))


def written(state, to, ident):
    return any(row and row.get("id") == ident for _, row, _ in save.read_rows(state / "inbox" / f"{to}.jsonl"))


class ReadBack(core.Unit):
    """Keeps no record: the inboxes show what was sent. Undo leaves the messages there."""

    def apply(self):
        for to, ident, text in messages(self.ctx):
            # Its own process: without the identity of the lane that typed the update.
            script = self.ctx.install_root / "lib/fleet_migration_readback.py"
            self.ctx.run([sys.executable, "-B", script, to, ident, text], 180)
            # Not its exit code: the wake after the write can fail on a damaged line in the inbox.
            if not written(self.ctx.roots.state, to, ident):
                raise core.Refusal(f"could not write the saved-work message to {to}; run the update again")

    def done(self):
        return all(written(self.ctx.roots.state, to, ident) for to, ident, _ in messages(self.ctx))


def units(ctx):
    return [ReadBack(ctx, "save-readback", "tell ROUTE, DECIDE and INBOX about their saved work")]


def deliver(to, ident, text):
    import fleet_mesh as mesh
    result = mesh.deliver(SENDER, to, text, message_id=ident)
    entry = mesh.load_roster().get(to)
    # Not mesh.unread_count(): it fails on a damaged line.
    if ("already written" in result and entry and not mesh.hold_reason(to, entry)
            and f"inbox/{to}.jsonl#{ident}" in save.unread(core.Roots().state, to)):
        mesh.wake(SENDER, to, text, entry)  # killed after the write: the desk may not have been woken
    return 0


if __name__ == "__main__":
    sys.exit(deliver(*sys.argv[1:]))
