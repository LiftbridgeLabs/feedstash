# The Cloudflare email worker as one file people paste into the Cloudflare dashboard (Settings → Apps offers it as a
# download), bundled here so it always matches clients/email-worker. Pinned like the image below.
FROM node:22-alpine@sha256:83d923b3c7447fd998cbada9d918d67f64efc7375a104f4ce681f0e8cd496400 AS email-worker
WORKDIR /worker
COPY clients/email-worker/package.json clients/email-worker/package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts
COPY clients/email-worker/src ./src
RUN npx --yes esbuild@0.28.2 src/index.js --bundle --format=esm --minify --outfile=/out/feedstash-email-worker.js

# Pinned to an exact image, like requirements.txt; Dependabot proposes updates.
FROM python:3.15-slim@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f

ARG VERSION=dev
ARG REVISION=unknown
LABEL org.opencontainers.image.title="FeedStash" \
      org.opencontainers.image.description="Self-hosted feed reader and read-it-later stash" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}"

ENV FEEDSTASH_VERSION=${VERSION} \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATABASE_PATH=/data/feedstash.db \
    HOST=0.0.0.0 \
    PORT=8672 \
    FORWARDED_ALLOW_IPS=127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10,fc00::/7 \
    PUID=1000 \
    PGID=1000

WORKDIR /srv

COPY requirements.txt .
# pip has done its job once the packages are in. It carries its own older copies of other libraries, so it goes.
RUN pip install -r requirements.txt \
    && python -m pip uninstall -y pip \
    && rm -rf "$(python -c 'import ensurepip, os; print(os.path.dirname(ensurepip.__file__))')"

COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
COPY app ./app
COPY CHANGELOG.md ./
# Offered as downloads in Settings → Apps: the browser extension (zipped when asked for) and the bundled worker.
COPY clients/extension ./clients/extension
COPY --from=email-worker /out/feedstash-email-worker.js ./clients/email-worker/feedstash-email-worker.js
RUN chmod 755 /usr/local/bin/docker-entrypoint.sh && mkdir -p /data
# The base image ships Python's standard library without its compiled files, and nothing is compiled while
# running (PYTHONDONTWRITEBYTECODE), so every new Python process compiled what it imported: about 2 seconds of
# processor for the health check below, every 30 seconds, and past its limit on a server held to half a
# processor. Compiled once here instead. site-packages is left out: pip compiled it when installing.
RUN python -m compileall -q -x 'site-packages' "$(python -c 'import sysconfig; print(sysconfig.get_path("stdlib"))')" app

VOLUME ["/data"]
EXPOSE 8672
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT', '8672'), timeout=4)"

# The entrypoint starts as root only to fix the data folder's owner, then runs the app as PUID:PGID.
# One process: the background feed refresher must not run in several workers.
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["python", "-m", "app"]
