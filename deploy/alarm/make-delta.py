"""Prepare a compact, hash-pinned binary delta for a loopback-managed speaker."""
import argparse,bz2,gzip,hashlib,json,struct,sys
from pathlib import Path
p=argparse.ArgumentParser();p.add_argument('old');p.add_argument('new');p.add_argument('output');p.add_argument('--module-path');a=p.parse_args()
if a.module_path:sys.path.insert(0,a.module_path)
import bsdiff4
old=Path(a.old).read_bytes();new=Path(a.new).read_bytes();patch=bsdiff4.diff(old,new)
def number(data):
 value=int.from_bytes(data,'little');return -(value&((1<<63)-1)) if value&(1<<63) else value
assert patch[:8]==b'BSDIFF40';cl,dl,size=(number(patch[i:i+8])for i in (8,16,24));assert size==len(new)
ctrl=bz2.decompress(patch[32:32+cl]);diff=bz2.decompress(patch[32+cl:32+cl+dl]);extra=bz2.decompress(patch[32+cl+dl:]);assert len(ctrl)%24==0 and len(diff)+len(extra)==size
controls=b''.join(struct.pack('<QQq',number(ctrl[i:i+8]),number(ctrl[i+8:i+16]),number(ctrl[i+16:i+24]))for i in range(0,len(ctrl),24))
raw=struct.pack('<4sQQQQ',b'MPD1',size,len(ctrl)//24,len(diff),len(extra))+controls+diff+extra
out=Path(a.output);out.write_bytes(gzip.compress(raw,compresslevel=9))
metadata={'old_sha256':hashlib.sha256(old).hexdigest(),'new_sha256':hashlib.sha256(new).hexdigest(),'new_bytes':len(new),'patch_bytes':out.stat().st_size}
out.with_suffix(out.suffix+'.json').write_text(json.dumps(metadata,indent=2)+'\n');print(json.dumps(metadata))
