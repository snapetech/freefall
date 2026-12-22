//! Read the installed client's version without a brain or desktop backends.

use std::process::Command;

#[test]
fn version_prints_the_full_client_version_and_exits() {
    let result = Command::new(env!("CARGO_BIN_EXE_freefall-linux"))
        .arg("--version")
        .env_remove("DISPLAY")
        .env_remove("WAYLAND_DISPLAY")
        .output()
        .unwrap();
    assert!(result.status.success(), "{}", String::from_utf8_lossy(&result.stderr));
    assert_eq!(
        String::from_utf8(result.stdout).unwrap().trim_end(),
        concat!("freefall-linux ", env!("CARGO_PKG_VERSION")),
    );
    assert!(result.stderr.is_empty());
}
