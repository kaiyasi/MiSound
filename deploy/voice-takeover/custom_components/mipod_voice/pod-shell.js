/* Make the native MiPod panel the default authenticated UI, without HA chrome. */
const HOME='/mipod';
const previous={'mipod-home':'','mipod-music':'/music','mipod-alarms':'/alarms','mipod-conversations':'/history'};
let scheduled=false;
const roots=new WeakSet();
function isFull(){return location.pathname===HOME||location.pathname.startsWith(HOME+'/');}
function redirect(){
 const segments=location.pathname.split('/').filter(Boolean),first=segments[0]||'';
 if(first in previous||first===''||first==='lovelace'||['config','profile','developer-tools'].includes(first)){
  const destination=HOME+(['config','profile','developer-tools'].includes(first)?'/settings':previous[first]||'');
  history.replaceState(null,'',destination+location.search+location.hash);
  window.dispatchEvent(new CustomEvent('location-changed',{detail:{replace:true}}));
 }
}
function scan(root){
 if(!root)return;
 if(!roots.has(root)){
  roots.add(root);
  const observer=new MutationObserver(queue);
  observer.observe(root,{childList:true,subtree:true});
 }
 for(const element of root.querySelectorAll('*')){
  if(element.localName.startsWith('mipod-'))continue;
  if(element.shadowRoot){
   const host=element;
   const needed=['home-assistant-main','ha-drawer','ha-panel-custom','partial-panel-resolver'].includes(host.localName);
   if(needed){
    const active=isFull();if(host.hasAttribute('data-mipod-fullscreen')!==active)host.toggleAttribute('data-mipod-fullscreen',active);
    if(!element.shadowRoot.querySelector('style[data-mipod-shell]')){
     const style=document.createElement('style');style.dataset.mipodShell='';
     style.textContent=`:host([data-mipod-fullscreen]){--mdc-drawer-width:0px;--app-drawer-width:0px;--safe-area-inset-top:env(safe-area-inset-top,0px);background:#f9f5ef!important}:host([data-mipod-fullscreen]) ha-sidebar,:host([data-mipod-fullscreen]) .mdc-drawer,:host([data-mipod-fullscreen]) .mdc-drawer-scrim{display:none!important}:host([data-mipod-fullscreen]) .sidebar-shell{display:none!important}:host([data-mipod-fullscreen]) .layout{display:block!important}:host([data-mipod-fullscreen]) .app-content{padding:0!important;padding-inline-start:0!important;margin:0!important;margin-inline-start:0!important;width:100%!important;min-width:0!important}:host([data-mipod-fullscreen]) .mdc-drawer-app-content{margin-left:0!important;margin-inline-start:0!important;width:100%!important}:host([data-mipod-fullscreen]) #view{padding:0!important;margin:0!important}`;
     element.shadowRoot.append(style);
    }
   }
   scan(element.shadowRoot);
  }
 }
}
function update(){scheduled=false;const app=document.querySelector('home-assistant');if(!app?.hass)return;redirect();scan(app.shadowRoot);document.documentElement.style.background=isFull()?'#f9f5ef':'';}
function queue(){if(!scheduled){scheduled=true;requestAnimationFrame(update);}}
new MutationObserver(queue).observe(document.documentElement,{childList:true,subtree:true});
window.addEventListener('location-changed',queue);
window.addEventListener('popstate',queue);
window.addEventListener('resize',queue,{passive:true});
customElements.whenDefined('home-assistant').then(()=>{queue();const app=document.querySelector('home-assistant');if(app?.shadowRoot)scan(app.shadowRoot);});
queue();
