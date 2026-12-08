# Generic image for SDK-based demo services.
# Build from repo root:  docker build -f services/Dockerfile --build-arg SERVICE=text_stats .
# MODULE picks the app when a folder holds several services (services/rag: ingest, search).
FROM python:3.12-slim
ARG SERVICE
ARG MODULE=app
ENV MODULE=${MODULE}
WORKDIR /srv
COPY sdk /tmp/sdk
RUN pip install --no-cache-dir /tmp/sdk && rm -rf /tmp/sdk
COPY services/${SERVICE}/ /srv/
RUN if [ -f requirements.txt ]; then pip install --no-cache-dir -r requirements.txt; fi
RUN if [ -f setup.sh ]; then sh setup.sh; fi
EXPOSE 8000
CMD uvicorn "${MODULE}:app" --host 0.0.0.0 --port 8000
