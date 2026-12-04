//! Linux process identity. Observation never signals a PID that may be reused.
#[derive(Clone,Debug,serde::Serialize,serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Identity { pid:u32, start_ticks:u64, boot_id:String }
fn valid_boot(value:&str)->bool {
    value.len()==36 && value.bytes().enumerate().all(|(i,b)| {
        if [8,13,18,23].contains(&i) {b==b'-'} else {b.is_ascii_digit() || (b'a'..=b'f').contains(&b)}
    })
}
fn boot()->Result<String,String> {
    let value=std::fs::read_to_string("/proc/sys/kernel/random/boot_id").map_err(|_|"boot identity unavailable")?;
    let value=value.trim();
    if !valid_boot(value) {return Err("invalid boot identity".into());}
    Ok(value.to_owned())
}
fn parse_stat(stat:&str)->Result<(char,u64),String> {
    // comm may contain spaces and parentheses. Numeric fields follow the last ).
    let (_,tail)=stat.rsplit_once(')').ok_or("invalid process identity")?;
    let fields:Vec<_>=tail.split_whitespace().collect();
    let state=fields.first().filter(|s|s.len()==1).and_then(|s|s.chars().next()).ok_or("invalid process state")?;
    let start=fields.get(19).and_then(|s|s.parse::<u64>().ok()).filter(|n|*n>0).ok_or("invalid process start")?;
    Ok((state,start))
}
impl Identity {
    pub fn valid(&self)->bool {self.pid>1 && self.pid<=i32::MAX as u32 && self.start_ticks>0 && valid_boot(&self.boot_id)}
    pub fn capture(pid:u32)->Result<Self,String> {
        let boot_id=boot()?;
        let stat=std::fs::read_to_string(format!("/proc/{pid}/stat")).map_err(|_|"output identity unavailable")?;
        let (_,start_ticks)=parse_stat(&stat)?;
        let identity=Self{pid,start_ticks,boot_id};
        if !identity.valid(){return Err("invalid output identity".into());}
        Ok(identity)
    }
    pub fn at_start_gate(&self)->Result<bool,String> {
        if !self.valid() || boot()?!=self.boot_id {return Err("output identity changed".into());}
        let stat=std::fs::read_to_string(format!("/proc/{}/stat",self.pid)).map_err(|_|"output identity unavailable")?;
        let (state,start)=parse_stat(&stat)?;
        if start!=self.start_ticks {return Err("output identity changed".into());}
        Ok(state=='T')
    }
    pub fn stopped(&self)->Result<bool,String> {
        if !self.valid(){return Err("invalid saved output identity".into());}
        if boot()?!=self.boot_id {return Ok(true);}
        match std::fs::read_to_string(format!("/proc/{}/stat",self.pid)) {
            Ok(stat)=>{
                let (state,start)=parse_stat(&stat)?;
                Ok(start!=self.start_ticks || matches!(state,'Z'|'X'|'x'))
            },
            Err(e) if e.kind()==std::io::ErrorKind::NotFound=>Ok(true),
            Err(_)=>Err("output lifetime unavailable".into()),
        }
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn proc_stat_handles_parentheses_and_rejects_missing_start() {
        let mut fields=vec!["0";20];fields[0]="S";fields[19]="123";
        assert_eq!(parse_stat(&format!("123 (a name ) with (parens)) {}",fields.join(" "))).unwrap(),('S',123));
        assert!(parse_stat("123 (test) S 0").is_err());
    }
    #[test]
    fn live_process_is_not_stopped_and_reused_identity_is_distinct() {
        let identity=Identity::capture(std::process::id()).unwrap();
        assert!(!identity.stopped().unwrap());
        let mut reused=identity.clone();reused.start_ticks+=1;
        assert!(reused.stopped().unwrap());
        reused.pid=0;assert!(reused.stopped().is_err());
    }
    #[test]
    fn real_child_is_stopped_after_exit_and_reap() {
        let mut child=std::process::Command::new("sleep").arg("60").spawn().unwrap();
        let identity=Identity::capture(child.id()).unwrap();
        assert!(!identity.stopped().unwrap());
        child.kill().unwrap();child.wait().unwrap();
        assert!(identity.stopped().unwrap());
    }
}
