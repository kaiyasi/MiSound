"""Private, memory-only audio transcription for the speaker gateway."""
import asyncio
import io
import logging
import math
import os
from aiohttp import web
from faster_whisper import WhisperModel

MODEL = WhisperModel(os.environ.get("MIPOD_ASR_MODEL", "small"), device="cpu", compute_type="int8", cpu_threads=int(os.environ.get("MIPOD_ASR_THREADS", "4")),
                     download_root="/models", num_workers=1)
LOCK = asyncio.Lock()

def reliable_text(segments):
    # Reject the entire utterance rather than dropping words such as negations.
    segments = list(segments)
    for segment in segments:
        values = (segment.avg_logprob, segment.no_speech_prob, segment.compression_ratio)
        if (not all(math.isfinite(v) for v in values)
                or (segment.avg_logprob < -1.0 and segment.no_speech_prob > 0.6)
                or segment.compression_ratio > 2.4):
            logging.warning("ASR rejected: logprob=%.3f no_speech=%.3f compression=%.3f", *values)
            return ""
    return "".join(s.text for s in segments).strip()


def transcribe(data):
    segments, _ = MODEL.transcribe(io.BytesIO(data), language="zh", beam_size=5,
                                  vad_filter=True, condition_on_previous_text=False,
                                  vad_parameters={"threshold": 0.35, "min_speech_duration_ms": 100,
                                                  "min_silence_duration_ms": 300, "speech_pad_ms": 300},
                                  # No command examples or hotwords: do not prime device actions.
                                  initial_prompt=None, hotwords=None, temperature=0.0,
                                  log_prob_threshold=-1.0, no_speech_threshold=0.6,
                                  compression_ratio_threshold=2.4)
    return reliable_text(segments)

async def speech(request):
    if LOCK.locked():
        raise web.HTTPServiceUnavailable(text="busy")
    reader = await request.multipart()
    audio = None
    async for part in reader:
        if part.name == "file":
            audio = await part.read(decode=False)
        else:
            await part.release()
    if not audio or len(audio) > 2_000_000:
        raise web.HTTPBadRequest(text="invalid audio")
    async with LOCK:
        try:
            text = await asyncio.to_thread(transcribe, bytes(audio))
        except Exception:
            raise web.HTTPBadRequest(text="cannot decode audio") from None
    return web.json_response({"text": text})

async def health(_):
    return web.json_response({"ready": True})

app = web.Application(client_max_size=2_100_000)
app.router.add_post("/audio/transcriptions", speech)
app.router.add_get("/health", health)
web.run_app(app, host="0.0.0.0", port=8000, access_log=None)
