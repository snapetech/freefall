#[cfg(any(unix, windows))]
#[test]
fn non_unicode_private_target_returns_a_usage_error() {
    use std::ffi::OsString;
    use std::process::Command;

    #[cfg(windows)]
    let target = {
        use std::os::windows::ffi::OsStringExt;
        OsString::from_wide(&[0xd800]) // Unpaired high surrogate.
    };
    #[cfg(unix)]
    let target = {
        use std::os::unix::ffi::OsStringExt;
        OsString::from_vec(b"app-\xff".to_vec())
    };

    let out = Command::new(env!("CARGO_BIN_EXE_freefall-windows"))
        .args(["--fake", "--private"])
        .arg(target)
        .args(["--text", "test", "--seconds", "0"])
        .output()
        .unwrap();
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(2), "{stderr}");
    assert_eq!(stderr.trim(), "error: command-line arguments must be valid Unicode");
    assert!(out.stdout.is_empty());
}
