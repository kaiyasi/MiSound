FROM python:3.12-slim
RUN pip install --no-cache-dir faster-whisper==1.2.1 aiohttp==3.13.3 av==16.1.0
WORKDIR /app
COPY server.py /app/server.py
ENV HF_HOME=/models OMP_NUM_THREADS=4
CMD ["python", "server.py"]
