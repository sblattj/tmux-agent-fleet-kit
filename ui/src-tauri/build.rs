fn main() {
    // The kit checkout this app was built from: the default place to find lib/fleet_ui.py at run time
    // (FLEET_KIT_ROOT overrides it; main.rs falls back to `fleet` on PATH and ~/.config/fleet/kit-root when it is gone). ui/src-tauri is two levels below the repo root. The path is baked into the
    // local binary only, never into the repo.
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let root = root.canonicalize().unwrap_or(root);
    println!("cargo:rustc-env=FLEET_KIT_ROOT_BUILD={}", root.display());
    tauri_build::build()
}
