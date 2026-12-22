//! The portal restore tokens on disk (Linux only).
//!
//! A restore token brings back a screen grant without a dialog, so only the
//! user may read or replace it. The folder must be a real directory owned by
//! the current uid; one with group or other bits is tightened to 0700 first.
//! The file must be a regular file owned by the current uid with no group or
//! other bits, and a link at its path is never followed. When any of this
//! does not hold, nothing is stored or loaded and the portal shows its dialog.
//! A token is written to a fresh 0600 file in the same folder, synced, then
//! renamed over the old one, so a reader never sees half a token.

use std::fs::{self, File, OpenOptions};
use std::io::{Read, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::PathBuf;

use crate::portal::Grant;

/// Group and other bits.
const PRIVATE: u32 = 0o077;

/// Whether a folder or file may hold a token: the right kind (not a link),
/// owned by `uid`, and no group or other bits.
fn private_and_mine(right_kind: bool, owner: u32, mode: u32, uid: u32) -> bool {
    right_kind && owner == uid && mode & PRIVATE == 0
}

/// The restore token files, in one folder, trusted only when the current
/// uid (`uid`) owns them.
pub struct TokenStore {
    dir: PathBuf,
    uid: u32,
}

impl TokenStore {
    /// The store under `$XDG_STATE_HOME/freefall/` (or `~/.local/state/freefall/`).
    pub fn from_env() -> Option<Self> {
        let path = crate::portal::token_path(Grant::ScreenCast, &|k| std::env::var(k).ok())?;
        // SAFETY: getuid has no preconditions and cannot fail.
        let uid = unsafe { libc::getuid() };
        Some(Self::new(path.parent()?.to_path_buf(), uid))
    }

    pub fn new(dir: PathBuf, uid: u32) -> Self {
        Self { dir, uid }
    }

    fn path(&self, grant: Grant) -> PathBuf {
        self.dir.join(grant.token_file())
    }

    /// Make sure the folder exists, is a real directory owned by the user,
    /// and is 0700 (tightened when it is looser).
    fn trusted_dir(&self, create: bool) -> Result<(), String> {
        if create && fs::symlink_metadata(&self.dir).is_err() {
            use std::os::unix::fs::DirBuilderExt;
            fs::DirBuilder::new()
                .recursive(true)
                .mode(0o700)
                .create(&self.dir)
                .map_err(|e| format!("cannot create the token folder: {e}"))?;
        }
        let m = fs::symlink_metadata(&self.dir).map_err(|e| format!("token folder: {e}"))?;
        if !m.file_type().is_dir() {
            return Err("the token folder is not a directory".into());
        }
        if m.uid() != self.uid {
            return Err("the token folder belongs to another user".into());
        }
        if m.mode() & PRIVATE != 0 {
            fs::set_permissions(&self.dir, fs::Permissions::from_mode(0o700))
                .map_err(|e| format!("cannot make the token folder private: {e}"))?;
            let m = fs::symlink_metadata(&self.dir).map_err(|e| format!("token folder: {e}"))?;
            if !private_and_mine(m.file_type().is_dir(), m.uid(), m.mode(), self.uid) {
                return Err("the token folder is not private".into());
            }
        }
        Ok(())
    }

    /// The kept token of a grant, or None (no token, or one that is not
    /// safe to trust: the portal then shows its dialog).
    pub fn load(&self, grant: Grant) -> Option<String> {
        self.trusted_dir(false).ok()?;
        let f = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(self.path(grant))
            .ok()?;
        let m = f.metadata().ok()?;
        if !private_and_mine(m.file_type().is_file(), m.uid(), m.mode(), self.uid) {
            return None;
        }
        let mut t = String::new();
        (&f).take(64 * 1024).read_to_string(&mut t).ok()?;
        let t = t.trim();
        (!t.is_empty()).then(|| t.to_string())
    }

    /// Keep a grant's token for the next run: a new 0600 file in the same
    /// folder (never through a link), synced, then renamed over the old one.
    pub fn save(&self, grant: Grant, token: &str) -> Result<(), String> {
        self.trusted_dir(true)?;
        let path = self.path(grant);
        let tmp = self
            .dir
            .join(format!(".{}.{}.tmp", grant.token_file(), std::process::id()));
        // A temp file left by a crashed run with the same pid.
        let _ = fs::remove_file(&tmp);
        let written = (|| {
            let mut f: File = OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .custom_flags(libc::O_NOFOLLOW)
                .open(&tmp)
                .map_err(|e| format!("cannot create the token file: {e}"))?;
            // The umask can only take bits away; set 0600 again all the same.
            f.set_permissions(fs::Permissions::from_mode(0o600))
                .map_err(|e| e.to_string())?;
            f.write_all(token.as_bytes()).map_err(|e| e.to_string())?;
            f.sync_all().map_err(|e| e.to_string())?;
            fs::rename(&tmp, &path).map_err(|e| e.to_string())?;
            // Make the rename itself durable.
            if let Ok(d) = File::open(&self.dir) {
                let _ = d.sync_all();
            }
            Ok(())
        })();
        if written.is_err() {
            let _ = fs::remove_file(&tmp);
        }
        written
    }

    /// Drop a grant's token (a link at its path is removed, not followed).
    pub fn forget(&self, grant: Grant) -> Result<(), String> {
        match fs::remove_file(self.path(grant)) {
            Err(e) if e.kind() != std::io::ErrorKind::NotFound => Err(e.to_string()),
            _ => Ok(()),
        }
    }
}

/// `--forget-grants`: delete every kept token. The next runs show the
/// portal dialog again.
pub fn forget_all() -> Result<Vec<PathBuf>, String> {
    let store = TokenStore::from_env().ok_or("no HOME or XDG_STATE_HOME: there are no kept grants")?;
    let mut gone = Vec::new();
    for grant in [Grant::ScreenCast, Grant::RemoteDesktop] {
        store.forget(grant)?;
        gone.push(store.path(grant));
    }
    Ok(gone)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;
    use std::path::Path;

    fn me() -> u32 {
        unsafe { libc::getuid() }
    }

    fn scratch(name: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!("freefall-grants-{}-{name}", std::process::id()));
        let _ = fs::remove_dir_all(&d);
        fs::create_dir_all(&d).unwrap();
        d
    }

    fn mode(p: &Path) -> u32 {
        fs::symlink_metadata(p).unwrap().mode() & 0o777
    }

    #[test]
    fn saves_0600_in_a_0700_folder_and_loads_it_back() {
        let root = scratch("roundtrip");
        let store = TokenStore::new(root.join("freefall"), me());
        assert_eq!(store.load(Grant::ScreenCast), None);
        store.save(Grant::ScreenCast, "tok-1").unwrap();
        store.save(Grant::ScreenCast, "tok-2").unwrap();
        assert_eq!(store.load(Grant::ScreenCast).as_deref(), Some("tok-2"));
        assert_eq!(mode(&root.join("freefall")), 0o700);
        assert_eq!(mode(&store.path(Grant::ScreenCast)), 0o600);
        let names: Vec<_> = fs::read_dir(root.join("freefall"))
            .unwrap()
            .map(|e| e.unwrap().file_name())
            .collect();
        assert_eq!(names.len(), 1, "no temp file is left: {names:?}");
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_link_at_the_token_path_is_not_followed() {
        let root = scratch("symlink");
        let dir = root.join("freefall");
        fs::create_dir(&dir).unwrap();
        fs::set_permissions(&dir, fs::Permissions::from_mode(0o700)).unwrap();
        let victim = root.join("victim");
        fs::write(&victim, "keep me").unwrap();
        fs::set_permissions(&victim, fs::Permissions::from_mode(0o644)).unwrap();
        let store = TokenStore::new(dir.clone(), me());
        symlink(&victim, store.path(Grant::ScreenCast)).unwrap();
        // Load does not read through the link.
        fs::set_permissions(&victim, fs::Permissions::from_mode(0o600)).unwrap();
        assert_eq!(store.load(Grant::ScreenCast), None);
        fs::set_permissions(&victim, fs::Permissions::from_mode(0o644)).unwrap();
        // Save replaces the link itself; the target keeps its bytes and mode.
        store.save(Grant::ScreenCast, "tok").unwrap();
        assert_eq!(fs::read_to_string(&victim).unwrap(), "keep me");
        assert_eq!(mode(&victim), 0o644);
        let at = fs::symlink_metadata(store.path(Grant::ScreenCast)).unwrap();
        assert!(at.file_type().is_file() && at.mode() & 0o777 == 0o600);
        assert_eq!(store.load(Grant::ScreenCast).as_deref(), Some("tok"));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn an_existing_loose_folder_is_tightened_to_0700() {
        let root = scratch("loose-dir");
        let dir = root.join("freefall");
        fs::create_dir(&dir).unwrap();
        fs::set_permissions(&dir, fs::Permissions::from_mode(0o755)).unwrap();
        let store = TokenStore::new(dir.clone(), me());
        store.save(Grant::RemoteDesktop, "r").unwrap();
        assert_eq!(mode(&dir), 0o700);
        // Loosened again later: load tightens it before reading.
        fs::set_permissions(&dir, fs::Permissions::from_mode(0o775)).unwrap();
        assert_eq!(store.load(Grant::RemoteDesktop).as_deref(), Some("r"));
        assert_eq!(mode(&dir), 0o700);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn only_a_private_file_of_the_user_is_trusted() {
        assert!(private_and_mine(true, 1000, 0o100600, 1000));
        assert!(!private_and_mine(true, 1001, 0o100600, 1000), "another user's file");
        assert!(!private_and_mine(true, 0, 0o100600, 1000), "root's file");
        assert!(!private_and_mine(true, 1000, 0o100640, 1000), "group bits");
        assert!(!private_and_mine(true, 1000, 0o100604, 1000), "other bits");
        assert!(!private_and_mine(false, 1000, 0o120600, 1000), "a link or another kind");
    }

    #[test]
    fn refuses_foreign_owned_or_loose_files_and_folders() {
        let root = scratch("refuse");
        let dir = root.join("freefall");
        let store = TokenStore::new(dir.clone(), me());
        store.save(Grant::ScreenCast, "tok").unwrap();
        // A file with group or other bits is not trusted.
        fs::set_permissions(store.path(Grant::ScreenCast), fs::Permissions::from_mode(0o640)).unwrap();
        assert_eq!(store.load(Grant::ScreenCast), None);
        fs::set_permissions(store.path(Grant::ScreenCast), fs::Permissions::from_mode(0o600)).unwrap();
        assert_eq!(store.load(Grant::ScreenCast).as_deref(), Some("tok"));
        // Seen as another user, the folder and the file are foreign: refused.
        let other = TokenStore::new(dir.clone(), me() + 1);
        assert_eq!(other.load(Grant::ScreenCast), None);
        assert!(other.save(Grant::ScreenCast, "evil").is_err());
        assert_eq!(store.load(Grant::ScreenCast).as_deref(), Some("tok"), "untouched");
        // A folder that is a link is refused too.
        let link = root.join("linked");
        symlink(&dir, &link).unwrap();
        let via_link = TokenStore::new(link, me());
        assert_eq!(via_link.load(Grant::ScreenCast), None);
        assert!(via_link.save(Grant::ScreenCast, "x").is_err());
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn forget_deletes_a_token_and_is_quiet_when_none() {
        let root = scratch("forget");
        let store = TokenStore::new(root.join("freefall"), me());
        store.save(Grant::ScreenCast, "stale").unwrap();
        store.forget(Grant::ScreenCast).unwrap();
        assert_eq!(store.load(Grant::ScreenCast), None);
        assert!(!store.path(Grant::ScreenCast).exists());
        store.forget(Grant::ScreenCast).unwrap();
        fs::remove_dir_all(root).unwrap();
    }
}
