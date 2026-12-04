FROM python:3.12-slim
RUN pip install --no-cache-dir sherpa-onnx==1.13.8 numpy==2.2.6 aiohttp==3.13.3 av==16.1.0 opencc-python-reimplemented==0.1.7
WORKDIR /app
COPY server.py /app/server.py
CMD ["python", "-u", "server.py"]
