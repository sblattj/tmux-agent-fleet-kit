"""Issue #875, #923: the static credentials no fleet process started through tmux may inherit from the server env.

A static CLAUDE_CODE_OAUTH_TOKEN pins a process (and every Claude it starts) to one account over the keychain account
an account switch moves. bin/fleet SERVER_CRED_STRIP drops it from lanes and clears it from the tmux server env at each
launch; the kit's background watchers (account-dialog, desk-layout) drop it at their spawn and re-exec with this list.
Python 3.9+ stdlib only.
"""

SERVER_CRED_VARS = ("CLAUDE_CODE_OAUTH_TOKEN",)  # same names as bin/fleet SERVER_CRED_STRIP


def unset_args():
    """`env` flags that drop every SERVER_CRED_VARS name: ["-u", NAME, ...]."""
    return [a for k in SERVER_CRED_VARS for a in ("-u", k)]


def clean(env):
    """ENV without the SERVER_CRED_VARS names."""
    return {k: v for k, v in env.items() if k not in SERVER_CRED_VARS}


def carried(names):
    """The SERVER_CRED_VARS among NAMES (env var names only, never values)."""
    return [k for k in SERVER_CRED_VARS if k in names]
