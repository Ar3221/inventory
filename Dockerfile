FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src

COPY pyproject.toml README.md ./
COPY src/ ./src/
COPY db/ ./db/
COPY config/ ./config/

RUN pip install --no-cache-dir .

EXPOSE 8000
CMD ["uvicorn", "wh_inv.api.app:create_default_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
