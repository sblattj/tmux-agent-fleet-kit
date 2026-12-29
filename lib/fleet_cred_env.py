"""Issue #875, #923: the static credentials no fleet process started through tmux may inherit from the server env.

A static CLAUDE_CODE_OAUTH_TOKEN pins a process (and every Claude it starts) to one account over the keychain account
an account switch moves. bin/fleet SERVER_CRED_STRIP drops it from lanes and clears it from the tmux server env at each
launch; the kit's background watchers (account-dialog, desk-layout) drop it at their spawn and re-exec with this list.
Python 3.9+ stdlib only.
"""

SERVER_CRED_VARS = ("CLAUDE_CODE_OAUTH_TOKEN",)  # same names as bin/fleet SERVER_CRED_STRIP


def _all():
    """SERVER_CRED_VARS, and the person's secret names when roles.toml holds them back (issue #1209)."""
    import fleet_secret_env
    return list(dict.fromkeys([*SERVER_CRED_VARS, *fleet_secret_env.every_secret()]))


def unset_args():
    """`env` flags that drop each of those names: ["-u", NAME, ...]."""
    return [a for k in _all() for a in ("-u", k)]


def clean(env):
    """ENV without those names."""
    drop = set(_all())
    return {k: v for k, v in env.items() if k not in drop}


def carried(names):
    """Those of them among NAMES (env var names only, never values)."""
    return [k for k in _all() if k in names]
