ARG PYTHON_BASE=python:3.14.11-alpine3.24@sha256:648478d95d4e8bc6962522ad90027fbef3ffce2cfe17f964138dfab8f2c5b6c7
FROM ${PYTHON_BASE} AS base

LABEL org.opencontainers.image.title="SFTPWarden watcher" \
      org.opencontainers.image.description="Local-to-remote SFTPWarden user-provider watcher" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apk upgrade --no-cache \
    && apk add --no-cache openssh-client rsync tini 'zlib>=1.4-r0'

COPY docker/watcher/entrypoint.sh /usr/local/bin/sftpwarden-watcher-entrypoint
RUN chmod 0755 /usr/local/bin/sftpwarden-watcher-entrypoint
ENTRYPOINT ["tini", "--", "sftpwarden-watcher-entrypoint"]

FROM base AS dependencies
COPY requirements/watcher.txt /dependencies.txt
RUN pip install --no-cache-dir --no-compile --ignore-installed --prefix=/deps \
    --require-hashes --only-binary=:all: -r /dependencies.txt

FROM base AS source-build
WORKDIR /opt/sftpwarden
COPY requirements/backend.txt /backend.txt
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r /backend.txt
COPY pyproject.toml README.md LICENSE ./
COPY sftpwarden ./sftpwarden
RUN pip wheel --no-index --no-deps --no-build-isolation --wheel-dir /candidate .

FROM base AS installed-dependencies
COPY --from=dependencies /deps/ /usr/local/

FROM installed-dependencies AS watcher-source
RUN --mount=type=bind,from=source-build,source=/candidate,target=/candidate \
    set -eu; set -- /candidate/*.whl; test "$#" -eq 1; \
    PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_ROOT_USER_ACTION=ignore \
    pip install --no-index --no-deps --no-cache-dir --no-compile /candidate/*.whl \
    && pip check \
    && rm -rf /root/.cache /usr/local/bin/pip* \
        /usr/local/lib/python3.14/ensurepip \
        /usr/local/lib/python3.14/site-packages/pip* \
    && find /usr/local -depth -type d -name __pycache__ -exec rm -rf '{}' + \
    && find /usr/local -type f -name '*.pyc' -delete

FROM installed-dependencies AS watcher-wheel
RUN --mount=type=bind,source=dist,target=/candidate \
    set -eu; set -- /candidate/*.whl; test "$#" -eq 1; \
    PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_ROOT_USER_ACTION=ignore \
    pip install --no-index --no-deps --no-cache-dir --no-compile /candidate/*.whl \
    && pip check \
    && rm -rf /root/.cache /usr/local/bin/pip* \
        /usr/local/lib/python3.14/ensurepip \
        /usr/local/lib/python3.14/site-packages/pip* \
    && find /usr/local -depth -type d -name __pycache__ -exec rm -rf '{}' + \
    && find /usr/local -type f -name '*.pyc' -delete

FROM watcher-source AS watcher
