import './alarm-card.js?v=20261024-1';
import './pod-dashboard.js?v=20261024-1';
import './pod-ledger.js?v=20261024-1';
import './pod-intelligence.js?v=20261024-1';
import './pod-chat.js?v=20261024-1';
import './pod-settings.js?v=20261024-1';
import './pod-music-search.js?v=20261024-1';
const Base=customElements.get('mipod-dashboard');
class MiPodPanel extends Base {
 constructor(){super();this._fullPanel=true;this.addEventListener('mipod-navigate',event=>{const page=event.detail?.page;if(page!=='schedules')return;this._go(page,!!event.detail?.create);});}
 set panel(value){this._panel=value;}
 set route(value){const page=(value?.path||'').split('/').filter(Boolean)[0]||'home';const selected=['music','alarms','history','ledger','settings','chat','schedules'].includes(page)?page:'home';if(this._page!==selected){this._page=selected;if(this._ready)this._showPage();}}
 _go(page,create=false){this._page=page;this._showPage();const path='/mipod'+(page==='home'?'':'/'+page);if(location.pathname!==path){history.pushState(null,'',path);window.dispatchEvent(new CustomEvent('location-changed'));}if(create)this.shadowRoot.querySelector('mipod-schedules')?.openNew();}
 _showPage(){super._showPage();if(this._ready){this.$('content')?.closest('.shell')?.classList.add('full-panel');this.shadowRoot.querySelectorAll('.nav button').forEach(button=>button.onclick=()=>this._go(button.dataset.page));for(const [id,page] of [['open-alarms','alarms'],['open-history','history'],['open-music','music']])if(this.$(id))this.$(id).onclick=()=>this._go(page);}}
}
if(!customElements.get('mipod-panel'))customElements.define('mipod-panel',MiPodPanel);
