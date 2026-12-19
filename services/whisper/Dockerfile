FROM python:3.12-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir --only-binary=:all: faster-whisper==1.2.1 ctranslate2==4.9.4 onnxruntime==1.32.0 fastapi==0.121.3 uvicorn==0.38.0
# Bake the multilingual checkpoint into the image so runtime can stay offline.
RUN python -c "from huggingface_hub import snapshot_download; snapshot_download('Systran/faster-whisper-small', revision='536b0662742c02347bc0e980a01041f333bce120', local_dir='/model', allow_patterns=['model.bin','config.json','tokenizer.json','vocabulary.txt'])"
ENV HF_HUB_OFFLINE=1 OMP_NUM_THREADS=4
COPY app.py .
USER 65534:65534
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
