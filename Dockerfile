FROM python:3.13-slim

# Run from the source, so /app stays the project folder, where logging.json is mounted
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app/src DISPATCH_DATA=/data LOG_DIR=/data/logs
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src/ src/

# compose.yaml runs it as your own user, so files in ./data stay yours
USER 1000:1000
EXPOSE 11437
CMD ["python", "-m", "dispatcher"]