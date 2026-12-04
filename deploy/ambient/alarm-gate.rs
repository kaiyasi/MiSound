//! Candidate alarm and Spotify pre-output gate. Feature marker is installed only after
//! source hooks and the local ambient service are accepted together.
use std::{path::Path,time::Duration};
use tokio::io::{AsyncReadExt,AsyncWriteExt};

/// Held until every output of the owning source is confirmed closed. Drop deliberately does
/// not release: losing the caller must not grant another output permission.
#[derive(Clone,Copy,Debug,Default,PartialEq,Eq,serde::Serialize,serde::Deserialize)]
#[serde(rename_all="lowercase")]
pub enum Source { #[default] Alarm, Spotify }
impl Source { fn is_alarm(&self)->bool {*self==Self::Alarm} fn name(self)->&'static str {match self {Self::Alarm=>"alarm",Self::Spotify=>"spotify"}} }

#[derive(Clone,Debug,serde::Serialize,serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Reservation { instance:String, ticket:u64, #[serde(default,skip_serializing_if="Source::is_alarm")] source:Source }

async fn command(socket:&Path,request:serde_json::Value)->Result<serde_json::Value,String>{
    tokio::time::timeout(Duration::from_secs(20),async {
        let mut stream=tokio::net::UnixStream::connect(socket).await.map_err(|_|"ambient service unavailable")?;
        let mut bytes=serde_json::to_vec(&request).map_err(|_|"invalid reservation request")?;
        bytes.push(b'\n');
        stream.write_all(&bytes).await.map_err(|_|"reservation request failed")?;
        let mut bytes=Vec::new();
        stream.take(4097).read_to_end(&mut bytes).await.map_err(|_|"reservation response failed")?;
        if bytes.len()>4096{return Err("reservation response too large".into());}
        let reply:serde_json::Value=serde_json::from_slice(&bytes).map_err(|_|"invalid reservation response")?;
        let instance=reply["state"]["instance"].as_str().ok_or("missing reservation instance")?;
        if reply["ok"]!=true || reply["state"].get("asset")!=Some(&serde_json::Value::Null)
            || instance.len()!=32 || !instance.bytes().all(|b|b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
            || reply["state"]["generation"].as_u64().is_none() {
            return Err("reservation not confirmed".into());
        }
        Ok(reply)
    }).await.map_err(|_|"reservation timed out".to_string())?
}

/// Keep this object across retries, including cancellation of the source.
/// Feature mode is latched once: deleting the marker cannot discard a pending grant.
#[derive(Clone,Debug,serde::Serialize,serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Acquisition { request_id:String, #[serde(default,skip_serializing_if="Source::is_alarm")] source:Source, #[serde(default,skip_serializing_if="Option::is_none")] parent:Option<Reservation> }
fn valid_id(id:&str)->bool {id.len()==32 && id.bytes().all(|b|b.is_ascii_digit() || (b'a'..=b'f').contains(&b))}
impl Acquisition {
    /// A new supervisor invocation is a distinct output lifetime. Persist this
    /// attempt before acquiring; all retries of that attempt keep its ID.
    pub fn output_attempt(&self)->Result<Self,String>{
        if !self.valid_for(Source::Spotify) || !self.is_delegated(){return Err("invalid output context".into());}
        Ok(Self{request_id:format!("{:032x}",rand::random::<u128>()),source:Source::Spotify,parent:self.parent.clone()})
    }

    pub fn is_delegated(&self)->bool {self.parent.is_some()}
    pub fn delegated_from(&self,parent:&Reservation)->bool {
        self.valid_for(Source::Spotify) && self.parent.as_ref().is_some_and(|p|p.instance==parent.instance && p.ticket==parent.ticket && p.source==parent.source)
    }
    pub fn valid_for(&self,source:Source)->bool {valid_id(&self.request_id) && self.source==source && self.parent.as_ref().is_none_or(|p|source==Source::Spotify && p.valid_for(Source::Alarm))}
    pub fn new(marker:&Path)->Result<Option<Self>,String>{Self::for_source(marker,Source::Alarm)}
    pub fn for_source(marker:&Path,source:Source)->Result<Option<Self>,String>{
        match std::fs::symlink_metadata(marker) {
            Err(e) if e.kind()==std::io::ErrorKind::NotFound=>return Ok(None),
            Ok(metadata) if metadata.is_file()=>{},
            _=>return Err("invalid ambient feature marker".into()),
        }
        Ok(Some(Self{request_id:format!("{:032x}",rand::random::<u128>()),source,parent:None}))
    }
    /// None proves a sealed/retired parent, or a replaced service instance.
    /// A transport error alone never proves absence of an old grant.
    pub async fn cancel_delegated(&self,socket:&Path)->Result<Option<Reservation>,String>{
        if !self.valid_for(Source::Spotify){return Err("invalid acquisition".into());}
        let parent=self.parent.as_ref().ok_or("not a delegated acquisition")?;
        let result=command(socket,serde_json::json!({"action":"cancel_spotify_acquisition","instance":parent.instance,"ticket":parent.ticket,"request_id":self.request_id})).await;
        let reply=match result {
            Ok(reply) if reply["state"]["instance"].as_str()==Some(parent.instance.as_str())=>reply,
            _=>{
                // The service lifetime lock excludes the old instance. This
                // path resolves only an acquisition with no output started;
                // output lifetime proof remains the supervisor's obligation.
                let status=command(socket,serde_json::json!({"action":"status"})).await?;
                if status["state"]["instance"].as_str()!=Some(parent.instance.as_str()){return Ok(None);}
                return Err("delegation cancellation unconfirmed".into());
            },
        };
        match reply.get("ticket") {
            Some(serde_json::Value::Null)=>Ok(None),
            Some(value)=>Ok(Some(Reservation{instance:parent.instance.clone(),ticket:value.as_u64().ok_or("invalid cancellation ticket")?,source:Source::Spotify})),
            None=>Err("missing cancellation outcome".into()),
        }
    }
    pub async fn acquire(&self,socket:&Path)->Result<Reservation,String>{
        if !self.valid_for(self.source){return Err("invalid acquisition".into());}
        let request=match &self.parent {
            Some(parent)=>serde_json::json!({"action":"delegate_spotify","instance":parent.instance,"ticket":parent.ticket,"request_id":self.request_id}),
            None=>serde_json::json!({"action":"reserve","source":self.source.name(),"request_id":self.request_id}),
        };
        let reply=command(socket,request).await?;
        if self.parent.as_ref().is_some_and(|parent|reply["state"]["instance"].as_str()!=Some(parent.instance.as_str())){return Err("delegation service changed".into());}
        let ticket=reply["ticket"].as_u64().ok_or("missing reservation ticket")?;
        Ok(Reservation{instance:reply["state"]["instance"].as_str().unwrap().to_owned(),ticket,source:self.source})
    }
}
impl Reservation {
    /// Persist this acquisition before sending it; retry with the same ID.
    pub fn spotify_acquisition(&self)->Result<Acquisition,String>{
        if !self.valid_for(Source::Alarm){return Err("invalid delegation parent".into());}
        Ok(Acquisition{request_id:format!("{:032x}",rand::random::<u128>()),source:Source::Spotify,parent:Some(self.clone())})
    }
    pub fn valid_for(&self,source:Source)->bool {valid_id(&self.instance) && self.source==source}
    async fn send(&self,socket:&Path,action:&str)->Result<(),String>{
        let reply=command(socket,serde_json::json!({"action":action,"source":self.source.name(),"instance":self.instance,"ticket":self.ticket})).await?;
        if reply["state"]["instance"].as_str()!=Some(&self.instance){return Err("reservation service changed".into());}
        Ok(())
    }
    pub async fn close_spotify_delegation(&self,socket:&Path)->Result<(),String>{
        if !self.valid_for(Source::Alarm){return Err("invalid delegation parent".into());}
        self.send(socket,"close_delegation").await
    }
    pub async fn check(&self,socket:&Path)->Result<(),String>{self.send(socket,"check").await}
    /// Caller must confirm every output covered by this capability has stopped.
    pub async fn release(&self,socket:&Path)->Result<(),String>{
        match self.send(socket,"release").await {
            Ok(())=>Ok(()),
            Err(original)=>{
                // An exclusive lifetime lock prevents two service instances.
                // Retire only our old journal; never release a new owner's grant.
                let status=command(socket,serde_json::json!({"action":"status"})).await?;
                if status["state"]["instance"].as_str()!=Some(self.instance.as_str()) {
                    Ok(())
                } else {Err(original)}
            }
        }
    }
}

#[cfg(test)]
mod reservation_tests {
    use super::*;
    use serde_json::json;
    async fn reserve_before_alarm(marker:&Path,socket:&Path)->Result<Option<Reservation>,String>{
        match Acquisition::new(marker)? {Some(request)=>request.acquire(socket).await.map(Some),None=>Ok(None)}
    }
    const INSTANCE:&str="0123456789abcdef0123456789abcdef";
    #[tokio::test]
    async fn cancellation_requires_explicit_same_instance_outcome(){
        for (instance,ok,ticket,expected) in [
            (INSTANCE,true,Some(json!(null)),Some(false)),
            (INSTANCE,true,Some(json!(8)),Some(true)),
            (INSTANCE,true,None,None),
            (INSTANCE,false,Some(json!(null)),None),
            ("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",true,Some(json!(null)),None),
        ] {
            let root=std::env::temp_dir().join(format!("cancel-delegation-{}-{}",std::process::id(),rand::random::<u64>()));
            std::fs::create_dir(&root).unwrap();let socket=root.join("control.sock");
            let listener=tokio::net::UnixListener::bind(&socket).unwrap();
            let acquisition=Reservation{instance:INSTANCE.into(),ticket:7,source:Source::Alarm}.spotify_acquisition().unwrap();
            let server=async {
                let (mut stream,_)=listener.accept().await.unwrap();
                let mut bytes=Vec::new();let mut byte=[0];
                loop {stream.read_exact(&mut byte).await.unwrap();if byte[0]==b'\n'{break;}bytes.push(byte[0]);}
                let request:serde_json::Value=serde_json::from_slice(&bytes).unwrap();
                assert_eq!(request,json!({"action":"cancel_spotify_acquisition","instance":INSTANCE,"ticket":7,"request_id":acquisition.request_id}));
                let mut reply=json!({"ok":ok,"state":{"instance":instance,"asset":null,"generation":8}});
                if let Some(ticket)=ticket{reply["ticket"]=ticket;}
                stream.write_all(reply.to_string().as_bytes()).await.unwrap();
                drop(stream);
                if !ok || instance!=INSTANCE {
                    let (mut stream,_)=listener.accept().await.unwrap();
                    let mut bytes=Vec::new();let mut byte=[0];
                    loop {stream.read_exact(&mut byte).await.unwrap();if byte[0]==b'\n'{break;}bytes.push(byte[0]);}
                    assert_eq!(serde_json::from_slice::<serde_json::Value>(&bytes).unwrap(),json!({"action":"status"}));
                    // This matrix checks unconfirmed replacement: status still
                    // refers to the old owner, so the acquisition is retained.
                    stream.write_all(json!({"ok":true,"state":{"instance":INSTANCE,"asset":null,"generation":8}}).to_string().as_bytes()).await.unwrap();
                }
            };
            let (result,_)=tokio::join!(acquisition.cancel_delegated(&socket),server);
            assert_eq!(result.map(|v|v.is_some()).ok(),expected);
            drop(listener);std::fs::remove_dir_all(root).unwrap();
        }
    }

    #[tokio::test]
    async fn cancellation_requires_verified_replacement_not_failed_status(){
        for (instance,ok,asset,expected) in [
            ("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",true,json!(null),true),
            (INSTANCE,true,json!(null),false),
            ("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",false,json!(null),false),
            ("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",true,json!("soft"),false),
            ("bad",true,json!(null),false),
        ] {
            let root=std::env::temp_dir().join(format!("cancel-replaced-{}-{}",std::process::id(),rand::random::<u64>()));
            std::fs::create_dir(&root).unwrap();let socket=root.join("control.sock");
            let listener=tokio::net::UnixListener::bind(&socket).unwrap();
            let acquisition=Reservation{instance:INSTANCE.into(),ticket:7,source:Source::Alarm}.spotify_acquisition().unwrap();
            let server=async {
                for action in ["cancel_spotify_acquisition","status"] {
                    let (mut stream,_)=listener.accept().await.unwrap();
                    let mut bytes=Vec::new();let mut byte=[0];
                    loop {stream.read_exact(&mut byte).await.unwrap();if byte[0]==b'\n'{break;}bytes.push(byte[0]);}
                    assert_eq!(serde_json::from_slice::<serde_json::Value>(&bytes).unwrap()["action"],action);
                    let reply=if action=="cancel_spotify_acquisition" {json!({"ok":false,"state":{"instance":INSTANCE,"asset":null,"generation":8}})}
                        else {json!({"ok":ok,"state":{"instance":instance,"asset":asset,"generation":8}})};
                    stream.write_all(reply.to_string().as_bytes()).await.unwrap();
                }
            };
            let (result,_)=tokio::join!(acquisition.cancel_delegated(&socket),server);
            assert_eq!(matches!(result,Ok(None)),expected);
            drop(listener);std::fs::remove_dir_all(root).unwrap();
        }
    }

    #[tokio::test]
    async fn delegated_acquisition_survives_serialization_and_lost_reply(){
        let root=std::env::temp_dir().join(format!("spotify-delegation-{}-{}",std::process::id(),rand::random::<u64>()));
        std::fs::create_dir(&root).unwrap();
        let socket=root.join("control.sock");
        let parent=Reservation{instance:INSTANCE.into(),ticket:7,source:Source::Alarm};
        let acquisition=parent.spotify_acquisition().unwrap();
        let acquisition:Acquisition=serde_json::from_slice(&serde_json::to_vec(&acquisition).unwrap()).unwrap();
        assert!(acquisition.valid_for(Source::Spotify));
        assert!(!acquisition.valid_for(Source::Alarm));
        assert!(Reservation{source:Source::Spotify,..parent.clone()}.spotify_acquisition().is_err());
        let listener=tokio::net::UnixListener::bind(&socket).unwrap();
        let server=async {
            let mut first=None;
            for index in 0..3 {
                let (mut stream,_)=listener.accept().await.unwrap();
                let mut bytes=Vec::new();
                loop {let mut byte=[0];stream.read_exact(&mut byte).await.unwrap();if byte[0]==b'\n'{break;}bytes.push(byte[0]);}
                let request:serde_json::Value=serde_json::from_slice(&bytes).unwrap();
                assert_eq!(request["action"],"delegate_spotify");
                assert_eq!(request["instance"],INSTANCE);
                assert_eq!(request["ticket"],7);
                if let Some(first)=&first {assert_eq!(&request,first);} else {first=Some(request);}
                if index==0 {continue;}
                let instance=if index==1 {INSTANCE} else {"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"};
                stream.write_all(json!({"ok":true,"ticket":8,"state":{"instance":instance,"asset":null,"generation":8}}).to_string().as_bytes()).await.unwrap();
            }
        };
        let client=async {
            assert!(acquisition.acquire(&socket).await.is_err());
            let child=acquisition.acquire(&socket).await.unwrap();
            assert!(child.valid_for(Source::Spotify));assert_eq!(child.ticket,8);
            assert!(acquisition.acquire(&socket).await.is_err());
        };
        tokio::join!(server,client);
        drop(listener);std::fs::remove_dir_all(root).unwrap();
    }

    #[tokio::test]
    async fn lease_binds_check_and_release_to_original_service_and_ticket(){
        let root=std::env::temp_dir().join(format!("alarm-reservation-{}-{}",std::process::id(),rand::random::<u64>()));
        std::fs::create_dir(&root).unwrap();
        let marker=root.join("enabled");let socket=root.join("control.sock");
        assert!(reserve_before_alarm(&marker,&socket).await.unwrap().is_none());
        std::fs::write(&marker,b"enabled").unwrap();
        let listener=tokio::net::UnixListener::bind(&socket).unwrap();
        let server=async {
            for action in ["reserve","check","close_delegation","release"] {
                let (mut stream,_)=listener.accept().await.unwrap();
                let mut request=Vec::new();
                loop {let mut byte=[0];stream.read_exact(&mut byte).await.unwrap();if byte[0]==b'\n'{break;}request.push(byte[0]);}
                let request:serde_json::Value=serde_json::from_slice(&request).unwrap();
                assert_eq!(request["action"],action);assert_eq!(request["source"],"alarm");
                if action!="reserve"{assert_eq!(request["instance"],INSTANCE);assert_eq!(request["ticket"],7);}
                let reply=json!({"ok":true,"ticket":7,"state":{"asset":null,"instance":INSTANCE,"generation":9}});
                stream.write_all(reply.to_string().as_bytes()).await.unwrap();
            }
        };
        let client=async {
            let reservation=reserve_before_alarm(&marker,&socket).await.unwrap().unwrap();
            reservation.check(&socket).await.unwrap();
            reservation.close_spotify_delegation(&socket).await.unwrap();
            reservation.release(&socket).await.unwrap();
        };
        tokio::join!(server,client);
        drop(listener);std::fs::remove_dir_all(root).unwrap();
    }
    #[tokio::test]
    async fn release_requires_proof_of_service_replacement(){
        let fresh="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
        for (instance,asset,ok,expected) in [
            (fresh,json!(null),true,true),
            (INSTANCE,json!(null),true,false),
            (fresh,json!(null),false,false),
            (fresh,json!("soft"),true,false),
            ("bad",json!(null),true,false),
        ] {
            let root=std::env::temp_dir().join(format!("alarm-release-{}-{}",std::process::id(),rand::random::<u64>()));
            std::fs::create_dir(&root).unwrap();
            let socket=root.join("control.sock");
            let listener=tokio::net::UnixListener::bind(&socket).unwrap();
            let server=async {
                for action in ["release","status"] {
                    let (mut stream,_)=listener.accept().await.unwrap();
                    let mut bytes=Vec::new();let mut byte=[0];
                    while stream.read_exact(&mut byte).await.is_ok(){if byte[0]==b'\n'{break;}bytes.push(byte[0]);}
                    let request:serde_json::Value=serde_json::from_slice(&bytes).unwrap();
                    if action=="release" {
                        assert_eq!(request,json!({"action":"release","source":"alarm","instance":INSTANCE,"ticket":7}));
                    } else {assert_eq!(request,json!({"action":"status"}));}
                    let reply=if action=="release" {
                        json!({"ok":false,"state":{"asset":null,"instance":fresh,"generation":0}})
                    } else {json!({"ok":ok,"state":{"asset":asset,"instance":instance,"generation":0}})};
                    stream.write_all(reply.to_string().as_bytes()).await.unwrap();
                }
            };
            let reservation=Reservation{instance:INSTANCE.into(),ticket:7,source:Source::Alarm};
            let (result,_)=tokio::join!(reservation.release(&socket),server);
            assert_eq!(result.is_ok(),expected);
            drop(listener);std::fs::remove_dir_all(root).unwrap();
        }
        let reservation=Reservation{instance:INSTANCE.into(),ticket:7,source:Source::Alarm};
        assert!(reservation.release(Path::new("/nonexistent/mipod/control.sock")).await.is_err());
    }
    #[tokio::test]
    async fn acquisition_retries_same_id_after_lost_reply_and_marker_removal(){
        let root=std::env::temp_dir().join(format!("alarm-retry-{}-{}",std::process::id(),rand::random::<u64>()));
        std::fs::create_dir(&root).unwrap();
        let marker=root.join("enabled");let socket=root.join("control.sock");
        std::fs::write(&marker,b"enabled").unwrap();
        let acquisition=Acquisition::new(&marker).unwrap().unwrap();
        let listener=tokio::net::UnixListener::bind(&socket).unwrap();
        let server=async {
            let mut first=None;
            for attempt in 0..2 {
                let (mut stream,_)=listener.accept().await.unwrap();
                let mut bytes=Vec::new();let mut byte=[0];
                while stream.read_exact(&mut byte).await.is_ok(){if byte[0]==b'\n'{break;}bytes.push(byte[0]);}
                let request:serde_json::Value=serde_json::from_slice(&bytes).unwrap();
                assert_eq!(request["action"],"reserve");
                let id=request["request_id"].as_str().unwrap();assert_eq!(id.len(),32);
                if attempt==0 {first=Some(id.to_owned());continue;}
                assert_eq!(Some(id),first.as_deref());
                stream.write_all(json!({"ok":true,"ticket":7,"state":{"asset":null,"instance":INSTANCE,"generation":7}}).to_string().as_bytes()).await.unwrap();
            }
        };
        let client=async {
            assert!(acquisition.acquire(&socket).await.is_err());
            std::fs::remove_file(&marker).unwrap();
            let reservation=acquisition.acquire(&socket).await.unwrap();
            assert_eq!(reservation.ticket,7);
        };
        tokio::join!(server,client);
        drop(listener);std::fs::remove_dir_all(root).unwrap();
    }
    #[tokio::test]
    async fn reservation_rejects_missing_ticket_unknown_stop_and_changed_service(){
        let root=std::env::temp_dir().join(format!("alarm-reservation-invalid-{}-{}",std::process::id(),rand::random::<u64>()));
        std::fs::create_dir(&root).unwrap();
        let marker=root.join("enabled");let socket=root.join("control.sock");
        std::fs::write(&marker,b"enabled").unwrap();
        for reply in [
            json!({"ok":true,"state":{"asset":null,"instance":INSTANCE,"generation":2}}),
            json!({"ok":true,"ticket":false,"state":{"asset":null,"instance":INSTANCE,"generation":2}}),
            json!({"ok":false,"ticket":2,"state":{"asset":null,"instance":INSTANCE,"generation":2}}),
            json!({"ok":true,"ticket":2,"state":{"asset":"soft","instance":INSTANCE,"generation":2}}),
            json!({"ok":true,"ticket":2,"state":{"instance":INSTANCE,"generation":2}}),
            json!({"ok":true,"ticket":2,"state":{"asset":null,"instance":"boot","generation":2}}),
        ] {
            let listener=tokio::net::UnixListener::bind(&socket).unwrap();
            let server=async {
                let (mut stream,_)=listener.accept().await.unwrap();
                let mut byte=[0];while stream.read_exact(&mut byte).await.is_ok(){if byte[0]==b'\n'{break;}}
                stream.write_all(reply.to_string().as_bytes()).await.unwrap();
            };
            let (result,_)=tokio::join!(reserve_before_alarm(&marker,&socket),server);
            assert!(result.is_err());
            drop(listener);std::fs::remove_file(&socket).unwrap();
        }
        let listener=tokio::net::UnixListener::bind(&socket).unwrap();
        let server=async {
            let (mut stream,_)=listener.accept().await.unwrap();
            let mut byte=[0];while stream.read_exact(&mut byte).await.is_ok(){if byte[0]==b'\n'{break;}}
            stream.write_all(json!({"ok":true,"state":{"asset":null,"instance":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","generation":2}}).to_string().as_bytes()).await.unwrap();
        };
        let reservation=Reservation{instance:INSTANCE.into(),ticket:7,source:Source::Alarm};
        let (result,_)=tokio::join!(reservation.check(&socket),server);assert!(result.is_err());
        drop(listener);std::fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn serialized_source_preserves_legacy_alarm_and_binds_spotify() {
        let legacy=serde_json::json!({"request_id":INSTANCE});
        let alarm:Acquisition=serde_json::from_value(legacy.clone()).unwrap();
        assert_eq!(alarm.source,Source::Alarm);
        assert_eq!(serde_json::to_value(&alarm).unwrap(),legacy);
        let spotify=Acquisition{request_id:INSTANCE.into(),source:Source::Spotify,parent:None};
        let value=serde_json::to_value(&spotify).unwrap();
        assert_eq!(value["source"],"spotify");
        assert_eq!(serde_json::from_value::<Acquisition>(value).unwrap().source,Source::Spotify);
        let invalid=serde_json::json!({"request_id":INSTANCE,"source":"bluetooth"});
        assert!(serde_json::from_value::<Acquisition>(invalid).is_err());
    }

}
