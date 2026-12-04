//! Durable latest-state delivery per turn. Contains private text; never log bodies.
use std::{
    fs::{self, File, OpenOptions},
    io::{self, Write},
    os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt},
    path::{Path, PathBuf},
    sync::Mutex,
};

pub struct Outbox {
    root: PathBuf,
    gate: Mutex<()>,
    _lease: File,
}
impl Outbox {
    pub fn open(root: &Path) -> io::Result<Self> {
        if !root.exists() {
            fs::DirBuilder::new()
                .recursive(true)
                .mode(0o700)
                .create(root)?;
        }
        let meta = fs::symlink_metadata(root)?;
        if !meta.is_dir() || meta.permissions().mode() & 0o077 != 0 {
            return Err(io::Error::other("outbox requires a private directory"));
        }
        let lease = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .mode(0o600)
            .open(root.join(".owner.lock"))?;
        lease
            .try_lock()
            .map_err(|_| io::Error::other("outbox already in use"))?;
        // Only an interrupted, unpublished temporary file can have this name.
        let mut cleaned = false;
        for entry in fs::read_dir(root)? {
            let entry = entry?;
            let name = entry.file_name();
            let name = name.to_string_lossy();
            if let Some(suffix) = name.strip_prefix(".pending-") {
                if suffix.len() == 16
                    && suffix.bytes().all(|b| b.is_ascii_hexdigit())
                    && entry.file_type()?.is_file()
                {
                    fs::remove_file(entry.path())?;
                    cleaned = true;
                }
            }
        }
        if cleaned {
            File::open(root)?.sync_all()?;
        }
        Ok(Self {
            _lease: lease,
            root: root.into(),
            gate: Mutex::new(()),
        })
    }
    fn path(&self, id: &str) -> io::Result<PathBuf> {
        if id.is_empty()
            || id.len() > 96
            || !id
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
        {
            return Err(io::Error::other("invalid event identifier"));
        }
        Ok(self.root.join(format!("{id}.json")))
    }
    pub fn put(&self, id: &str, body: &[u8]) -> io::Result<()> {
        let _guard = self.gate.lock().unwrap();
        let target = self.path(id)?;
        if body.len() > 32768 {
            return Err(io::Error::other("event too large"));
        }
        let mut total = body.len() as u64;
        let mut count = 0;
        for entry in fs::read_dir(&self.root)? {
            let entry = entry?;
            if entry.path() != target && entry.path().extension().is_some_and(|v| v == "json") {
                count += 1;
                total += entry.metadata()?.len();
            }
        }
        if count >= 256 || total > 8 * 1024 * 1024 {
            return Err(io::Error::other("outbox capacity reached"));
        }
        let temp = self
            .root
            .join(format!(".pending-{:016x}", rand::random::<u64>()));
        let result = (|| {
            let mut f = OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(&temp)?;
            f.write_all(body)?;
            f.sync_all()?;
            fs::rename(&temp, target)?;
            File::open(&self.root)?.sync_all()
        })();
        let _ = fs::remove_file(temp);
        result
    }
    pub fn pending(&self) -> io::Result<Vec<(String, Vec<u8>)>> {
        let _guard = self.gate.lock().unwrap();
        let mut rows = Vec::new();
        for entry in fs::read_dir(&self.root)? {
            let entry = entry?;
            let name = entry.file_name();
            let name = name.to_string_lossy();
            let Some(id) = name.strip_suffix(".json") else {
                continue;
            };
            let path = self.path(id)?;
            let meta = fs::symlink_metadata(&path)?;
            if !meta.is_file() || meta.len() > 32768 || meta.permissions().mode() & 0o077 != 0 {
                return Err(io::Error::other("invalid outbox file"));
            }
            rows.push((id.to_owned(), fs::read(path)?));
        }
        rows.sort_by(|a, b| a.0.cmp(&b.0));
        Ok(rows)
    }
    pub fn acknowledge(&self, id: &str, sent: &[u8]) -> io::Result<()> {
        let _guard = self.gate.lock().unwrap();
        let path = self.path(id)?;
        if fs::read(&path)? == sent {
            fs::remove_file(path)?;
            File::open(&self.root)?.sync_all()?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn root() -> PathBuf {
        std::env::temp_dir().join(format!("mipod-outbox-{:016x}", rand::random::<u64>()))
    }
    #[test]
    fn restart_recovers_and_old_ack_preserves_newer_state() {
        let path = root();
        let q = Outbox::open(&path).unwrap();
        assert!(Outbox::open(&path).is_err());
        q.put("turn-1", b"processing").unwrap();
        fs::write(path.join(".pending-0123456789abcdef"), b"interrupted").unwrap();
        drop(q);
        let q = Outbox::open(&path).unwrap();
        assert!(!path.join(".pending-0123456789abcdef").exists());
        assert_eq!(q.pending().unwrap()[0].1, b"processing");
        q.put("turn-1", b"complete").unwrap();
        q.acknowledge("turn-1", b"processing").unwrap();
        assert_eq!(q.pending().unwrap()[0].1, b"complete");
        q.acknowledge("turn-1", b"complete").unwrap();
        assert!(q.pending().unwrap().is_empty());
        fs::remove_dir_all(path).unwrap();
    }
    #[test]
    fn full_outbox_preserves_pending_and_accepts_existing_turn_update() {
        let path = root();
        let q = Outbox::open(&path).unwrap();
        for i in 0..256 {
            q.put(&format!("turn-{i}"), b"old").unwrap();
        }
        assert!(q.put("overflow", b"new").is_err());
        q.put("turn-0", b"complete").unwrap();
        assert_eq!(q.pending().unwrap().len(), 256);
        assert!(q.put("turn-0", &vec![b'x'; 32769]).is_err());
        fs::remove_dir_all(path).unwrap();
    }
    #[test]
    fn rejects_public_directory_and_traversal_and_ignores_partial_files() {
        let path = root();
        let q = Outbox::open(&path).unwrap();
        assert!(q.put("../outside", b"secret").is_err());
        fs::write(path.join(".pending-interrupted"), b"partial").unwrap();
        assert!(q.pending().unwrap().is_empty());
        fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).unwrap();
        assert!(Outbox::open(&path).is_err());
        fs::remove_dir_all(path).unwrap();
    }
}
