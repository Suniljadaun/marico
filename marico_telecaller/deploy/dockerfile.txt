# Production-ready multi-stage slim container for Marico AI Telecaller API & Guardrail Engine
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MARICO_DATA_PATH=/app/Marico_Synthetic_Data.xlsx

WORKDIR /app

# Install minimal system certs and dependencies
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r /app/requirements.txt redis>=5.0.0

# Copy application source & synthetic dataset
COPY Marico_Synthetic_Data.xlsx /app/Marico_Synthetic_Data.xlsx
COPY marico_telecaller /app/marico_telecaller

# Non-root security posture
RUN useradd --create-home --shell /bin/bash appuser && \
    chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/queue', timeout=3)"

CMD ["uvicorn", "marico_telecaller.component_4_voice_ui.api:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "4"]
