# Image build step: fetch the default local embedding model, so the first run does not wait for it.
python -c "from fastembed import TextEmbedding; TextEmbedding(model_name='BAAI/bge-small-en-v1.5', cache_dir='/srv/models')"
