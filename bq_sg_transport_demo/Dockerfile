FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080

COPY pyproject.toml ./
RUN pip install --no-cache-dir \
    "fastapi>=0.115.0" \
    "uvicorn[standard]>=0.32.0" \
    "google-cloud-bigquery>=3.27.0" \
    "google-genai>=1.0.0" \
    "pydantic>=2.9.0" \
    "python-dotenv>=1.0.1"

RUN useradd --create-home --shell /usr/sbin/nologin appuser
COPY app/ ./app/
COPY web/ ./web/
USER appuser

EXPOSE 8080
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080}"]
