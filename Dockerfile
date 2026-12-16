# Catalyst on Fly.io: a small Linux machine that runs the dashboard and the twice-daily scans.
# Built automatically by `fly deploy`. Your data lives on the volume mounted at /data, not in here.
#
# The base image is pinned to Python 3.12 on Debian 12 (bookworm). For a fully repeatable build you can
# also pin its exact digest: run  docker buildx imagetools inspect python:3.12-slim-bookworm  and change
# the line below to  FROM python:3.12-slim-bookworm@sha256:<the digest it prints>
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=America/New_York \
    CATALYST_DATA_DIR=/data

# git = GitHub archive, tzdata = Eastern time for the schedule, sqlite3 + nano = checking the database and
# editing settings. setpriv (already in the image, util-linux) lets start.sh drop from root to 'app'.
RUN apt-get update \
 && apt-get install -y --no-install-recommends git tzdata ca-certificates sqlite3 nano \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --gid 1000 app \
 && useradd --uid 1000 --gid app --create-home --home-dir /home/app --shell /usr/sbin/nologin app

WORKDIR /app
# Exact versions with checksums (requirements.lock): a build can't silently pick up a new or tampered package.
# To update them on purpose:  uv pip compile requirements.txt --python-version 3.12 \
#   --python-platform x86_64-unknown-linux-gnu --generate-hashes -o requirements.lock
COPY requirements.txt requirements.lock ./
RUN pip install --require-hashes -r requirements.lock

# The code belongs to root and is read-only for the app user, so the running app can't change itself.
COPY . .
RUN chmod 755 /app/start.sh && chmod -R a+rX /app

EXPOSE 8501
# start.sh starts as root only to prepare /data, then switches to the 'app' user before anything else runs.
CMD ["/app/start.sh"]
