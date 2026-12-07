FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Create the data directory (the compose named volume mounts here) and hand
# ownership to the non-root user so SQLite and reclaim temp files are writable.
RUN useradd --create-home app \
    && mkdir -p /app/data \
    && chown -R app:app /app
USER app

ENV DATA_DIR=/app/data
EXPOSE 8080

CMD ["python", "app.py"]
