//! Foreground local ambient controller candidate; does not require NAS or HA.
//! Do not install until native/Spotify/alarm pre-output hooks are coordinated.
#[path = "../../../deploy/ambient/source-owner.rs"]
mod source_owner;
#[path = "../../../deploy/ambient/control.rs"]
mod control;
use source_owner::{Activity, Asset, Backend, Error, Observation, Owner, Source};
use serde_json::{json, Value};
use std::{fs::{File, OpenOptions}, os::unix::fs::{OpenOptionsExt, MetadataExt}, io::Read, path::Path, process::{Child, Command, Stdio}, time::{Duration, Instant}};

const HOME: &str = "/data/mipod/ambient";
const CONTROL_DIR:&str="/tmp/mipod-ambient";
fn private_control_directory(path:&Path)->std::io::Result<()> {
    use std::os::unix::fs::DirBuilderExt;
    unsafe extern "C" { fn geteuid()->u32; }
    match std::fs::DirBuilder::new().mode(0o700).create(path) {
        Ok(())=>{},
        Err(e) if e.kind()==std::io::ErrorKind::AlreadyExists=>{},
        Err(e)=>return Err(e),
    }
    let metadata=std::fs::symlink_metadata(path)?;
    if !metadata.is_dir() || metadata.uid()!=unsafe{geteuid()} || metadata.mode()&0o777!=0o700 {
        return Err(std::io::Error::from(std::io::ErrorKind::PermissionDenied));
    }
    Ok(())
}
async fn serve()->Result<(),Box<dyn std::error::Error>> {
    use std::os::unix::fs::{FileTypeExt,PermissionsExt};
    unsafe extern "C" { fn geteuid()->u32; }
    let _exclusive=output_lock(Path::new("/tmp/mipod-ambient.lock"))?;
    private_control_directory(Path::new(CONTROL_DIR))?;
    let path=Path::new(CONTROL_DIR).join("control.sock");
    match std::fs::symlink_metadata(&path) {
        Ok(metadata) if metadata.file_type().is_socket() && metadata.uid()==unsafe{geteuid()}=>std::fs::remove_file(&path)?,
        Ok(_)=>return Err("invalid control socket".into()),
        Err(e) if e.kind()==std::io::ErrorKind::NotFound=>{},
        Err(e)=>return Err(e.into()),
    }
    let listener=tokio::net::UnixListener::bind(&path)?;
    std::fs::set_permissions(&path,std::fs::Permissions::from_mode(0o600))?;
    let instance=format!("{:032x}",rand::random::<u128>());
    let mut owner=Owner::new(Local);
    let mut termination=tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())?;
    let mut interrupt=tokio::signal::unix::signal(tokio::signal::unix::SignalKind::interrupt())?;
    let mut timer=tokio::time::interval(Duration::from_millis(200));
    loop {
        tokio::select! {
            _=termination.recv()=>break,
            _=interrupt.recv()=>break,
            _=timer.tick()=>{let _=owner.tick(Instant::now());},
            incoming=listener.accept()=>{
                let (mut stream,_)=incoming?;
                if stream.peer_cred()?.uid()!=unsafe{geteuid()}{continue;}
                // One command at a time; no concurrent source mutations.
                let _=control::exchange(&mut stream,&mut owner,&instance).await;
            },
        }
    }
    owner.stop().map_err(|e|format!("stop: {e:?}"))?;
    std::fs::remove_file(path)?;
    Ok(())
}
async fn request(payload:&str)->Result<(),Box<dyn std::error::Error>> {
    use tokio::io::{AsyncReadExt,AsyncWriteExt};
    if payload.len()>4096 || payload.contains('\n') || !serde_json::from_str::<Value>(payload)?.is_object(){return Err("invalid request".into());}
    let reply=tokio::time::timeout(Duration::from_secs(60),async {
        let mut stream=tokio::net::UnixStream::connect(Path::new(CONTROL_DIR).join("control.sock")).await?;
        stream.write_all(payload.as_bytes()).await?;
        stream.write_all(b"\n").await?;
        let mut reply=Vec::new();
        stream.take(8193).read_to_end(&mut reply).await?;
        if reply.len()>8192{return Err(std::io::Error::from(std::io::ErrorKind::InvalidData));}
        Ok::<_,std::io::Error>(reply)
    }).await??;
    let value:Value=serde_json::from_slice(&reply)?;
    println!("{value}");
    if value["ok"]!=true{return Err("command not confirmed".into());}
    Ok(())
}
fn output_lock(path:&Path)->Result<File,Box<dyn std::error::Error>>{
    unsafe extern "C" { fn geteuid()->u32; }
    let file=OpenOptions::new().read(true).write(true).create(true).truncate(false)
        .mode(0o600).custom_flags(0x20000).open(path)?; // Linux O_NOFOLLOW
    let metadata=file.metadata()?;
    if !metadata.is_file() || metadata.nlink()!=1 || metadata.uid()!=unsafe{geteuid()} || metadata.mode()&0o777!=0o600 {
        return Err("invalid ambient lock file".into());
    }
    file.try_lock()?;
    Ok(file)
}
fn run(program: &str, arguments: &[&str]) -> Result<Value, Error> {
    let mut child = Command::new(program).args(arguments).stdin(Stdio::null())
        .stdout(Stdio::piped()).stderr(Stdio::null()).spawn().map_err(|_|Error::Unknown)?;
    // Read concurrently so a large native reply cannot deadlock the child pipe.
    let stdout = child.stdout.take().ok_or(Error::Unknown)?;
    let reader = std::thread::spawn(move || {
        let mut data=Vec::new(); stdout.take(65537).read_to_end(&mut data).map(|_|data)
    });
    let until=Instant::now()+Duration::from_secs(4);
    let status=loop {
        match child.try_wait() {
            Ok(Some(status))=>break Some(status),
            Ok(None) if Instant::now()<until=>std::thread::sleep(Duration::from_millis(10)),
            _=>{let _=child.kill();let _=child.wait();break None;}
        }
    };
    let data=reader.join().map_err(|_|Error::Unknown)?.map_err(|_|Error::Unknown)?;
    if !status.is_some_and(|s|s.success()) || data.len()>65536 {return Err(Error::Unknown);}
    serde_json::from_slice(&data).map_err(|_|Error::Unknown)
}
fn local(port:u16,endpoint:&str,payload:Value)->Result<Value,Error>{
    let address=format!("http://127.0.0.1:{port}/{endpoint}");
    run("wget",&["-T","2","-qO-","--header=Content-Type: application/json",
        &format!("--post-data={payload}"),&address])
}
fn native(service:&str,method:&str,payload:Value)->Result<Value,Error>{
    let mut value=run("ubus",&["-t","2","call",service,method,&payload.to_string()])?;
    if value.get("code").is_some_and(|v|v.as_i64()!=Some(0)){return Err(Error::Unconfirmed);}
    if let Some(info)=value["info"].as_str(){
        value["info"]=serde_json::from_str(info).map_err(|_|Error::Unknown)?;
    }
    Ok(value)
}
fn spotify_activity(value:Result<Value,Error>)->Activity{
    match value {
        Ok(v) if v.get("error").is_none_or(Value::is_null)=>match v["activity"].as_str(){
            Some("active")=>Activity::Active,
            Some("inactive")=>Activity::Inactive,
            _=>Activity::Unknown,
        },
        _=>Activity::Unknown,
    }
}
fn bluetooth_activity(value:Result<Value,Error>)->Activity{
    let Ok(v)=value else{return Activity::Unknown;};
    let Some(devices)=v["info"]["devices_list"].as_array() else{return Activity::Unknown;};
    let mut active=false;
    for device in devices {
        match &device["connect"] {
            Value::Bool(true)=>active=true,
            Value::Bool(false)=>{},
            Value::String(s) if s=="true"=>active=true,
            Value::String(s) if s=="false"=>{},
            _=>return Activity::Unknown,
        }
    }
    // A connected native device is conservatively considered active, even if
    // its playback flag is absent. Disconnect is an explicit source switch.
    if active {Activity::Active}else{Activity::Inactive}
}
fn alarm_activity(value:Result<Value,Error>)->Activity{
    match value {
        Ok(v) if v["ok"]==true && v.get("active").is_some() && v.get("restore_pending").is_some()=>{
            if v["active"].is_null() && v["restore_pending"].is_null(){Activity::Inactive}else{Activity::Active}
        },
        _=>Activity::Unknown,
    }
}
struct Local;
impl Backend for Local {
    type Player=Child;
    fn observe(&mut self)->Observation{
        Observation{
            alarm:alarm_activity(local(12012,"alarms",json!({"action":"list"}))),
            spotify:spotify_activity(local(12010,"control",json!({"action":"playback_state"}))),
            bluetooth:bluetooth_activity(native("mibt","status",json!({}))),
        }
    }
    fn stop_source(&mut self,source:Source)->Result<(),Error>{
        match source {
            Source::Spotify=>{let v=local(12010,"control",json!({"action":"pause"}))?;
                if v["paused"]!=true {return Err(Error::Unconfirmed);}},
            Source::Bluetooth=>{native("mibt","disconnect",json!({}))?;},
        }
        Ok(())
    }
    fn launch(&mut self,asset:Asset)->Result<Child,Error>{
        let name=match asset{Asset::White=>"white",Asset::Soft=>"soft",Asset::Deep=>"deep"};
        Command::new(format!("{HOME}/loop-player")).arg(format!("{HOME}/assets/{name}.wav"))
            .stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null())
            .spawn().map_err(|_|Error::Output)
    }
    fn terminate(&mut self,player:&mut Child)->Result<(),Error>{
        if player.try_wait().map_err(|_|Error::Output)?.is_some(){return Ok(());}
        // SIGTERM lets the loop transport drain/reap its aplay child.
        let status=Command::new("kill").args(["-TERM",&player.id().to_string()]).status().map_err(|_|Error::Output)?;
        if !status.success() && player.try_wait().map_err(|_|Error::Output)?.is_none(){return Err(Error::Output);}
        let until=Instant::now()+Duration::from_secs(3);
        loop {
            if player.try_wait().map_err(|_|Error::Output)?.is_some(){return Ok(());}
            if Instant::now()>=until{return Err(Error::Output);}
            std::thread::sleep(Duration::from_millis(10));
        }
    }
    fn alive(&mut self,player:&mut Child)->bool{matches!(player.try_wait(),Ok(None))}
    fn settle(&mut self){std::thread::sleep(Duration::from_millis(300));}
    fn set_volume(&mut self,volume:u8)->Result<(),Error>{native("mediaplayer","player_set_volume",json!({"volume":volume,"tts_silence":true}))?;Ok(())}
    fn volume(&mut self)->Result<u8,Error>{
        native("mediaplayer","player_get_play_status",json!({}))?["info"]["volume"].as_u64()
            .filter(|v|*v<=100).map(|v|v as u8).ok_or(Error::Unknown)
    }
}
#[tokio::main(flavor="current_thread")]
async fn main()->Result<(),Box<dyn std::error::Error>>{
    let arguments:Vec<String>=std::env::args().skip(1).collect();
    if arguments.as_slice()==["serve"]{return serve().await;}
    if arguments.len()==2 && arguments[0]=="request"{return request(&arguments[1]).await;}
    if arguments.as_slice()==["status"]{
        let observed=Local.observe();
        println!("{}",json!({"spotify":format!("{:?}",observed.spotify),"bluetooth":format!("{:?}",observed.bluetooth),"alarm":format!("{:?}",observed.alarm)}));
        return Ok(());
    }
    // Installation is deliberately not performed by this executable.
    if arguments.len()<2 || arguments.len()>3 || arguments[0]!="play"{
        return Err("usage: mipod-ambient serve | request JSON | status | play white|soft|deep [0..100]".into());
    }
    let asset=match arguments[1].as_str(){"white"=>Asset::White,"soft"=>Asset::Soft,"deep"=>Asset::Deep,_=>return Err("invalid asset".into())};
    let volume=arguments.get(2).map(|v|v.parse::<u32>()).transpose()?;
    if volume.is_some_and(|v|v>100){return Err("invalid volume".into());}
    if !Path::new(HOME).is_dir(){return Err("ambient assets are not installed".into());}
    let _exclusive=output_lock(Path::new("/tmp/mipod-ambient.lock"))?;
    // Register signals before any operation can start output.
    let mut termination=tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())?;
    let mut interrupt=tokio::signal::unix::signal(tokio::signal::unix::SignalKind::interrupt())?;
    let mut owner=Owner::new(Local);
    let generation=owner.start(asset).map_err(|e|format!("start: {e:?}"))?;
    if let Some(volume)=volume {
        if let Err(error)=owner.set_volume(generation,volume){let _=owner.stop();return Err(format!("volume: {error:?}").into());}
    }
    let mut timer=tokio::time::interval(Duration::from_millis(200));
    let result=loop {
        tokio::select!{
            _=termination.recv()=>break Ok(()),
            _=interrupt.recv()=>break Ok(()),
            _=timer.tick()=>{
                if let Err(error)=owner.monitor(){break Err(format!("monitor: {error:?}"));}
                if owner.state().1.is_none(){break Ok(());}
            }
        }
    };
    owner.stop().map_err(|e|format!("stop: {e:?}"))?;
    result.map_err(Into::into)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn control_directory_rejects_symlink_and_public_directory(){
        use std::os::unix::fs::PermissionsExt;
        let root=std::env::temp_dir().join(format!("ambient-dir-{}-{}",std::process::id(),rand::random::<u64>()));
        std::fs::create_dir(&root).unwrap();
        let private=root.join("private");
        private_control_directory(&private).unwrap();
        private_control_directory(&private).unwrap();
        let alias=root.join("alias");
        std::os::unix::fs::symlink(&private,&alias).unwrap();
        assert!(private_control_directory(&alias).is_err());
        std::fs::set_permissions(&private,std::fs::Permissions::from_mode(0o755)).unwrap();
        assert!(private_control_directory(&private).is_err());
        std::fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn exclusive_lock_rejects_competing_owner_and_symlink(){
        let root=std::env::temp_dir().join(format!("ambient-lock-{}-{}",std::process::id(),std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_nanos()));
        std::fs::create_dir(&root).unwrap();
        let path=root.join("lock");
        let first=output_lock(&path).unwrap();
        assert!(output_lock(&path).is_err());
        let alias=root.join("alias");
        std::os::unix::fs::symlink(&path,&alias).unwrap();
        assert!(output_lock(&alias).is_err());
        drop(first);
        drop(output_lock(&path).unwrap());
        std::fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn observations_never_treat_missing_or_failed_replies_as_idle(){
        for value in [json!({}),json!({"playing":false}),json!({"playing":true,"paused":true}),json!({"error":"offline","playing":false,"paused":false})]{assert_eq!(spotify_activity(Ok(value)),Activity::Unknown);}
        assert_eq!(spotify_activity(Ok(json!({"activity":"inactive"}))),Activity::Inactive);
        assert_eq!(spotify_activity(Ok(json!({"activity":"active"}))),Activity::Active);
        assert_eq!(spotify_activity(Ok(json!({"activity":"unknown"}))),Activity::Unknown);
        assert_eq!(spotify_activity(Ok(json!({"activity":"inactive","error":"unavailable"}))),Activity::Unknown);
        assert_eq!(bluetooth_activity(Ok(json!({"info":{"devices_list":[]}}))),Activity::Inactive);
        assert_eq!(bluetooth_activity(Ok(json!({"info":{"devices_list":[{"connect":"true"}]}}))),Activity::Active);
        assert_eq!(bluetooth_activity(Ok(json!({"info":{"devices_list":[{}]}}))),Activity::Unknown);
        assert_eq!(alarm_activity(Ok(json!({"ok":true}))),Activity::Unknown);
        assert_eq!(alarm_activity(Ok(json!({"ok":true,"active":null}))),Activity::Unknown);
        assert_eq!(alarm_activity(Ok(json!({"ok":true,"active":null,"restore_pending":30}))),Activity::Active);
        assert_eq!(alarm_activity(Ok(json!({"ok":true,"active":null,"restore_pending":null}))),Activity::Inactive);
    }
}
