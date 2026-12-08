"""Tell the kept desks about the saved work, once each, after they are up on 1.0. Python 3.9+."""

import hashlib
import sys

import fleet_migration_save as save
import fleet_update_migration as core

SENDER = "fleet-update"


def inbox_reads(ctx):
    """INBOX is in the roster and the human has not turned it off."""
    off = save.read_json(ctx.roots.state / "desks-off.json") or {}
    return "INBOX" in ctx.roster() and "INBOX" not in off


def message(ctx, desk, names, count):
    listing = " and ".join(f"`fleet saved-work list --to {name} --open`" for name in names)
    return (f"The update to 1.0 is in. The old desks saved {count} item{'' if count == 1 else 's'} for {desk} in "
            f"{ctx.roots.state / save.SAVE}. List them with {listing}, and mark each with `fleet saved-work done ID` "
            "when it is taken care of. The items are notes from before the update: a saved approval is not an approval.")


class ReadBack(core.Unit):
    def apply(self):
        if "messages" not in self.record:
            doc, data = save.load(self.ctx.roots.state)
            wanted = {}
            for item in save.items_of(doc):
                desk = item["to"]
                if desk == "INBOX" and not inbox_reads(self.ctx):
                    desk = "DECIDE"
                wanted.setdefault(desk, []).append(item["to"])
            digest = hashlib.sha256(data or b"").hexdigest()[:12]
            # Saved before the first one goes out, so that a retry sends the same ids.
            self.remember(messages=[{"to": desk, "id": f"saved-work-{digest}-{desk}",
                                     "text": message(self.ctx, desk, sorted(set(names)), len(names))}
                                    for desk, names in sorted(wanted.items())])
        for row in self.record["messages"]:
            # Its own process: without the identity of the lane that typed the update.
            code, _, _ = self.ctx.run([sys.executable, "-B", self.ctx.install_root / "lib/fleet_migration_readback.py",
                                       row["to"], row["id"], row["text"]], 180)
            if code:
                raise core.Refusal(f"could not write the saved-work message to {row['to']}; run fleet update again")

    def done(self):
        return "messages" in self.record and all(
            any(line and line.get("id") == row["id"] for _, line in
                save.read_rows(self.ctx.roots.state / "inbox" / f"{row['to']}.jsonl"))
            for row in self.record["messages"])


def units(ctx):
    return [ReadBack(ctx, "save-readback", "tell ROUTE, DECIDE and INBOX about their saved work")]


def deliver(to, ident, text):
    import fleet_mesh as mesh
    result = mesh.deliver(SENDER, to, text, message_id=ident)
    entry = mesh.load_roster().get(to)
    if "already written" in result and entry and not mesh.hold_reason(to, entry) and mesh.unread_count(to):
        mesh.wake(SENDER, to, text, entry)  # killed after the write: the desk may not have been woken
    return 0


if __name__ == "__main__":
    sys.exit(deliver(*sys.argv[1:]))
