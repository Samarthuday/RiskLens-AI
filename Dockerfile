FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=7860 \
    RISKLENS_DATABASE_URL=sqlite:////app/data/risklens.sqlite3

ARG INSTALL_MODEL_CPU=false

RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml requirements.lock ./
COPY app ./app
COPY src ./src
COPY public ./public
COPY research ./research
COPY artifacts/.gitkeep ./artifacts/.gitkeep
RUN python -m pip install --no-cache-dir --upgrade pip \
    && if [ "$INSTALL_MODEL_CPU" = "true" ]; then \
         python -m pip install --no-cache-dir -c requirements.lock '.[model-cpu]'; \
       else \
         python -m pip install --no-cache-dir -c requirements.lock .; \
       fi \
    && useradd --create-home --uid 10001 risklens \
    && mkdir -p /app/data /app/artifacts \
    && chown -R risklens:risklens /app
USER risklens
EXPOSE 7860
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:7860/ready', timeout=3)" || exit 1
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-7860}"]
