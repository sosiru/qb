FROM python:3.11-slim AS builder

WORKDIR /usr/src/app

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

COPY . .

RUN python manage.py collectstatic --noinput --clear


FROM python:3.11-slim

WORKDIR /usr/src/app

COPY --from=builder /usr/local/lib/python3.11/site-packages /usr/local/lib/python3.11/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

COPY --from=builder /usr/src/app /usr/src/app

COPY --from=builder /usr/src/app/staticfiles /usr/src/app/staticfiles

RUN useradd -m -r appuser && \
    chown -R appuser:appuser /usr/src/app && \
    chmod -R 755 /usr/src/app/staticfiles

USER appuser

EXPOSE 8000

# One process on purpose: base/scheduler.py runs the background payment loop inside each worker process, so more
# workers would run it several times. Concurrency comes from threads (gthread), which also share the process's
# persistent DB connections (CONN_MAX_AGE). Raise WEB_CONCURRENCY only after moving the scheduler out of the web pod.
ENV WEB_CONCURRENCY=1 GUNICORN_THREADS=8
CMD ["sh", "-c", "python manage.py migrate && \
                  gunicorn qb.wsgi:application \
                  --bind 0.0.0.0:8000 \
                  --workers ${WEB_CONCURRENCY} \
                  --worker-class gthread \
                  --threads ${GUNICORN_THREADS} \
                  --keep-alive 5 \
                  --timeout 120"]
