# The coworker-assistant HR tools (one process, four services). Build from the repository root:
#   docker build -f demos/coworker-assistant/service/Dockerfile .
FROM python:3.12-slim
WORKDIR /srv
COPY sdk /tmp/sdk
RUN pip install --no-cache-dir /tmp/sdk && rm -rf /tmp/sdk
COPY demos/coworker-assistant/service/*.py /srv/
EXPOSE 8000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
