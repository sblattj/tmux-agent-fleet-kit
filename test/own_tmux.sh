# own_tmux.sh: for a test that runs `fleet update`. Source it after making $tmp and before the first run (refs #542).
# The last step of an update asks the fleet's tmux server for its settings. With no TMUX_TMPDIR of its own a test finds
# the live server of the box it runs on. This gives the test its own dir, and puts a tmux in front on PATH that logs
# every call and refuses one that goes anywhere else. Call own_tmux_check last, and own_tmux_clean in the EXIT trap.
unset TMUX TMUX_PANE FLEET_TMUX_SOCKET FLEET_TMUX_SOCKET_PATH FLEET_LANE_TMUX_DIR
OWN_TMUX_DIR=$(mktemp -d /tmp/fot.XXXXXX)  # short: a socket path has a length limit
export TMUX_TMPDIR=$OWN_TMUX_DIR
OWN_TMUX_LOG=$tmp/own-tmux.log; : > "$OWN_TMUX_LOG"
mkdir -p "$tmp/own-tmux-bin"
cat > "$tmp/own-tmux-bin/tmux" <<EOF
#!/bin/sh
where=own
[ "\${TMUX_TMPDIR:-}" = "$OWN_TMUX_DIR" ] && [ -z "\${TMUX:-}" ] || where=OUTSIDE
for a in "\$@"; do case \$a in -S*) where=OUTSIDE ;; esac; done
echo "\$where dir=\${TMUX_TMPDIR:-} TMUX=\${TMUX:-} args: \$*" >> "$OWN_TMUX_LOG"
[ "\$where" = own ] && [ -n "$(command -v tmux || true)" ] || exit 1
exec "$(command -v tmux || true)" "\$@"
EOF
chmod +x "$tmp/own-tmux-bin/tmux"
export PATH="$tmp/own-tmux-bin:$PATH"
own_tmux_clean() { rm -rf "${OWN_TMUX_DIR:?}"; }
own_tmux_check() {
  if grep -q '^own ' "$OWN_TMUX_LOG"; then echo "PASS the updates did ask for a tmux server (control)"
  else fail "the updates never asked for a tmux server, so the next check proves nothing"; fi
  if grep -q '^OUTSIDE' "$OWN_TMUX_LOG"; then fail "an update reached for a tmux server outside this test's own dir: $(grep -m1 '^OUTSIDE' "$OWN_TMUX_LOG")"
  else echo "PASS no update reached for a tmux server outside this test's own dir"; fi
}
