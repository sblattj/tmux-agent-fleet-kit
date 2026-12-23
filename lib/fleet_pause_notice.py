"""Best-effort peer notices for prepare-restart and restore only (#1053)."""
import datetime
import os
import secrets
import threading
import time

import fleet_relay as relay
import fleet_relay_agent as agent

TIMEOUT = 5.0  # one deadline for every peer, including a stalled DNS lookup


def _text(away, until):
    if not away:
        return "This fleet is back."
    if isinstance(until, str):
        try:
            when = datetime.datetime.fromisoformat(until.replace("Z", "+00:00"))
            if when.tzinfo:
                return "This fleet will be away until %s." % when.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (ValueError, OverflowError):
            pass
    return "This fleet will be away."


def _push(cfg, item, results, end):
    try:
        settings = cfg["relay"]
        client = agent.HttpRelayClient(settings["endpoint"], relay.relay_token(cfg), timeout=TIMEOUT,
                                       trust_ca_file=settings.get("trust_ca_file"))
        body = relay.seal(cfg, item)
        if time.monotonic() >= end:
            return
        client.send(body)
    except Exception:  # a relay error may include local paths or endpoint details
        results.append(False)
    else:
        results.append(True)


def _broadcast(text, end, results, done):
    workers = []
    try:
        for label in relay.relays():
            with relay.on_relay(label):
                directory = agent.agent_dir()
                if not os.path.isfile(os.path.join(directory, "side.json")) or os.path.exists(os.path.join(directory, agent.HOLD)):
                    continue
                if agent._status_of(directory) == "auth refused":
                    results.append(False)
                    continue
                try:
                    agent._rename_guard()
                    cfg = relay.load_config()
                except Exception:
                    results.append(False)
                    continue
                for peer in cfg["peers"]:
                    if time.monotonic() >= end:
                        return
                    try:
                        ident = secrets.token_hex(16)
                        address = "%s@%s:%s" % (relay.DOOR, peer, relay.shown())
                        relay.send(relay.DOOR, address, text, stable_id=ident)
                        item = next(row for _, row in relay.read_items() if row["id"] == ident)
                        worker = threading.Thread(target=_push, args=(cfg, item, results, end), daemon=True)
                        worker.start()
                        workers.append(worker)
                    except Exception:
                        results.append(False)
    except Exception:
        results.append(False)
    for worker in workers:
        worker.join(max(0, end - time.monotonic()))
    if time.monotonic() < end:
        done.set()


def notice(away, until=None):
    """Return printable lines. The normal outbox owns sequence numbers, retries and receipts.
    Send the same ID immediately too: the agent may be in a 25s long poll. Relay deduplication
    makes its later push harmless. Never advance the agent's checkpoint or pump unrelated mail.
    """
    end = time.monotonic() + TIMEOUT
    results, done = [], threading.Event()
    try:
        args = (_text(away, until), end, results, done)
        threading.Thread(target=_broadcast, args=args, daemon=True).start()
        done.wait(max(0, end - time.monotonic()))
    except Exception:
        return ["WARN could not start peer notices"]
    sent = results.count(True)
    lines = ["OK relay accepted %d peer notice(s)" % sent] if sent else []
    if not done.is_set() or False in results:
        lines.append("WARN could not confirm all peer notices. Restart and restore can continue.")
    return lines
