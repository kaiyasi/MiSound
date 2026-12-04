//! Serialized local commands. A stop acknowledgement is not a source lease.
use super::source_owner::{Asset, Backend, Owner, OutputSource};
use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

fn state<B:Backend>(owner:&Owner<B>,instance:&str)->Value {
    let (generation,asset)=owner.state();
    let asset=asset.map(|v|match v{Asset::White=>"white",Asset::Soft=>"soft",Asset::Deep=>"deep"});
    json!({"instance":instance,"generation":generation,"asset":asset,"ends_in_s":owner.remaining(std::time::Instant::now())})
}
pub fn dispatch<B:Backend>(owner:&mut Owner<B>,instance:&str,request:Value)->Value {
    let result=(||->Result<Option<u64>,String>{
        let object=request.as_object().ok_or("invalid request")?;
        let action=request["action"].as_str().ok_or("invalid action")?;
        let allowed:&[&str]=match action{
            "status"|"stop"|"preempt"=>&["action"],
            "start"=>if object.contains_key("minutes"){&["action","asset","minutes"]}else{&["action","asset"]},
            "reserve"=>&["action","source","request_id"],
            "delegate_spotify"|"cancel_spotify_acquisition"=>&["action","instance","ticket","request_id"],
            "release"|"check"|"close_delegation"=>&["action","source","instance","ticket"],
            "volume"=>&["action","instance","generation","volume"],
            _=>return Err("invalid action".into()),
        };
        if object.keys().any(|k|!allowed.contains(&k.as_str())){return Err("invalid fields".into());}
        let source=||match request["source"].as_str(){
            Some("spotify")=>Ok(OutputSource::Spotify),Some("bluetooth")=>Ok(OutputSource::Bluetooth),
            Some("alarm")=>Ok(OutputSource::Alarm),_=>Err("invalid source".to_string()),
        };
        let result=match action {
            "delegate_spotify"|"cancel_spotify_acquisition"=>{
                if request["instance"].as_str()!=Some(instance){return Err("stale instance".into());}
                let parent=request["ticket"].as_u64().ok_or("invalid ticket")?;
                let id=request["request_id"].as_str().filter(|id|id.len()==32 && id.bytes().all(|b|b.is_ascii_digit() || (b'a'..=b'f').contains(&b))).ok_or("invalid request id")?;
                if action=="cancel_spotify_acquisition" {
                    return owner.cancel_spotify_acquisition(parent,id).map_err(|error|format!("{error:?}"));
                }
                let ticket=owner.delegate_spotify(parent,id).map_err(|error|format!("{error:?}"))?;
                return Ok(Some(ticket));
            },
            "reserve"=>{
                // Return the ticket directly: ambient stop can advance the
                // observation generation without releasing this reservation.
                let ticket=if let Some(id)=request.get("request_id") {
                    let id=id.as_str().filter(|id|id.len()==32 && id.bytes().all(|b|b.is_ascii_digit() || (b'a'..=b'f').contains(&b)))
                        .ok_or("invalid request id")?;
                    owner.reserve_request(source()?,id)
                } else {owner.reserve(source()?)}.map_err(|error|format!("{error:?}"))?;
                return Ok(Some(ticket));
            },
            "release"|"check"|"close_delegation"=>{
                if request["instance"].as_str()!=Some(instance){return Err("stale instance".into());}
                let ticket=request["ticket"].as_u64().ok_or("invalid ticket")?;
                if action=="close_delegation" {
                    if source()?!=OutputSource::Alarm{return Err("invalid delegation parent".into());}
                    owner.close_spotify_delegation(ticket)
                } else if action=="check" {owner.check_reservation(source()?,ticket)} else {owner.release(source()?,ticket)}
            },
            "status"=>owner.monitor(),
            "stop"=>owner.stop(),
            "preempt"=>owner.before_other_output(),
            "start"=>{
                let asset=match request["asset"].as_str(){Some("white")=>Asset::White,Some("soft")=>Asset::Soft,Some("deep")=>Asset::Deep,_=>return Err("invalid asset".into())};
                let minutes=match request.get("minutes"){None=>None,Some(v)=>Some(v.as_u64().filter(|m|(1..=720).contains(m)).ok_or("invalid minutes")? as u32)};
                owner.start_timed(asset,minutes,std::time::Instant::now()).map(|_|())
            },
            "volume"=>{
                if request["instance"].as_str()!=Some(instance){return Err("stale instance".into());}
                let generation=request["generation"].as_u64().ok_or("invalid generation")?;
                let volume=request["volume"].as_u64().filter(|v|*v<=100).ok_or("invalid volume")?;
                owner.set_volume(generation,volume as u32)
            },
            _=>unreachable!(),
        };
        result.map(|_|None).map_err(|error|format!("{error:?}"))
    })();
    match result {
        Ok(Some(ticket))=>json!({"ok":true,"ticket":ticket,"state":state(owner,instance)}),
        Ok(None)=>json!({"ok":true,"ticket":null,"state":state(owner,instance)}),
        Err(error)=>json!({"ok":false,"error":error,"state":state(owner,instance)}),
    }
}
/// Read exactly one bounded line. Slow or oversized clients never execute a command.
pub async fn exchange<B:Backend>(stream:&mut tokio::net::UnixStream,owner:&mut Owner<B>,instance:&str)->std::io::Result<()> {
    let request=tokio::time::timeout(std::time::Duration::from_secs(2),async {
        let mut data=Vec::new();
        loop {
            let mut byte=[0u8;1];
            if stream.read(&mut byte).await?==0 {return Err(std::io::Error::from(std::io::ErrorKind::UnexpectedEof));}
            if byte[0]==b'\n'{break;}
            if data.len()>=4096{return Err(std::io::Error::from(std::io::ErrorKind::InvalidData));}
            data.push(byte[0]);
        }
        serde_json::from_slice::<Value>(&data).map_err(|e|std::io::Error::new(std::io::ErrorKind::InvalidData,e))
    }).await.map_err(|_|std::io::Error::from(std::io::ErrorKind::TimedOut))??;
    let mut response=serde_json::to_vec(&dispatch(owner,instance,request))?;
    response.push(b'\n');
    tokio::time::timeout(std::time::Duration::from_secs(2),stream.write_all(&response)).await
        .map_err(|_|std::io::Error::from(std::io::ErrorKind::TimedOut))??;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use super::super::source_owner::{Activity,Error,Observation,Source};
    struct Fake {stuck:bool}
    impl Backend for Fake {
        type Player=();
        fn observe(&mut self)->Observation{Observation{spotify:Activity::Inactive,bluetooth:Activity::Inactive,alarm:Activity::Inactive}}
        fn stop_source(&mut self,_:Source)->Result<(),Error>{Ok(())}
        fn launch(&mut self,_:Asset)->Result<(),Error>{Ok(())}
        fn terminate(&mut self,_:&mut ())->Result<(),Error>{if self.stuck{Err(Error::Output)}else{Ok(())}}
        fn alive(&mut self,_:&mut ())->bool{true}
        fn set_volume(&mut self,_:u8)->Result<(),Error>{Ok(())}
        fn volume(&mut self)->Result<u8,Error>{Ok(20)}
    }
    #[test]
    fn cancellation_returns_explicit_outcome_and_seals_parent(){
        let mut owner=Owner::new(Fake{stuck:false});
        let parent=owner.reserve(OutputSource::Alarm).unwrap();
        let request=json!({"action":"cancel_spotify_acquisition","instance":"boot","ticket":parent,"request_id":"0123456789abcdef0123456789abcdef"});
        for field in ["instance","ticket","request_id"] {
            let mut bad=request.clone();bad[field]=json!("invalid");
            assert_eq!(dispatch(&mut owner,"boot",bad)["ok"],false);
        }
        let reply=dispatch(&mut owner,"boot",request.clone());
        assert_eq!(reply["ok"],true);assert_eq!(reply.get("ticket"),Some(&Value::Null));
        let mut acquire=request;acquire["action"]=json!("delegate_spotify");
        assert_eq!(dispatch(&mut owner,"boot",acquire)["ok"],false);
    }

    #[test]
    fn delegated_output_requires_parent_instance_ticket_and_request_id(){
        let mut owner=Owner::new(Fake{stuck:false});
        let parent=dispatch(&mut owner,"boot",json!({"action":"reserve","source":"alarm"}))["ticket"].as_u64().unwrap();
        for request in [
            json!({"action":"delegate_spotify","instance":"old","ticket":parent,"request_id":"0123456789abcdef0123456789abcdef"}),
            json!({"action":"delegate_spotify","instance":"boot","ticket":parent+1,"request_id":"0123456789abcdef0123456789abcdef"}),
            json!({"action":"delegate_spotify","instance":"boot","ticket":parent,"request_id":"invalid"}),
            json!({"action":"delegate_spotify","instance":"boot","ticket":parent,"request_id":"0123456789abcdef0123456789abcdef","source":"bluetooth"}),
        ] {assert_eq!(dispatch(&mut owner,"boot",request)["ok"],false);}
        let request=json!({"action":"delegate_spotify","instance":"boot","ticket":parent,"request_id":"0123456789abcdef0123456789abcdef"});
        let child=dispatch(&mut owner,"boot",request.clone());
        assert_eq!(child["ok"],true);
        assert_eq!(dispatch(&mut owner,"boot",request)["ticket"],child["ticket"]);
        for (instance,source,ticket) in [("old","alarm",parent),("boot","spotify",parent),("boot","alarm",parent+1)] {
            assert_eq!(dispatch(&mut owner,"boot",json!({"action":"close_delegation","instance":instance,"source":source,"ticket":ticket}))["ok"],false);
        }
        assert_eq!(dispatch(&mut owner,"boot",json!({"action":"close_delegation","instance":"boot","source":"alarm","ticket":parent}))["ok"],true);
        assert_eq!(dispatch(&mut owner,"boot",json!({"action":"check","instance":"boot","source":"spotify","ticket":child["ticket"]}))["ok"],false);
        assert_eq!(dispatch(&mut owner,"boot",json!({"action":"release","instance":"boot","source":"alarm","ticket":parent}))["ok"],false);
        assert_eq!(dispatch(&mut owner,"boot",json!({"action":"release","instance":"boot","source":"spotify","ticket":child["ticket"]}))["ok"],true);
        assert_eq!(dispatch(&mut owner,"boot",json!({"action":"release","instance":"boot","source":"alarm","ticket":parent}))["ok"],true);
    }

    #[test]
    fn commands_bind_volume_to_instance_and_generation_and_confirm_stop(){
        let mut owner=Owner::new(Fake{stuck:false});
        let start=dispatch(&mut owner,"boot-a",json!({"action":"start","asset":"deep"}));
        assert_eq!(start["ok"],true);
        let generation=start["state"]["generation"].clone();
        for request in [json!({"action":"volume","instance":"boot-b","generation":generation,"volume":20}),json!({"action":"volume","instance":"boot-a","generation":0,"volume":20}),json!({"action":"start","asset":"deep","url":"elsewhere"})]{assert_eq!(dispatch(&mut owner,"boot-a",request)["ok"],false);}
        assert_eq!(dispatch(&mut owner,"boot-a",json!({"action":"volume","instance":"boot-a","generation":generation,"volume":20}))["ok"],true);
        let stopped=dispatch(&mut owner,"boot-a",json!({"action":"preempt"}));
        assert_eq!(stopped["ok"],true);
        assert!(stopped["state"]["asset"].is_null());
        let mut stuck=Owner::new(Fake{stuck:true});
        dispatch(&mut stuck,"boot",json!({"action":"start","asset":"white"}));
        let stop=dispatch(&mut stuck,"boot",json!({"action":"stop"}));
        assert_eq!(stop["ok"],false);
        assert_eq!(stop["state"]["asset"],"white");
    }
    #[test]
    fn private_reservation_requires_exact_source_instance_and_ticket_to_release(){
        let mut owner=Owner::new(Fake{stuck:false});
        let reserved=dispatch(&mut owner,"boot-a",json!({"action":"reserve","source":"spotify"}));
        assert_eq!(reserved["ok"],true);
        let ticket=reserved["ticket"].clone();
        assert!(ticket.as_u64().is_some());
        assert_eq!(dispatch(&mut owner,"boot-a",json!({"action":"start","asset":"soft"}))["ok"],false);
        assert_eq!(dispatch(&mut owner,"boot-a",json!({"action":"check","source":"spotify","instance":"boot-a","ticket":ticket}))["ok"],true);
        dispatch(&mut owner,"boot-a",json!({"action":"stop"}));
        for request in [
            json!({"action":"release","source":"spotify","instance":"boot-b","ticket":ticket}),
            json!({"action":"release","source":"bluetooth","instance":"boot-a","ticket":ticket}),
            json!({"action":"release","source":"spotify","instance":"boot-a","ticket":false}),
            json!({"action":"reserve","source":"alarm"}),
            json!({"action":"reserve","source":"shell"}),
        ] {assert_eq!(dispatch(&mut owner,"boot-a",request)["ok"],false);}
        assert_eq!(dispatch(&mut owner,"boot-a",json!({"action":"release","source":"spotify","instance":"boot-a","ticket":ticket}))["ok"],true);
        assert_eq!(dispatch(&mut owner,"boot-a",json!({"action":"release","source":"spotify","instance":"boot-a","ticket":ticket}))["ok"],true);
        assert_eq!(dispatch(&mut owner,"boot-a",json!({"action":"check","source":"spotify","instance":"boot-a","ticket":ticket}))["ok"],false);
        assert_eq!(dispatch(&mut owner,"boot-a",json!({"action":"start","asset":"soft"}))["ok"],true);
    }
    #[tokio::test]
    async fn lost_reserve_reply_can_be_recovered_without_reacquisition() {
        let mut owner=Owner::new(Fake{stuck:false});
        let request=json!({"action":"reserve","source":"alarm","request_id":"0123456789abcdef0123456789abcdef"});
        // Server processes the request, then discovers the response peer is gone.
        let (mut server,mut client)=tokio::net::UnixStream::pair().unwrap();
        client.write_all(format!("{}\n",request).as_bytes()).await.unwrap();
        drop(client);
        assert!(exchange(&mut server,&mut owner,"boot-a").await.is_err());
        let held_generation=owner.state().0;
        let recovered=dispatch(&mut owner,"boot-a",request.clone());
        assert_eq!(recovered["ok"],true);
        assert_eq!(recovered["ticket"],held_generation);
        assert_eq!(owner.state().0,held_generation);
        let competing=json!({"action":"reserve","source":"alarm","request_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"});
        assert_eq!(dispatch(&mut owner,"boot-a",competing.clone())["ok"],false);
        for id in [json!(false),json!("short"),json!("G123456789abcdef0123456789abcdef")] {
            assert_eq!(dispatch(&mut owner,"boot-a",json!({"action":"reserve","source":"alarm","request_id":id}))["ok"],false);
        }
        assert_eq!(dispatch(&mut owner,"boot-a",json!({"action":"release","source":"alarm","instance":"boot-a","ticket":recovered["ticket"]}))["ok"],true);
        assert_eq!(dispatch(&mut owner,"boot-a",request)["ok"],false);
        assert_eq!(dispatch(&mut owner,"boot-a",competing)["ok"],true);
    }
    #[tokio::test]
    async fn actual_socket_handles_valid_commands_and_rejects_truncated_or_oversize(){
        for (bytes,accepted) in [(b"{\"action\":\"start\",\"asset\":\"soft\"}\n".to_vec(),true),(b"{\"action\":\"start\"}".to_vec(),false),(vec![b'x';4097],false)] {
            let (mut server,mut client)=tokio::net::UnixStream::pair().unwrap();
            let mut owner=Owner::new(Fake{stuck:false});
            let send=async {client.write_all(&bytes).await.unwrap();client.shutdown().await.unwrap();let mut response=Vec::new();client.read_to_end(&mut response).await.unwrap();response};
            let receive=async {let result=exchange(&mut server,&mut owner,"boot").await;drop(server);result};
            let (response,result)=tokio::join!(send,receive);
            assert_eq!(result.is_ok(),accepted);
            if accepted {assert_eq!(serde_json::from_slice::<Value>(&response).unwrap()["state"]["asset"],"soft");}
            else {assert!(owner.state().1.is_none());}
        }
    }
}
