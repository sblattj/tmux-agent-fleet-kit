# no_host_roles.sh: source right after a test drops every FLEET_* var (issue #255).
# run_all.py points FLEET_ROLES_FILE at a file that never exists so no suite reads the box's own roles.toml (#143),
# but a test that unsets every FLEET_* var drops that shield too, and fleet_roles.path() falls back to
# $XDG_CONFIG_HOME/fleet/roles.toml or ~/.config/fleet/roles.toml. A host file with a desks list then narrows what
# desks up starts and what tick reports (WARN desks down leaves out a desk the list drops), so a test passes on one
# box and fails on another. This puts the shield back, for a run alone too. A test that wants a roles.toml sets
# FLEET_ROLES_FILE (or FLEET_CONFIG_DIR with FLEET_ROLES_FILE unset) after sourcing this.
export FLEET_ROLES_FILE="${TMPDIR:-/tmp}/tafk-tests-no-roles/roles.toml"
