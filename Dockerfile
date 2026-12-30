FROM python:3.12-slim-bookworm
LABEL maintainer="Luis Perez <luis.perez.live@gmail.com>"

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Copy Pipfile and Pipfile.lock
COPY Pipfile Pipfile.lock ./

# Install dependencies using Pipenv, verify lockfile integrity, and keep image lean
RUN pip install --no-cache-dir --root-user-action=ignore pipenv \
    && pipenv install --system --deploy --clear \
    && pip uninstall -y --root-user-action=ignore pipenv \
    && rm -rf /root/.cache

# Create a non-root user and prepare writable application and volume directories
RUN addgroup --system appuser \
    && adduser --system --ingroup appuser --home /home/appuser appuser \
    && mkdir -p /data \
    && chown -R appuser:appuser /app /data

# Copy remaining application files
COPY --chown=appuser:appuser . ./

RUN chmod +x /app/entrypoint.sh /app/serve.sh

# Fix ownership on mounted /data volumes (which may be root-owned from prior deploys)
# and drop privileges to non-root appuser before execing the process command.
ENTRYPOINT ["/app/entrypoint.sh"]

# Set the entrypoint command to run your script
CMD ["python", "scraper.py", "--types=all"]
