//! Process-restart journal. Unknown output lifetime always prevents release.
use super::gate::{Acquisition, Reservation, Source};
use std::{fs::{File, OpenOptions}, io::{Read, Write}, os::unix::fs::{MetadataExt, OpenOptionsExt}, path::{Path, PathBuf}};

#[derive(Clone, serde::Serialize, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Pending {
    pub acquisition: Acquisition,
    pub reservation: Option<Reservation>,
    pub output_may_exist: bool,
    #[serde(default)]
    pub output_identity: Option<super::identity::Identity>,
}
pub struct Journal { root: PathBuf, _lock: File, pub pending: Option<Pending> }
impl Drop for Journal {
    fn drop(&mut self) {
        // A concurrent fork may briefly inherit this file description before
        // CLOEXEC. Explicit unlock prevents that unrelated child extending it.
        let _=self._lock.unlock();
    }
}
impl Journal {
    pub fn open(root: &Path) -> Result<Self, String> {
        use std::os::unix::fs::DirBuilderExt;
        match std::fs::DirBuilder::new().mode(0o700).create(root) {
            Ok(()) => {},
            Err(e) if e.kind()==std::io::ErrorKind::AlreadyExists => {},
            Err(_) => return Err("journal directory unavailable".into()),
        }
        unsafe extern "C" { fn geteuid() -> u32; }
        let metadata=std::fs::symlink_metadata(root).map_err(|_|"journal directory unavailable")?;
        if !metadata.is_dir() || metadata.uid()!=unsafe{geteuid()} || metadata.mode()&0o777!=0o700 {
            return Err("invalid journal directory".into());
        }
        let lock=Self::file(&root.join("lock"),true)?;
        lock.try_lock().map_err(|_|"output supervisor already active")?;
        let pending=match Self::file(&root.join("pending.json"),false) {
            Ok(file)=>{
                let mut bytes=Vec::new();
                file.take(4097).read_to_end(&mut bytes).map_err(|_|"journal read failed")?;
                if bytes.len()>4096 {return Err("journal too large".into());}
                let pending:Pending=serde_json::from_slice(&bytes).map_err(|_|"invalid output journal")?;
                if !pending.acquisition.valid_for(Source::Spotify)
                    || pending.reservation.as_ref().is_some_and(|r|!r.valid_for(Source::Spotify))
                    || pending.output_identity.as_ref().is_some_and(|i|!i.valid())
                    || (pending.output_may_exist && pending.reservation.is_none()) {
                    return Err("invalid output journal capability".into());
                }
                Some(pending)
            },
            Err(_) if matches!(std::fs::symlink_metadata(root.join("pending.json")),Err(e) if e.kind()==std::io::ErrorKind::NotFound) => None,
            Err(error)=>return Err(error),
        };
        Ok(Self{root:root.to_owned(),_lock:lock,pending})
    }
    fn file(path:&Path, create:bool)->Result<File,String> {
        unsafe extern "C" { fn geteuid()->u32; }
        let file=OpenOptions::new().read(true).write(create).create(create).truncate(false)
            .mode(0o600).custom_flags(0x20000).open(path).map_err(|_|"journal file unavailable")?;
        let metadata=file.metadata().map_err(|_|"journal metadata unavailable")?;
        if !metadata.is_file() || metadata.nlink()!=1 || metadata.uid()!=unsafe{geteuid()} || metadata.mode()&0o777!=0o600 {
            return Err("invalid journal file".into());
        }
        Ok(file)
    }
    pub fn save(&mut self,pending:Pending)->Result<(),String> {
        let bytes=serde_json::to_vec(&pending).map_err(|_|"journal encoding failed")?;
        let mut file=Self::file(&self.root.join("pending.tmp"),true)?;
        file.set_len(0).and_then(|_|file.write_all(&bytes)).and_then(|_|file.sync_all()).map_err(|_|"journal write failed")?;
        std::fs::rename(self.root.join("pending.tmp"),self.root.join("pending.json")).map_err(|_|"journal rename failed")?;
        File::open(&self.root).and_then(|f|f.sync_all()).map_err(|_|"journal directory sync failed")?;
        self.pending=Some(pending);
        Ok(())
    }
    pub fn clear(&mut self)->Result<(),String> {
        std::fs::remove_file(self.root.join("pending.json")).map_err(|_|"journal clear failed")?;
        File::open(&self.root).and_then(|f|f.sync_all()).map_err(|_|"journal directory sync failed")?;
        self.pending=None;
        Ok(())
    }
    pub fn acquired(&mut self,reservation:&Reservation)->Result<(),String> {
        let mut pending=self.pending.clone().ok_or("missing acquisition journal")?;
        pending.reservation=Some(reservation.clone());
        self.save(pending)
    }
    pub fn identify(&mut self,identity:super::identity::Identity)->Result<(),String> {
        let mut pending=self.pending.clone().ok_or("missing acquisition journal")?;
        if pending.reservation.is_none() || !identity.valid() {return Err("invalid output identity transition".into());}
        pending.output_may_exist=true;
        pending.output_identity=Some(identity);
        self.save(pending)
    }
    pub fn output(&mut self,may_exist:bool)->Result<(),String> {
        let mut pending=self.pending.clone().ok_or("missing acquisition journal")?;
        if pending.reservation.is_none(){return Err("missing reservation journal".into());}
        pending.output_may_exist=may_exist;
        if !may_exist {pending.output_identity=None;}
        self.save(pending)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    struct Root(PathBuf);
    impl Root {
        fn new()->Self { Self(std::env::temp_dir().join(format!("output-journal-{}-{}",std::process::id(),rand::random::<u64>()))) }
    }
    impl Drop for Root {fn drop(&mut self){let _=std::fs::remove_dir_all(&self.0);}}
    fn pending()->Pending {
        serde_json::from_value(json!({"acquisition":{"request_id":"0123456789abcdef0123456789abcdef","source":"spotify"},"reservation":null,"output_may_exist":false})).unwrap()
    }
    fn ticket()->Reservation {
        serde_json::from_value(json!({"instance":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","ticket":7,"source":"spotify"})).unwrap()
    }
    #[test]
    fn request_ticket_and_output_phase_survive_restart_and_exclude_competitor() {
        let root=Root::new();
        let mut journal=Journal::open(&root.0).unwrap();
        assert!(Journal::open(&root.0).is_err());
        journal.save(pending()).unwrap();
        journal.acquired(&ticket()).unwrap();
        journal.output(true).unwrap();
        drop(journal);
        let mut loaded=Journal::open(&root.0).unwrap();
        let saved=loaded.pending.as_ref().unwrap();
        assert!(saved.output_may_exist);
        assert_eq!(serde_json::to_value(saved).unwrap()["reservation"]["ticket"],7);
        loaded.output(false).unwrap();
        loaded.clear().unwrap();
        drop(loaded);
        assert!(Journal::open(&root.0).unwrap().pending.is_none());
    }
    #[test]
    fn failed_persist_keeps_previous_recovery_record() {
        let root=Root::new();
        let mut journal=Journal::open(&root.0).unwrap();
        journal.save(pending()).unwrap();
        let before=std::fs::read(root.0.join("pending.json")).unwrap();
        std::fs::create_dir(root.0.join("pending.tmp")).unwrap();
        assert!(journal.acquired(&ticket()).is_err());
        assert!(journal.pending.as_ref().unwrap().reservation.is_none());
        assert_eq!(std::fs::read(root.0.join("pending.json")).unwrap(),before);
        std::fs::remove_dir(root.0.join("pending.tmp")).unwrap();
        journal.acquired(&ticket()).unwrap();
        drop(journal);
        assert!(Journal::open(&root.0).unwrap().pending.as_ref().unwrap().reservation.is_some());
    }
    #[test]
    fn malformed_wrong_source_and_symlink_state_are_rejected() {
        let root=Root::new();
        let mut journal=Journal::open(&root.0).unwrap();
        journal.save(pending()).unwrap();
        drop(journal);
        for value in [json!({}),json!({"acquisition":{"request_id":"0123456789abcdef0123456789abcdef"},"reservation":null,"output_may_exist":false})] {
            std::fs::write(root.0.join("pending.json"),value.to_string()).unwrap();
            assert!(Journal::open(&root.0).is_err());
        }
        std::fs::remove_file(root.0.join("pending.json")).unwrap();
        std::os::unix::fs::symlink(root.0.join("missing"),root.0.join("pending.json")).unwrap();
        assert!(Journal::open(&root.0).is_err());
    }
}
