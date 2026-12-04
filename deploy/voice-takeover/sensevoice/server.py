"""Fast local speech recognition using the existing native microphone stream."""
import asyncio,io,os,re,time
from pathlib import Path
import av,numpy as np,sherpa_onnx
from aiohttp import web
from opencc import OpenCC
MODEL_DIR=Path('/models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17')
MODEL=sherpa_onnx.OfflineRecognizer.from_sense_voice(model=str(MODEL_DIR/'model.int8.onnx'),tokens=str(MODEL_DIR/'tokens.txt'),use_itn=True,num_threads=4,debug=False)
CONVERT=OpenCC('s2twp')
LOCK=asyncio.Lock()

def decode(data):
    chunks=[]
    with av.open(io.BytesIO(data)) as container:
        resampler=av.AudioResampler(format='s16',layout='mono',rate=16000)
        for frame in container.decode(audio=0):
            chunks.extend(f.to_ndarray().reshape(-1) for f in resampler.resample(frame))
        chunks.extend(f.to_ndarray().reshape(-1) for f in resampler.resample(None))
    if not chunks: return ''
    samples=np.concatenate(chunks).astype(np.float32)/32768.0
    if len(samples)<1600 or not np.isfinite(samples).all() or float(np.max(np.abs(samples)))<0.0002: return ''
    stream=MODEL.create_stream();stream.accept_waveform(16000,samples);MODEL.decode_stream(stream)
    return CONVERT.convert(re.sub(r'<\|[^|]*\|>','',stream.result.text).strip())

async def speech(request):
    if LOCK.locked(): raise web.HTTPServiceUnavailable(text='busy')
    reader=await request.multipart();audio=None
    async for part in reader:
        if part.name=='file': audio=await part.read(decode=False)
        else: await part.release()
    if not audio or len(audio)>2_000_000: raise web.HTTPBadRequest(text='invalid audio')
    async with LOCK:
        start=time.monotonic()
        try: text=await asyncio.to_thread(decode,bytes(audio))
        except Exception: raise web.HTTPBadRequest(text='cannot decode audio') from None
    print('ASR elapsed_ms=',int((time.monotonic()-start)*1000),'characters=',len(text),flush=True)
    return web.json_response({'text':text})

async def health(_): return web.json_response({'ready':True,'model':'SenseVoice-int8'})
app=web.Application(client_max_size=2_100_000)
app.router.add_post('/audio/transcriptions',speech);app.router.add_get('/health',health)
web.run_app(app,host='0.0.0.0',port=8000,access_log=None)
