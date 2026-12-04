"""Authenticated, restricted HA gateway over a private SSH forward."""
import hmac
import json
import os
import re
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TOKEN = None
ACTIONS = {"status", "list_playlists", "play", "pause", "stop", "resume", "next", "previous", "search", "queue", "shuffle"}

def tunnel():
    command = ["ssh", "-N", "-F", "/dev/null", "-i", "/keys/mipod_rsa",
        "-o", "ProxyCommand=cloudflared access ssh --hostname %h",
        "-o", "HostKeyAlias=mipod-speaker", "-o", "UserKnownHostsFile=/keys/known_hosts",
        "-o", "StrictHostKeyChecking=yes", "-o", "HostKeyAlgorithms=+ssh-rsa",
        "-o", "PubkeyAcceptedAlgorithms=+ssh-rsa", "-o", "IdentitiesOnly=yes",
        "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3", "-o", "ConnectTimeout=15",
        "-L", "127.0.0.1:12009:127.0.0.1:12010",
        "-L", "127.0.0.1:12012:127.0.0.1:12012", "root@" + os.environ.get("MISOUND_POD1_HOST", "pod-1.example.com")]
    while True:
        subprocess.run(command, stdout=subprocess.DEVNULL)
        time.sleep(5)

ALARM_ACTIONS={"list","upsert","ack","close","enable","disable","delete","skip","snooze","test"}
def normalize_payload(path,data):
    if not isinstance(data,dict): raise ValueError()
    if path == "/nightmode":
        if data.get("action") == "status" and set(data)=={"action"}:
            return "http://127.0.0.1:12012/alarms", {"action":"nightmode_status"}
        if data.get("action") != "set" or set(data)!={"action","enabled","dim_light","lower_volume","start","stop"}:raise ValueError()
        if any(type(data[k]) is not bool for k in ("enabled","dim_light","lower_volume")):raise ValueError()
        for k in ("start","stop"):
            if not isinstance(data[k],str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]",data[k]):raise ValueError()
        if data["start"]==data["stop"]:raise ValueError()
        return "http://127.0.0.1:12012/alarms",{**data,"action":"nightmode_set"}
    if path == "/speak":
        if set(data)!={"text"} or not isinstance(data["text"],str) or not 1<=len(data["text"].strip())<=800:raise ValueError()
        return "http://127.0.0.1:12012/alarms",{"action":"speak","text":data["text"].strip()}
    if path == "/speaker":
        if set(data)-{"action","volume"} or data.get("action") not in ("status","volume"): raise ValueError()
        if data["action"]=="volume" and (type(data.get("volume")) is not int or not 0<=data["volume"]<=100): raise ValueError()
        return "http://127.0.0.1:12012/alarms",{"action":"speaker_"+data["action"],**({"volume":data["volume"]}if data["action"]=="volume"else{})}
    if path == "/alarms":
        if data.get("action") not in ALARM_ACTIONS or set(data)-{"action","id","name","hour","minute","date","schedule","seconds"}: raise ValueError()
        payload=dict(data); payload["clock_now"]=int(time.time())
        return "http://127.0.0.1:12012/alarms",payload
    if path != "/control" or data.get("action") not in ACTIONS: raise ValueError()
    payload={"action":data["action"]}
    if data["action"] == "shuffle":
        if set(data) != {"action", "enabled"} or type(data.get("enabled")) is not bool: raise ValueError()
        payload["enabled"] = data["enabled"]
        return "http://127.0.0.1:12009/control", payload
    if data["action"] in ("play","queue","search"):
        if set(data)-{"action","song_id","query"}:raise ValueError()
        uri=data.get("song_id","")
        query=data.get("query","")
        if data["action"]=="search" or (not uri and data["action"]=="queue"):
            if not isinstance(query,str)or not query.strip()or len(query)>180:raise ValueError()
            payload["query"]=query.strip()
            return "http://127.0.0.1:12009/control",payload
        if not isinstance(uri,str) or not re.fullmatch(r"spotify:(track|playlist|album|artist):[A-Za-z0-9]{22}",uri): raise ValueError()
        payload["song_id"]=uri
    return "http://127.0.0.1:12009/control",payload

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_): pass
    def reply(self, status, data):
        body=json.dumps(data,ensure_ascii=False).encode()
        self.send_response(status); self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_POST(self):
        if not TOKEN or not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer "+TOKEN):
            return self.reply(401,{"error":"unauthorized"})
        try:
            length=int(self.headers.get("Content-Length","0"))
            if not 0 < length <= 16384: raise ValueError()
            endpoint,payload=normalize_payload(self.path,json.loads(self.rfile.read(length)))
        except (ValueError,TypeError): return self.reply(400,{"error":"unsupported command"})
        try:
            req=urllib.request.Request(endpoint,data=json.dumps(payload).encode(),headers={"Content-Type":"application/json"})
            with urllib.request.urlopen(req,timeout=85 if self.path=="/speak" else 20) as response: result=json.load(response)
            self.reply(200,result)
        except Exception:
            self.reply(503,{"error":"音響目前無法連線，請稍後重試。"})

if __name__ == "__main__":
    TOKEN=Path("/run/secrets/control_token").read_text().strip()
    if not TOKEN: raise RuntimeError("missing control token")
    threading.Thread(target=tunnel,daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0",8000),Handler).serve_forever()
