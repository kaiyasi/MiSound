(() => {
  'use strict';
  window.MiPodSetup = Object.freeze({create({request, active}) {
    const $ = id => document.getElementById(id);
    const endpoints = ['/api/settings', '/api/stereo', '/api/integrations'];
    const titles = ['服務連線', '音響連線', '整合設定', '確認結果'];
    let step = 0, generation = 0, busy = false, started = false;
    const results = [null, null, null];
    function paragraph(text) { const p=document.createElement('p'); p.textContent=text; $('setup-content').append(p); }
    function link(text, target) { const a=document.createElement('a'); a.textContent=text; a.href=target; $('setup-content').append(a); }
    function render() {
      $('setup-step').textContent=`${step+1} / 4 · ${titles[step]}`;
      $('setup-content').replaceChildren();
      if (step === 3) {
        results.forEach((result,i)=>paragraph(`${titles[i]}：${result?.text || '尚未確認'}`));
        paragraph('以上為最近一次查詢結果。音樂帳號授權、實際出聲與播放同步須另外確認；尚未完成的項目可回上一步處理。');
      } else {
        paragraph(busy ? '正在確認…' : results[step]?.text || '尚未確認。');
        if(step===0) paragraph('時區與地點沿用目前服務設定；讀取失敗時可重新確認。');
        if(step===1) link('前往設備頁查看連線與單機／雙機設定', '#/devices');
        if(step===2) {
          paragraph('可使用下方「可用整合」新增設備服務，或調整「已安裝整合」，完成後按重新確認。');
          const button=document.createElement('button');button.type='button';button.className='btn';button.textContent='選擇要新增的整合';button.onclick=()=>{ $('handlers-refresh').click(); $('handlers-search').focus(); };$('setup-content').append(button);
        }
      }
      $('setup-back').disabled=busy || step===0;
      $('setup-next').disabled=busy || step===3;
      $('setup-refresh').disabled=busy || step===3;
      $('setup-next').textContent=step===3 ? '已顯示確認結果' : results[step]?.ok ? '下一步' : '稍後處理，下一步';
    }
    function describe(data) {
      if(step===0) {
        if(data.ok!==true || data.state!=='RUNNING' && data.state!=='running' || typeof data.timezone!=='string' || !data.timezone) throw Error();
        return {ok:true,text:`服務已連線 · ${data.location_name || '地點未提供'} · ${data.timezone}`};
      }
      if(step===1) {
        const age=Date.now()-Date.parse(data.observed_at);
        if(data.status!=='observed' || !Number.isFinite(age) || age< -5000 || age>=90000 || data.operation) throw Error();
        const connected=['pod-1','pod-2'].filter(name=>data.devices?.[name] && typeof data.devices[name]==='object');
        if(!connected.length) throw Error();
        return {ok:connected.length===2,text:`已觀測到 ${connected.join('、')}。${connected.length===1?'另一台連線尚未確認。':''}連線不代表音樂帳號已授權或正在出聲。`};
      }
      if(data.ok!==true || !Array.isArray(data.integrations)) throw Error();
      const loaded=data.integrations.filter(row=>row.state==='loaded').length;
      return {ok:loaded>0,text:`已安裝 ${data.integrations.length} 個整合，其中 ${loaded} 個已載入。${loaded?'':'可在下方新增整合。'}`};
    }
    async function refresh() {
      if(!active() || busy || step===3) return;
      const seq=++generation; busy=true; results[step]=null; render();
      try { const {data}=await request(); if(seq!==generation || !active()) return; results[step]=describe(data); }
      catch { if(seq===generation && active()) results[step]={ok:false,text:'目前無法確認；請重新確認，或稍後處理。'}; }
      finally { if(seq===generation && active()) {busy=false;render();} }
    }
    function move(delta) {if(busy)return;step=Math.max(0,Math.min(3,step+delta));render();if(step<3)void refresh();$('setup-title').focus();}
    $('setup-back').onclick=()=>move(-1);$('setup-next').onclick=()=>move(1);$('setup-refresh').onclick=()=>void refresh();
    render();
    return {endpoint:()=>endpoints[step],start(){if(!started){started=true;void refresh();}},reset(){generation++;step=0;busy=false;started=false;results.fill(null);render();}};
  }});
})();
