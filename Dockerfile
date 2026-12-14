FROM python:3.13-slim

# Run from the source, so /app stays the project folder, where logging.json is mounted
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app/src DISPATCH_DATA=/data LOG_DIR=/data/logs
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# The embedding model that finds notes by meaning (notes/embeddings.py's MODEL), in the image, so the
# container never downloads it
ENV DISPATCH_MODELS=/app/models DISPATCH_MODELS_OFFLINE=1
RUN python -c "from fastembed import TextEmbedding; TextEmbedding('BAAI/bge-small-en-v1.5', cache_dir='/app/models')" \
    && chmod -R a+rX /app/models
COPY src/ src/

# compose.yaml runs it as your own user, so files in ./data stay yours
USER 1000:1000
EXPOSE 11437
CMD ["python", "-m", "dispatcher"]