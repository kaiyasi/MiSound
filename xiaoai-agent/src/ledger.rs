//! Voice ledger: deterministic amounts and an explicit confirmation before any write.
use crate::config::HomeControlConfig;
use chrono::{Duration as Days, Utc};
use chrono_tz::Asia::Taipei;
use serde_json::{json,Value};
use std::time::{Duration,Instant};
#[derive(Default)]
pub struct VoiceLedger { pending:Option<(String,Instant)> }
impl VoiceLedger {
    pub fn clear(&mut self){self.pending=None;}
    pub async fn handle(&mut self,cfg:&HomeControlConfig,text:&str)->Option<(String,bool)>{
        let normalized:String=text.chars().filter(|c|!c.is_whitespace()&&!"，。！？,!?、".contains(*c)).collect();
        let text=normalized.strip_prefix("小愛同學").or_else(||normalized.strip_prefix("小愛")).unwrap_or(&normalized);
        if ["如果","假如","怎麼","如何","不要記帳","不用記帳"].iter().any(|v|text.contains(v)){return None;}
        let confirmation=text=="確認記帳";
        let cancellation=matches!(text,"取消記帳"|"不要記這筆");
        if confirmation||cancellation {
            let Some((id,started))=&self.pending else{return Some(("目前沒有待確認的帳目，請先說記帳與用途、金額。".into(),true));};
            if started.elapsed().as_secs()>120{self.pending=None;return Some(("待確認帳目已逾時，請重新說記帳內容。".into(),true));}
            let body=json!({"action":if confirmation{"confirm"}else{"cancel"},"draft_id":id,"utterance":text});
            return Some(match request(cfg,body).await{
                Ok(d)=>{self.pending=None;(d["text"].as_str().unwrap_or("操作完成。").into(),true)},
                Err(_)=>("目前無法確認帳本是否完成操作，請查看介面，或再說一次確認記帳。".into(),false),
            });
        }
        if matches!(text,"今天花多少"|"今天花了多少"|"這個月花多少"|"這個月花了多少"|"最近記帳") {
            let today=Utc::now().with_timezone(&Taipei).date_naive().to_string();
            let mut body=json!({"action":"summary"});if text.starts_with("今天"){body["start"]=json!(today);body["end"]=json!(today);}
            return Some(match request(cfg,body).await{Ok(d)=>(d["text"].as_str().unwrap_or("目前沒有帳目。").into(),true),Err(_)=>("帳本目前無法連線，沒有取得收支資料。".into(),true)});
        }
        let amend=text.contains("上一筆")&&(text.contains("改成")||text.contains("改為"));
        let void=matches!(text,"撤銷上一筆"|"撤銷上一筆記帳"|"取消上一筆記帳");
        if !text.starts_with("記帳")&&!text.starts_with("幫我記帳")&&!amend&&!void{return None;}
        let entry=if void{json!({"operation":"void","target_id":"latest"})}else{
            let (cents,start,end)=match extract_money(if amend {text.split_once("改成").or_else(||text.split_once("改為")).map(|(_,v)|v).unwrap_or(text)} else {text}){Some(v)=>v,None=>return Some(("請說清楚用途和完整金額，例如記帳午餐一百二十元；一百二這類金額需要再確認。".into(),false))};
            if amend{json!({"operation":"amend","target_id":"latest","amount_cents":cents})}else{
                if text[..start].ends_with('-') { return Some(("金額不可為負數，退款或更正請另外說明。".into(),false)); }
                let before=&text[..start];let after=&text[end..];
                let mut note=before.to_string();
                for word in ["幫我記帳","記帳","今天","昨天","收入","支出","花了","花費","收到"]{note=note.replace(word,"");}
                if note.is_empty(){note=after.trim_start_matches(['元','塊','錢','是','的']).to_string();}
                note=note.trim().trim_end_matches('花').to_string();
                if note.is_empty(){return Some(("請補上這筆收支的用途，例如早餐、交通或薪資。".into(),false));}
                let date=Utc::now().with_timezone(&Taipei).date_naive()-Days::days(i64::from(text.contains("昨天")));
                json!({"kind":if text.contains("收入"){"income"}else{"expense"},"amount_cents":cents,"entry_date":date.to_string(),"note":note,"category":"其他"})
            }
        };
        let body=json!({"action":"draft","request_id":format!("voice-{:032x}",rand::random::<u128>()),"entry":entry});
        Some(match request(cfg,body).await{
            Ok(d)=>{if let Some(id)=d["draft_id"].as_str(){self.pending=Some((id.into(),Instant::now()));}(d["text"].as_str().unwrap_or("請在介面確認帳目。").into(),false)},
            Err(_)=>("帳本目前無法建立草稿，這次尚未記錄。".into(),true),
        })
    }
}
async fn request(cfg:&HomeControlConfig,body:Value)->anyhow::Result<Value>{
    let (base, token) = if cfg.ledger_url.is_empty() { (&cfg.url, &cfg.token) } else { (&cfg.ledger_url, &cfg.ledger_token) };
    anyhow::ensure!(cfg.enabled&&!token.is_empty(),"帳本尚未設定");
    let mut url=url::Url::parse(base)?;url.set_path("/api/mipod_voice/ledger/voice");url.set_query(None);
    let response=reqwest::Client::new().post(url).bearer_auth(token).json(&body).timeout(Duration::from_secs(12)).send().await?;
    let value:Value=response.error_for_status()?.json().await?;anyhow::ensure!(value["ok"]==true,"帳本未確認操作成功");Ok(value)
}
fn integer(text:&str)->Option<i64>{
    if text.chars().all(|c|c.is_ascii_digit()){return text.parse().ok();}
    let digit=|c|"零一二三四五六七八九".chars().position(|v|v==c).map(|v|v as i64).or_else(||matches!(c,'兩'|'〇').then_some(if c=='兩'{2}else{0}));
    let mut total=0;let mut section=0;let mut number=0;let mut unit_before=0;let mut explicit_zero=false;let mut had_unit=false;
    for c in text.chars(){
        if let Some(n)=digit(c){if number>0{return None;}number=n;if n==0{explicit_zero=true;}continue;}
        let unit=match c{'十'=>10,'百'=>100,'千'=>1000,'萬'=>10000,_=>return None};had_unit=true;
        if unit==10000{section+=number;if section==0{return None;}total+=section*unit;section=0;}else{if unit_before>0&&unit>=unit_before{return None;}section+=if number==0&&unit==10{10}else{number*unit};}
        number=0;unit_before=unit;explicit_zero=false;
    }
    if had_unit&&unit_before>=100&&number>0&&!explicit_zero{return None;}
    Some(total+section+number)
}
fn money(text:&str)->Option<i64>{
    let parts:Vec<_>=text.split(['.','點']).collect();if parts.len()>2{return None;}
    let whole=integer(parts[0])?;let mut cents=whole.checked_mul(100)?;
    if parts.len()==2{
        let decimals:Vec<_>=parts[1].chars().collect();if decimals.is_empty()||decimals.len()>2{return None;}
        let mut fraction=0;for c in &decimals{fraction=fraction*10+if c.is_ascii_digit(){(*c as u8-b'0')as i64}else{"零一二三四五六七八九".chars().position(|v|v==*c)?as i64};}
        cents+=if decimals.len()==1{fraction*10}else{fraction};
    }
    (0<cents&&cents<=100_000_000).then_some(cents)
}
fn extract_money(text:&str)->Option<(i64,usize,usize)>{
    let numeric=|c:char|c.is_ascii_digit()||"零〇一二兩三四五六七八九十百千萬點.".contains(c);
    let mut runs=Vec::new();let mut start=None;
    for(i,c)in text.char_indices(){if numeric(c){if start.is_none(){start=Some(i);}}else if let Some(a)=start.take(){runs.push((a,i));}}
    if let Some(a)=start{runs.push((a,text.len()));}
    if runs.len()!=1{return None;}
    let(a,b)=runs[0];if text[..a].ends_with(['-','負']){return None;}Some((money(&text[a..b])?,a,b))
}
#[cfg(test)]mod tests{
 use super::*;
 #[test]fn exact_amounts_and_ambiguous_amounts(){for(t,n)in[("120",12000),("120.50",12050),("一百二十",12000),("一百零二",10200),("兩百",20000),("十五",1500),("一千兩百",120000)]{assert_eq!(money(t),Some(n),"{t}");}for t in["一百二","一千二","0","-5","1.234","十一二"]{assert_eq!(money(t),None,"{t}");}assert!(extract_money("早餐80元午餐120元").is_none());assert!(extract_money("-90元").is_none());assert!(extract_money("負九十元").is_none());assert_eq!(extract_money("午餐120.50元").unwrap().0,12050);}
}
