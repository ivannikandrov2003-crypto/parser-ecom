ARG APP_PYTHON_IMAGE=python:3.14-slim
FROM ${APP_PYTHON_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    GIGACHAT_CA_BUNDLE=/opt/parser-ecom/gigachat-ca.pem \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    PIPELINE_LOCK_PATH=/tmp/parser-ecom-refresh.lock

WORKDIR /opt/parser-ecom

COPY requirements.txt ./
RUN apt-get update && apt-get install -y --no-install-recommends curl git ca-certificates \
    && python -m pip install --no-cache-dir --disable-pip-version-check -r requirements.txt \
    && rm -rf /var/lib/apt/lists/*

COPY docker/russian-trusted-root-ca.crt ./
RUN (cat "$(python -m certifi)" && printf '\n' && cat russian-trusted-root-ca.crt) > "$GIGACHAT_CA_BUNDLE"

RUN python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -m 0700 -o 10001 -g 10001 /var/lib/parser-ecom/tdlib \
    && install -m 0600 -o 10001 -g 10001 /dev/null /var/lib/parser-ecom/tdlib/.keep

COPY app/ ./app/
COPY bot.py config.py parser.py ./

USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
