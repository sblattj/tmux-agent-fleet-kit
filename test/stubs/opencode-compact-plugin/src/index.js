// Test stub of opencode-compact-at-token-limit (#704). An opencode lane launch is refused when the compact plugin is
// missing, so test/run_all.py points FLEET_OC_COMPACT_PLUGIN_DIR here. It loads and does nothing.
export default { id: "opencode-compact-at-token-limit", server: async () => ({}) }
