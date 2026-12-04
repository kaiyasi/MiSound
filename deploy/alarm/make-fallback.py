"""Generate an original, short offline chime; no downloaded audio is required."""
import math,struct,wave,sys
from pathlib import Path
out=Path(sys.argv[1]);out.parent.mkdir(parents=True,exist_ok=True)
rate=16000
with wave.open(str(out),'wb') as wav:
 wav.setparams((1,2,rate,0,'NONE','not compressed'))
 samples=[]
 for i in range(rate*4):
  t=i/rate;part=t%1;envelope=max(0,min(1,part/.04,(.65-part)/.1))
  sample=int(9000*envelope*(math.sin(2*math.pi*523.25*t)+.35*math.sin(2*math.pi*659.25*t))/1.35)
  samples.append(struct.pack('<h',sample))
 wav.writeframes(b''.join(samples))
print('Offline chime prepared:',out.stat().st_size,'bytes')
