//! Candidate Spotify output supervisor. Install only with the complete source
//! arbitration release; neither this executable nor its marker is deployed yet.
#[path = "../../../deploy/ambient/alarm-gate.rs"]
mod gate;
#[path = "../../../deploy/ambient/output-journal.rs"]
mod journal;
#[path = "../../../deploy/ambient/output-identity.rs"]
mod identity;
use journal::{Journal, Pending};
use gate::{Acquisition, Reservation, Source};
use std::{future::Future, path::Path, process::Stdio, time::Duration};
use tokio::process::{Child, Command};

const MARKER: &str = "/data/mipod/ambient/enabled";
const SOCKET: &str = "/tmp/mipod-ambient/control.sock";

const OUTPUT_CONTEXT_ENV: &str = "MIPOD_SPOTIFY_OUTPUT_CONTEXT";

fn output_request(marker: &Path, context: Option<&std::ffi::OsStr>) -> Result<Acquisition, String> {
    let normal = Acquisition::for_source(marker, Source::Spotify)?
        .ok_or("source coordination is not enabled")?;
    let Some(context) = context else { return Ok(normal); };
    let value = context.to_str().filter(|value| !value.is_empty() && value.len() <= 1024)
        .ok_or("invalid output context")?;
    let request: Acquisition = serde_json::from_str(value).map_err(|_| "invalid output context")?;
    if !request.valid_for(Source::Spotify) || !request.is_delegated() {
        return Err("invalid delegated output context".into());
    }
    request.output_attempt()
}

/// Do not drop a possibly granted acquisition when cancellation arrives. Retry
/// its same request id until the grant is known, then close it without output.
async fn acquire(
    request: &Acquisition,
    socket: &Path,
    stopping: &mut bool,
    stop: &mut std::pin::Pin<Box<impl Future<Output = ()>>>,
    retry: Duration,
) -> Option<Reservation> {
    loop {
        if *stopping && request.is_delegated() {
            match request.cancel_delegated(socket).await {
                Ok(outcome)=>return outcome,
                Err(_)=>{tokio::time::sleep(retry).await;continue;},
            }
        }
        let pending = request.acquire(socket);
        tokio::pin!(pending);
        let result = if *stopping {
            pending.await
        } else {
            tokio::select! {
                result = &mut pending => result,
                _ = stop.as_mut() => { *stopping = true; pending.await },
            }
        };
        if let Ok(reservation) = result { return Some(reservation); }
        // Unknown grants remain fail-closed. Never log the request id/ticket.
        if *stopping {
            tokio::time::sleep(retry).await;
        } else {
            tokio::select! {
                _ = tokio::time::sleep(retry) => {},
                _ = stop.as_mut() => *stopping = true,
            }
        }
    }
}

async fn release(reservation: &Reservation, socket: &Path, retry: Duration, journal: &mut Journal) -> Result<(), String> {
    journal.acquired(reservation)?;
    if journal.pending.as_ref().is_some_and(|p|p.output_may_exist) { return Err("output stop unconfirmed".into()); }
    // Output has already been reaped. Retain the capability on lost replies.
    while reservation.release(socket).await.is_err() {
        tokio::time::sleep(retry).await;
    }
    journal.clear()
}

fn parent_death(command: &mut Command) {
    let supervisor = std::process::id();
    // Only async-signal-safe system calls run between fork and exec. Kill the
    // direct output if this supervisor is killed, including the pre-exec race.
    unsafe {
        command.pre_exec(move || {
            unsafe extern "C" {
                fn prctl(option: i32, ...) -> i32;
                fn getppid() -> i32;
            }
            if prctl(1, 9, 0, 0, 0) != 0 || getppid() as u32 != supervisor {
                return Err(std::io::Error::from(std::io::ErrorKind::Interrupted));
            }
            Ok(())
        });
    }
}

async fn terminate(child: &mut Child) -> Result<(), String> {
    if child.try_wait().map_err(|_| "output state unavailable")?.is_none() {
        if child.start_kill().is_err()
            && child.try_wait().map_err(|_| "output state unavailable")?.is_none()
        { return Err("output termination failed".into()); }
        child.wait().await.map_err(|_| "output exit unconfirmed")?;
    }
    Ok(())
}

/// PCM goes directly from inherited stdin to the one supervised output child.
/// Control checks run separately and cannot stall the audio pipe.
async fn supervise(
    request: Acquisition,
    socket: &Path,
    mut command: Command,
    stop: impl Future<Output = ()>,
    interval: Duration,
    journal_root: &Path,
    start_gate: bool,
) -> Result<(), String> {
    if !request.valid_for(Source::Spotify) { return Err("invalid output acquisition".into()); }
    let mut journal=Journal::open(journal_root)?;
    // Recover requests before starting a new one. Output-lifetime recovery
    // must prove termination; never infer it merely from an available lock.
    if let Some(pending)=journal.pending.clone() {
        if pending.output_may_exist {
            if !pending.output_identity.as_ref().ok_or("previous output identity unknown")?.stopped()? {
                return Err("previous output stop unconfirmed".into());
            }
            journal.output(false)?;
        }
        let old=match pending.reservation {
            Some(reservation)=>Some(reservation),
            None=>{
                let mut stopped=true;
                let mut never=Box::pin(std::future::pending());
                acquire(&pending.acquisition,socket,&mut stopped,&mut never,interval).await
            },
        };
        if let Some(old)=old {release(&old,socket,interval,&mut journal).await?;}
        else {journal.clear()?;}
    }
    journal.save(Pending{acquisition:request.clone(),reservation:None,output_may_exist:false,output_identity:None})?;
    let mut stop = Box::pin(stop);
    let mut stopping = false;
    let Some(reservation) = acquire(&request, socket, &mut stopping, &mut stop, interval).await else {
        journal.clear()?;
        return Ok(());
    };
    if !reservation.valid_for(Source::Spotify) { return Err("invalid output reservation".into()); }
    journal.acquired(&reservation)?;
    if stopping {
        release(&reservation, socket, interval, &mut journal).await?;
        return Ok(());
    }
    // Recheck immediately before spawning, including a changed service instance.
    if reservation.check(socket).await.is_err() {
        release(&reservation, socket, interval, &mut journal).await?;
        return Err("output permission unavailable".into());
    }
    // A stop received while awaiting the pre-spawn check must not briefly
    // open the sound device. Poll it first even when both branches are ready.
    tokio::select! {
        biased;
        _ = stop.as_mut() => {
            release(&reservation, socket, interval, &mut journal).await?;
            return Ok(());
        },
        _ = std::future::ready(()) => {},
    }
    parent_death(&mut command);
    command.kill_on_drop(true);
    if !start_gate {journal.output(true)?;}
    let mut child = match command.spawn() {
        Ok(child) => child,
        Err(_) => {
            journal.output(false)?;
            release(&reservation, socket, interval, &mut journal).await?;
            return Err("output could not start".into());
        }
    };
    // Save the exact PID/start/boot identity before monitoring. Until this
    // succeeds, recovery remains conservative for the spawn-to-save window.
    let identified=async {
        let identity=identity::Identity::capture(child.id().ok_or("output pid unavailable")?)?;
        if start_gate {
            tokio::time::timeout(Duration::from_secs(3),async {
                while !identity.at_start_gate()? {tokio::time::sleep(Duration::from_millis(5)).await;}
                Ok::<_,String>(())
            }).await.map_err(|_|"output start gate timed out")??;
        }
        journal.identify(identity)
    }.await;
    if let Err(error)=identified {
        terminate(&mut child).await?;
        journal.output(false)?;
        release(&reservation,socket,interval,&mut journal).await?;
        return Err(error);
    }
    if start_gate {
        // The child may have spent time waiting for the durable startup gate.
        // Validate permission again before allowing it to open the sound device.
        if reservation.check(socket).await.is_err() {
            terminate(&mut child).await?;
            journal.output(false)?;
            release(&reservation,socket,interval,&mut journal).await?;
            return Err("output permission lost at start gate".into());
        }
        tokio::select! {
            biased;
            _ = stop.as_mut() => {
                terminate(&mut child).await?;
                journal.output(false)?;
                release(&reservation,socket,interval,&mut journal).await?;
                return Ok(());
            },
            _ = std::future::ready(()) => {},
        }
        unsafe extern "C" {fn kill(pid:i32,signal:i32)->i32;}
        if unsafe{kill(child.id().ok_or("output pid unavailable")? as i32,18)}!=0 {
            terminate(&mut child).await?;
            journal.output(false)?;
            release(&reservation,socket,interval,&mut journal).await?;
            return Err("output start gate failed".into());
        }
    }
    let result = loop {
        tokio::select! {
            result = child.wait() => break result
                .map_err(|_| "output exit unconfirmed".to_string())
                .and_then(|status| if status.success() {Ok(())} else {Err("output failed".into())}),
            _ = stop.as_mut() => break Ok(()),
            _ = tokio::time::sleep(interval) => {
                // Do not cancel an in-flight check when a signal arrives: its
                // request has no side effects and is bounded by the client.
                if reservation.check(socket).await.is_err() {
                    break Err("output permission lost".into());
                }
            },
        }
    };
    // A failed termination must keep the grant held; no release on this path.
    terminate(&mut child).await?;
    if start_gate {
        // The output is gone, but librespot keeps writing into the pipe we
        // inherited. Close it so the write fails and the player pauses itself
        // (emitting Paused) instead of blocking while release is confirmed.
        unsafe extern "C" { fn close(fd: i32) -> i32; }
        unsafe { close(0); }
    }
    journal.output(false)?;
    release(&reservation, socket, interval, &mut journal).await?;
    result
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    if std::env::args_os().collect::<Vec<_>>()==[std::ffi::OsString::from(std::env::args_os().next().unwrap()),std::ffi::OsString::from("--spotify-output-child")] {
        use std::os::unix::process::CommandExt;
        unsafe extern "C" {fn raise(signal:i32)->i32;}
        if unsafe{raise(19)}!=0 {return Err("output start gate failed".into());}
        let error=std::process::Command::new("aplay")
            .args(["-q","-D","default","-t","raw","-f","S16_LE","-r","44100","-c","2"]).exec();
        return Err(error.into());
    }
    if std::env::args_os().len() != 1 { return Err("no arguments accepted".into()); }
    let context = std::env::var_os(OUTPUT_CONTEXT_ENV);
    let request = output_request(Path::new(MARKER), context.as_deref())?;
    let mut term = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())?;
    let mut interrupt = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::interrupt())?;
    let stop = async move { tokio::select! { _=term.recv()=>{}, _=interrupt.recv()=>{} } };
    let mut output = Command::new(std::env::current_exe()?);
    output.arg("--spotify-output-child").env_remove(OUTPUT_CONTEXT_ENV)
        .stdin(Stdio::inherit()).stdout(Stdio::inherit()).stderr(Stdio::inherit());
    supervise(request, Path::new(SOCKET), output, stop, Duration::from_millis(200), Path::new("/tmp/mipod-source-output"), true).await?;
    Ok(())
}

#[cfg(test)]
mod output_tests {
    use super::*;
    use serde_json::{json, Value};
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    const INSTANCE: &str = "0123456789abcdef0123456789abcdef";

    struct Fixture { root: std::path::PathBuf, socket: std::path::PathBuf }
    impl Fixture {
        fn new() -> Self {
            let root = std::env::temp_dir().join(format!("spotify-gate-{}-{}", std::process::id(), rand::random::<u64>()));
            std::fs::create_dir(&root).unwrap();
            std::fs::write(root.join("enabled"), b"test").unwrap();
            let socket = root.join("control.sock");
            Self {root, socket}
        }
        fn request(&self) -> Acquisition {
            Acquisition::for_source(&self.root.join("enabled"), Source::Spotify).unwrap().unwrap()
        }
        fn output(&self) -> Command {
            let mut child = Command::new("sh");
            child.args(["-c", "printf '%s' \"$$\" > \"$1\"; exec sleep 60", "test"])
                .arg(self.root.join("pid")).stdin(Stdio::null());
            child
        }
        fn assert_reaped(&self) {
            if let Ok(pid) = std::fs::read_to_string(self.root.join("pid")) {
                assert!(!Path::new(&format!("/proc/{pid}")).exists(), "release preceded output exit");
            }
        }
    }
    impl Drop for Fixture { fn drop(&mut self) { let _ = std::fs::remove_dir_all(&self.root); } }

    #[test]
    fn handoff_requires_enabled_marker_and_valid_delegated_spotify() {
        use std::ffi::OsStr;
        let f = Fixture::new();
        let marker = f.root.join("enabled");
        let delegated = json!({"request_id": "a".repeat(32), "source":"spotify",
            "parent":{"instance":INSTANCE,"ticket":7}}).to_string();
        let request = output_request(&marker, Some(OsStr::new(&delegated))).unwrap();
        assert!(request.is_delegated());
        let attempt = serde_json::to_value(&request).unwrap();
        assert_ne!(attempt["request_id"], "a".repeat(32));
        assert_eq!(attempt["parent"], json!({"instance":INSTANCE,"ticket":7}));
        let resumed = output_request(&marker, Some(OsStr::new(&delegated))).unwrap();
        assert_ne!(serde_json::to_value(&resumed).unwrap()["request_id"], attempt["request_id"]);
        assert!(!output_request(&marker, None).unwrap().is_delegated());
        for invalid in ["".to_owned(), "x".repeat(1025), "{}".into(),
            json!({"request_id":"a".repeat(32),"source":"spotify"}).to_string(),
            json!({"request_id":"a".repeat(32),"source":"alarm"}).to_string(),
            json!({"request_id":"a".repeat(32),"source":"spotify","parent":{"instance":INSTANCE,"ticket":7,"source":"spotify"}}).to_string(),
            json!({"request_id":"a".repeat(32),"source":"spotify","parent":{"instance":INSTANCE,"ticket":7},"extra":true}).to_string()] {
            assert!(output_request(&marker, Some(OsStr::new(&invalid))).is_err());
        }
        std::fs::remove_file(marker).unwrap();
        assert!(output_request(&f.root.join("enabled"), Some(OsStr::new(&delegated))).is_err());
    }

    async fn read(stream: &mut tokio::net::UnixStream) -> Value {
        let mut bytes = Vec::new();
        loop {
            let mut byte=[0]; stream.read_exact(&mut byte).await.unwrap();
            if byte[0]==b'\n' {break;} bytes.push(byte[0]);
        }
        serde_json::from_slice(&bytes).unwrap()
    }
    fn reply(ok: bool) -> Value {
        json!({"ok":ok,"ticket":7,"state":{"instance":INSTANCE,"asset":null,"generation":7}})
    }
    async fn respond(stream: &mut tokio::net::UnixStream, ok: bool) {
        stream.write_all(reply(ok).to_string().as_bytes()).await.unwrap();
    }
    fn assert_bound(request: &Value, action: &str) {
        assert_eq!(request["action"],action);
        assert_eq!(request["source"],"spotify");
        if action!="reserve" {
            assert_eq!(request["instance"],INSTANCE);
            assert_eq!(request["ticket"],7);
        }
    }

    #[tokio::test]
    async fn restart_retires_delegated_pending_only_after_proven_service_replacement() {
        let fixture=Fixture::new();let journal_root=fixture.root.join("journal");
        let parent:Reservation=serde_json::from_value(json!({"instance":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","ticket":6})).unwrap();
        let old=parent.spotify_acquisition().unwrap();
        let mut journal=Journal::open(&journal_root).unwrap();
        journal.save(Pending{acquisition:old,reservation:None,output_may_exist:false,output_identity:None}).unwrap();
        drop(journal);
        let listener=tokio::net::UnixListener::bind(&fixture.socket).unwrap();
        let server=async {
            for action in ["cancel_spotify_acquisition","status","reserve","check","release"] {
                let (mut stream,_)=listener.accept().await.unwrap();let request=read(&mut stream).await;
                assert_eq!(request["action"],action);
                if action=="cancel_spotify_acquisition" {
                    assert_eq!(request["instance"],"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa");
                    respond(&mut stream,false).await;
                } else {respond(&mut stream,true).await;}
            }
        };
        let run=supervise(fixture.request(),&fixture.socket,Command::new("true"),std::future::pending(),Duration::from_millis(1),&journal_root,false);
        let (result,_)=tokio::time::timeout(Duration::from_secs(3),async {tokio::join!(run,server)}).await.unwrap();
        result.unwrap();assert!(Journal::open(&journal_root).unwrap().pending.is_none());
    }

    #[tokio::test]
    async fn cancelled_delegation_resolves_before_clearing_journal_without_output() {
        for granted in [false,true] {
            let fixture=Fixture::new();let journal_root=fixture.root.join("journal");
            let parent:Reservation=serde_json::from_value(json!({"instance":INSTANCE,"ticket":6})).unwrap();
            let acquisition=parent.spotify_acquisition().unwrap();
            let listener=tokio::net::UnixListener::bind(&fixture.socket).unwrap();
            let server=async {
                loop {
                    let (mut stream,_)=listener.accept().await.unwrap();let request=read(&mut stream).await;
                    if request["action"]=="delegate_spotify" {respond(&mut stream,false).await;continue;}
                    assert_eq!(request["action"],"cancel_spotify_acquisition");
                    assert_eq!(request["instance"],INSTANCE);assert_eq!(request["ticket"],6);
                    let mut outcome=reply(true);outcome["ticket"]=if granted {json!(7)} else {Value::Null};
                    stream.write_all(outcome.to_string().as_bytes()).await.unwrap();break;
                }
                if granted {
                    let (mut stream,_)=listener.accept().await.unwrap();
                    assert_bound(&read(&mut stream).await,"release");
                    assert!(!fixture.root.join("pid").exists());respond(&mut stream,true).await;
                }
            };
            let run=supervise(acquisition,&fixture.socket,fixture.output(),std::future::ready(()),Duration::from_millis(1),&journal_root,false);
            let (result,_)=tokio::time::timeout(Duration::from_secs(3),async {tokio::join!(run,server)}).await.unwrap();
            result.unwrap();assert!(!fixture.root.join("pid").exists());
            assert!(Journal::open(&journal_root).unwrap().pending.is_none());
        }
    }

    #[tokio::test]
    async fn restart_recovers_old_request_or_ticket_before_new_output() {
        for with_ticket in [false,true] {
            let fixture=Fixture::new();
            let journal_root=fixture.root.join("journal");
            let old=fixture.request();
            let mut journal=Journal::open(&journal_root).unwrap();
            journal.save(Pending{acquisition:old.clone(),reservation:None,output_may_exist:false,output_identity:None}).unwrap();
            if with_ticket {
                let ticket=serde_json::from_value(json!({"instance":INSTANCE,"ticket":7,"source":"spotify"})).unwrap();
                journal.acquired(&ticket).unwrap();
            }
            drop(journal); // Process restart loses all in-memory acquisition state.
            let listener=tokio::net::UnixListener::bind(&fixture.socket).unwrap();
            let server=async {
                let actions=if with_ticket {vec!["release","reserve","check","release"]}
                    else {vec!["reserve","release","reserve","check","release"]};
                for (index,action) in actions.into_iter().enumerate() {
                    let (mut stream,_)=listener.accept().await.unwrap();
                    let request=read(&mut stream).await;
                    assert_bound(&request,action);
                    if !with_ticket && index==0 {
                        assert_eq!(request["request_id"],serde_json::to_value(&old).unwrap()["request_id"]);
                    }
                    let disk:Value=serde_json::from_slice(&std::fs::read(journal_root.join("pending.json")).unwrap()).unwrap();
                    if action=="release" {assert_eq!(disk["output_may_exist"],false);assert_eq!(disk["reservation"]["ticket"],7);}
                    respond(&mut stream,true).await;
                }
            };
            let run=supervise(fixture.request(),&fixture.socket,Command::new("true"),std::future::pending(),Duration::from_millis(5),&journal_root,false);
            let (result,_)=tokio::time::timeout(Duration::from_secs(3),async{tokio::join!(run,server)}).await.unwrap();
            result.unwrap();
            assert!(Journal::open(&journal_root).unwrap().pending.is_none());
        }
    }

    #[tokio::test]
    async fn restart_keeps_live_output_grant_then_recovers_after_confirmed_exit() {
        let fixture=Fixture::new();
        let journal_root=fixture.root.join("journal");
        let mut old_output=std::process::Command::new("sleep").arg("60").spawn().unwrap();
        let mut journal=Journal::open(&journal_root).unwrap();
        journal.save(Pending{acquisition:fixture.request(),reservation:Some(serde_json::from_value(json!({"instance":INSTANCE,"ticket":7,"source":"spotify"})).unwrap()),output_may_exist:true,output_identity:Some(identity::Identity::capture(old_output.id()).unwrap())}).unwrap();
        drop(journal);
        let result=supervise(fixture.request(),&fixture.socket,fixture.output(),std::future::pending(),Duration::from_millis(5),&journal_root,false).await;
        assert!(result.is_err());
        assert!(old_output.try_wait().unwrap().is_none());
        assert!(!fixture.root.join("pid").exists());
        old_output.kill().unwrap();old_output.wait().unwrap();
        let listener=tokio::net::UnixListener::bind(&fixture.socket).unwrap();
        let server=async {
            for action in ["release","reserve","check","release"] {
                let (mut stream,_)=listener.accept().await.unwrap();
                assert_bound(&read(&mut stream).await,action);
                let disk:Value=serde_json::from_slice(&std::fs::read(journal_root.join("pending.json")).unwrap()).unwrap();
                if action=="release" {assert_eq!(disk["output_may_exist"],false);}
                respond(&mut stream,true).await;
            }
        };
        let run=supervise(fixture.request(),&fixture.socket,Command::new("true"),std::future::pending(),Duration::from_millis(5),&journal_root,false);
        let (result,_)=tokio::time::timeout(Duration::from_secs(3),async{tokio::join!(run,server)}).await.unwrap();
        result.unwrap();
        assert!(Journal::open(&journal_root).unwrap().pending.is_none());
    }

    #[tokio::test]
    async fn unknown_previous_output_never_releases_or_starts() {
        let fixture=Fixture::new();
        let journal_root=fixture.root.join("journal");
        let mut journal=Journal::open(&journal_root).unwrap();
        journal.save(Pending{acquisition:fixture.request(),reservation:Some(serde_json::from_value(json!({"instance":INSTANCE,"ticket":7,"source":"spotify"})).unwrap()),output_may_exist:true,output_identity:None}).unwrap();
        drop(journal);
        let result=supervise(fixture.request(),&fixture.socket,fixture.output(),std::future::pending(),Duration::from_millis(5),&journal_root,false).await;
        assert!(result.is_err());
        assert!(!fixture.root.join("pid").exists());
        assert!(Journal::open(&journal_root).unwrap().pending.as_ref().unwrap().output_may_exist);
    }

    #[tokio::test]
    async fn denied_pre_spawn_check_never_launches_output() {
        let fixture=Fixture::new();
        let listener=tokio::net::UnixListener::bind(&fixture.socket).unwrap();
        let server=async {
            for (action,ok) in [("reserve",true),("check",false),("release",true)] {
                let (mut stream,_)=listener.accept().await.unwrap();
                assert_bound(&read(&mut stream).await,action);
                assert!(!fixture.root.join("pid").exists());
                respond(&mut stream,ok).await;
            }
        };
        let journal_root=fixture.root.join("journal");
        let run=supervise(fixture.request(),&fixture.socket,fixture.output(),std::future::pending(),Duration::from_millis(5),&journal_root,false);
        let (result,_)=tokio::time::timeout(Duration::from_secs(3),async{tokio::join!(run,server)}).await.unwrap();
        assert!(result.is_err());
    }

    #[tokio::test]
    async fn stop_during_pre_spawn_check_never_opens_output() {
        let fixture=Fixture::new();
        let listener=tokio::net::UnixListener::bind(&fixture.socket).unwrap();
        let (cancel,stop)=tokio::sync::oneshot::channel();
        let server=async {
            let (mut stream,_)=listener.accept().await.unwrap();
            assert_bound(&read(&mut stream).await,"reserve");
            respond(&mut stream,true).await;
            drop(stream);
            let (mut stream,_)=listener.accept().await.unwrap();
            assert_bound(&read(&mut stream).await,"check");
            cancel.send(()).unwrap();
            respond(&mut stream,true).await;
            drop(stream);
            let (mut stream,_)=listener.accept().await.unwrap();
            assert_bound(&read(&mut stream).await,"release");
            assert!(!fixture.root.join("pid").exists());
            respond(&mut stream,true).await;
        };
        let journal_root=fixture.root.join("journal");
        let run=supervise(fixture.request(),&fixture.socket,fixture.output(),async{let _=stop.await;},Duration::from_millis(5),&journal_root,false);
        let (result,_)=tokio::time::timeout(Duration::from_secs(3),async{tokio::join!(run,server)}).await.unwrap();
        result.unwrap();
        assert!(!fixture.root.join("pid").exists());
    }

    #[tokio::test]
    async fn permission_loss_kills_and_reaps_before_release() {
        let fixture=Fixture::new();
        let listener=tokio::net::UnixListener::bind(&fixture.socket).unwrap();
        let server=async {
            for (index,action) in ["reserve","check","check","release"].into_iter().enumerate() {
                let (mut stream,_)=listener.accept().await.unwrap();
                assert_bound(&read(&mut stream).await,action);
                if action=="release" {fixture.assert_reaped();}
                respond(&mut stream,index!=2).await;
            }
        };
        let journal_root=fixture.root.join("journal");
        let run=supervise(fixture.request(),&fixture.socket,fixture.output(),std::future::pending(),Duration::from_millis(30),&journal_root,false);
        let (result,_)=tokio::time::timeout(Duration::from_secs(3),async{tokio::join!(run,server)}).await.unwrap();
        assert!(result.is_err());
        assert!(fixture.root.join("pid").exists());fixture.assert_reaped();
    }

    #[tokio::test]
    async fn start_gate_persists_identity_before_allowing_output() {
        let fixture=Fixture::new();
        let journal_root=fixture.root.join("journal");
        let listener=tokio::net::UnixListener::bind(&fixture.socket).unwrap();
        let server=async {
            loop {
                let (mut stream,_)=listener.accept().await.unwrap();
                let request=read(&mut stream).await;
                let action=request["action"].as_str().unwrap();
                assert_bound(&request,action);
                if action=="release" {fixture.assert_reaped();}
                respond(&mut stream,true).await;
                if action=="release" {break;}
            }
        };
        let mut output=Command::new("python3");
        output.arg("-c").arg(r#"import os, signal, json, pathlib, sys, time
os.kill(os.getpid(), signal.SIGSTOP)
state=json.loads(pathlib.Path(sys.argv[1]).read_text())
assert state['output_may_exist'] is True
assert state['output_identity']['pid'] == os.getpid()
pathlib.Path(sys.argv[2]).write_text(str(os.getpid()))
time.sleep(60)
"#).arg(journal_root.join("pending.json")).arg(fixture.root.join("pid"));
        let stop=async {while !fixture.root.join("pid").exists(){tokio::time::sleep(Duration::from_millis(2)).await;}};
        let run=supervise(fixture.request(),&fixture.socket,output,stop,Duration::from_secs(1),&journal_root,true);
        let (result,_)=tokio::time::timeout(Duration::from_secs(5),async{tokio::join!(run,server)}).await.unwrap();
        result.unwrap();
        fixture.assert_reaped();
        assert!(Journal::open(&journal_root).unwrap().pending.is_none());
    }

    #[tokio::test]
    async fn lost_permission_at_start_gate_never_resumes_output() {
        let fixture=Fixture::new();
        let listener=tokio::net::UnixListener::bind(&fixture.socket).unwrap();
        let server=async {
            for (action,ok) in [("reserve",true),("check",true),("check",false),("release",true)] {
                let (mut stream,_)=listener.accept().await.unwrap();
                assert_bound(&read(&mut stream).await,action);
                assert!(!fixture.root.join("pid").exists());
                respond(&mut stream,ok).await;
            }
        };
        let mut output=Command::new("python3");
        output.arg("-c").arg("import os,signal,pathlib,sys; os.kill(os.getpid(),signal.SIGSTOP); pathlib.Path(sys.argv[1]).write_text(str(os.getpid()))").arg(fixture.root.join("pid"));
        let journal_root=fixture.root.join("journal");
        let run=supervise(fixture.request(),&fixture.socket,output,std::future::pending(),Duration::from_secs(1),&journal_root,true);
        let (result,_)=tokio::time::timeout(Duration::from_secs(5),async{tokio::join!(run,server)}).await.unwrap();
        assert!(result.unwrap_err().contains("start gate"));
        assert!(!fixture.root.join("pid").exists());
        assert!(Journal::open(&journal_root).unwrap().pending.is_none());
    }

    #[tokio::test]
    async fn explicit_stop_reaps_before_release() {
        let fixture=Fixture::new();
        let listener=tokio::net::UnixListener::bind(&fixture.socket).unwrap();
        let server=async {
            for action in ["reserve","check","release"] {
                let (mut stream,_)=listener.accept().await.unwrap();
                assert_bound(&read(&mut stream).await,action);
                if action=="release" {fixture.assert_reaped();}
                respond(&mut stream,true).await;
            }
        };
        let stop=async {while !fixture.root.join("pid").exists(){tokio::time::sleep(Duration::from_millis(2)).await;}};
        let journal_root=fixture.root.join("journal");
        let run=supervise(fixture.request(),&fixture.socket,fixture.output(),stop,Duration::from_secs(1),&journal_root,false);
        let (result,_)=tokio::time::timeout(Duration::from_secs(3),async{tokio::join!(run,server)}).await.unwrap();
        result.unwrap();fixture.assert_reaped();
    }

    #[tokio::test]
    async fn cancellation_after_lost_acquisition_recovers_same_request_without_output() {
        let fixture=Fixture::new();
        let listener=tokio::net::UnixListener::bind(&fixture.socket).unwrap();
        let (cancel,stop)=tokio::sync::oneshot::channel();
        let server=async {
            let (mut stream,_)=listener.accept().await.unwrap();
            let first=read(&mut stream).await;
            assert_bound(&first,"reserve");
            cancel.send(()).unwrap();
            tokio::time::sleep(Duration::from_millis(10)).await;
            drop(stream); // The service may have granted despite losing its reply.
            for action in ["reserve","release"] {
                let (mut stream,_)=listener.accept().await.unwrap();
                let request=read(&mut stream).await;assert_bound(&request,action);
                if action=="reserve" {assert_eq!(first["request_id"],request["request_id"]);}
                assert!(!fixture.root.join("pid").exists());
                respond(&mut stream,true).await;
            }
        };
        let journal_root=fixture.root.join("journal");
        let run=supervise(fixture.request(),&fixture.socket,fixture.output(),async{let _=stop.await;},Duration::from_millis(5),&journal_root,false);
        let (result,_)=tokio::time::timeout(Duration::from_secs(3),async{tokio::join!(run,server)}).await.unwrap();
        result.unwrap();
    }

    #[tokio::test]
    async fn spawn_failure_releases_without_starting_output() {
        let fixture=Fixture::new();
        let listener=tokio::net::UnixListener::bind(&fixture.socket).unwrap();
        let server=async {
            for action in ["reserve","check","release"] {
                let (mut stream,_)=listener.accept().await.unwrap();
                assert_bound(&read(&mut stream).await,action);
                assert!(!fixture.root.join("pid").exists());
                respond(&mut stream,true).await;
            }
        };
        let output=Command::new(fixture.root.join("missing-output"));
        let journal_root=fixture.root.join("journal");
        let run=supervise(fixture.request(),&fixture.socket,output,std::future::pending(),Duration::from_millis(5),&journal_root,false);
        let (result,_)=tokio::time::timeout(Duration::from_secs(3),async{tokio::join!(run,server)}).await.unwrap();
        assert!(result.is_err());
    }
    #[tokio::test]
    async fn natural_output_exit_releases_its_permission() {
        let fixture=Fixture::new();
        let listener=tokio::net::UnixListener::bind(&fixture.socket).unwrap();
        let server=async {
            for action in ["reserve","check","release"] {
                let (mut stream,_)=listener.accept().await.unwrap();
                assert_bound(&read(&mut stream).await,action);
                respond(&mut stream,true).await;
            }
        };
        let journal_root=fixture.root.join("journal");
        let run=supervise(fixture.request(),&fixture.socket,Command::new("true"),std::future::pending(),Duration::from_secs(1),&journal_root,false);
        let (result,_)=tokio::time::timeout(Duration::from_secs(3),async{tokio::join!(run,server)}).await.unwrap();
        result.unwrap();
    }

    #[tokio::test]
    async fn journal_crash_child_fixture() {
        let Some(root)=std::env::var_os("MIPOD_TEST_CRASH_JOURNAL") else{return;};
        let root=std::path::PathBuf::from(root);
        let request=Acquisition::for_source(&root.join("enabled"),Source::Spotify).unwrap().unwrap();
        let mut output=Command::new("python3");
        output.arg("-c").arg("import os,signal,pathlib,sys,time; os.kill(os.getpid(),signal.SIGSTOP); pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(60)").arg(root.join("pid"));
        supervise(request,&root.join("control.sock"),output,std::future::pending(),Duration::from_millis(10),&root.join("journal"),true).await.unwrap();
    }

    #[tokio::test]
    async fn sigkill_then_restart_recovers_persisted_output_before_new_grant() {
        let fixture=Fixture::new();
        let listener=tokio::net::UnixListener::bind(&fixture.socket).unwrap();
        let mut supervisor=Command::new(std::env::current_exe().unwrap());
        supervisor.args(["--exact","output_tests::journal_crash_child_fixture","--nocapture"])
            .env("MIPOD_TEST_CRASH_JOURNAL",&fixture.root)
            .stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null()).kill_on_drop(true);
        let mut supervisor=supervisor.spawn().unwrap();
        tokio::time::timeout(Duration::from_secs(5),async {
            loop {
                let (mut stream,_)=listener.accept().await.unwrap();
                let request=read(&mut stream).await;
                let action=request["action"].as_str().unwrap();
                assert!(action=="reserve" || action=="check");
                respond(&mut stream,true).await;
                if fixture.root.join("pid").exists() {break;}
            }
        }).await.unwrap();
        supervisor.start_kill().unwrap();supervisor.wait().await.unwrap();
        let journal_root=fixture.root.join("journal");
        let old=Journal::open(&journal_root).unwrap().pending.clone().unwrap();
        assert!(old.output_may_exist);
        let identity=old.output_identity.unwrap();
        tokio::time::timeout(Duration::from_secs(3),async {
            while !identity.stopped().unwrap(){tokio::time::sleep(Duration::from_millis(5)).await;}
        }).await.unwrap();
        let server=async {
            for action in ["release","reserve","check","release"] {
                let (mut stream,_)=listener.accept().await.unwrap();
                assert_bound(&read(&mut stream).await,action);
                if action=="release" {
                    let disk:Value=serde_json::from_slice(&std::fs::read(journal_root.join("pending.json")).unwrap()).unwrap();
                    assert_eq!(disk["output_may_exist"],false);
                }
                respond(&mut stream,true).await;
            }
        };
        let run=supervise(fixture.request(),&fixture.socket,Command::new("true"),std::future::pending(),Duration::from_secs(1),&journal_root,false);
        let (result,_)=tokio::time::timeout(Duration::from_secs(5),async{tokio::join!(run,server)}).await.unwrap();
        result.unwrap();
        assert!(Journal::open(&journal_root).unwrap().pending.is_none());
    }

    // Invoked only as an isolated test subprocess by the next test.
    #[tokio::test]
    async fn parent_death_child_fixture() {
        let Some(path)=std::env::var_os("MIPOD_TEST_SOURCE_PID_FILE") else{return;};
        let mut command=Command::new("sleep");
        command.arg("60");parent_death(&mut command);
        let mut child=command.spawn().unwrap();
        std::fs::write(path,child.id().unwrap().to_string()).unwrap();
        child.wait().await.unwrap();
    }

    #[tokio::test]
    async fn supervisor_sigkill_stops_direct_output() {
        let fixture=Fixture::new();
        let pidfile=fixture.root.join("death-pid");
        let mut command=Command::new(std::env::current_exe().unwrap());
        command.args(["--exact","output_tests::parent_death_child_fixture","--nocapture"])
            .env("MIPOD_TEST_SOURCE_PID_FILE",&pidfile)
            .stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null())
            .kill_on_drop(true);
        let mut supervisor=command.spawn().unwrap();
        tokio::time::timeout(Duration::from_secs(3),async {
            while !pidfile.exists(){tokio::time::sleep(Duration::from_millis(5)).await;}
        }).await.unwrap();
        let pid=std::fs::read_to_string(&pidfile).unwrap();
        supervisor.start_kill().unwrap();supervisor.wait().await.unwrap();
        tokio::time::timeout(Duration::from_secs(3),async {
            loop {
                match std::fs::read_to_string(format!("/proc/{pid}/stat")) {
                    Err(error) if error.kind()==std::io::ErrorKind::NotFound=>break,
                    Ok(stat) if stat.rsplit_once(") ").unwrap().1.starts_with('Z')=>break,
                    _=>tokio::time::sleep(Duration::from_millis(5)).await,
                }
            }
        }).await.unwrap();
        // An orphan zombie is not running and cannot hold an audio device.
        // No reservation is auto-released on this abrupt-death path.
    }

}
