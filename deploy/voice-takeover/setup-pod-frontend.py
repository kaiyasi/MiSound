"""Run inside HA after deploying mipod_voice. Make MiPod the native default panel."""
from pathlib import Path
from datetime import datetime
import shutil
import re
source=Path('/config/custom_components/mipod_voice/pod-shell.js')
assert source.is_file(),'Deploy the frontend component first'
Path('/config/www').mkdir(exist_ok=True)
shutil.copy2(source,'/config/www/mipod-shell.js')
p=Path('/config/configuration.yaml');s=p.read_text()
backup=Path('/config/mipod-backups')/('fullscreen-'+datetime.now().strftime('%Y%m%d-%H%M%S'));backup.mkdir(parents=True,exist_ok=True)
shutil.copy2(p,backup/'configuration.yaml')
if '/local/mipod-shell.js' not in s:
 assert 'frontend:\n' in s and 'extra_module_url:' not in s,'Unexpected frontend configuration'
 s=s.replace('frontend:\n','frontend:\n  extra_module_url:\n    - /local/mipod-shell.js?v=20261021-4\n',1)
s=re.sub(r'/local/mipod-shell\.js\?v=[A-Za-z0-9-]+','/local/mipod-shell.js?v=20261021-4',s)
if 'name: mipod-panel' not in s:
 assert '\npanel_custom:' not in s,'Existing panel_custom needs a merge'
 s+='\npanel_custom:\n  - name: mipod-panel\n    url_path: mipod\n    sidebar_title: 小愛\n    sidebar_icon: mdi:speaker\n    module_url: /mipod-static/pod-panel.js?v=20261021-2\n    embed_iframe: false\n    require_admin: false\n    handle_safe_area: true\n'
p.write_text(s)
print('Native frontend panel and default UI configured; original YAML backed up')
