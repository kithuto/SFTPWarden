ARG PYTHON_BASE=python:3.14.11-alpine3.24@sha256:648478d95d4e8bc6962522ad90027fbef3ffce2cfe17f964138dfab8f2c5b6c7
ARG OPENSSH_VERSION=10.3_p1-r2
ARG VSFTPD_VERSION=3.0.5-r3
FROM ${PYTHON_BASE} AS session-build
ARG OPENSSH_VERSION
RUN apk add --no-cache build-base autoconf automake linux-headers openssl-dev zlib-dev \
    libedit-dev libfido2-dev utmps-dev utmps-static curl patch
WORKDIR /build
RUN apk add --no-cache linux-pam-dev
COPY docker/runtime/build-session.sh docker/runtime/shared-sftp.patch docker/runtime/admission.patch docker/runtime/admit.c /
RUN sh /build-session.sh
COPY docker/runtime/pam-service.c /
RUN gcc -DSW_PAM -D_GNU_SOURCE -fPIC -shared -Os -fstack-protector-strong \
    -Werror=implicit-function-declaration -Wl,-z,now,-z,relro,-z,defs \
    -o pam_sftpwarden.so /admit.c /pam-service.c -lpam -lcrypto \
    && install -Dm755 pam_sftpwarden.so /out/usr/lib/security/pam_sftpwarden.so
COPY docker/runtime/qualify-pam.c /
RUN --network=none mkdir -p /run/sftpwarden/sessions /data/jail \
    && addgroup -g 49002 login_probe \
    && adduser -D -H -u 49001 -h /data/jail -s /sbin/nologin probe \
    && addgroup probe login_probe \
    && gcc -DSW_PAM -D_GNU_SOURCE -Werror=implicit-function-declaration \
        -Wl,--wrap=crypt,--wrap=rename -o qualify-pam /qualify-pam.c -lpam -lcrypto \
    && ./qualify-pam

FROM ${PYTHON_BASE} AS ftp-build
ARG VSFTPD_VERSION
WORKDIR /build
RUN if [ "$(apk --print-arch)" = x86_64 ]; then \
    apk add --no-cache build-base patch curl openssl-dev libcap-dev linux-pam-dev linux-headers; fi
COPY docker/runtime/build-vsftpd.sh docker/runtime/vsftpd-musl.patch /
RUN sh /build-vsftpd.sh

FROM ${PYTHON_BASE} AS base
ARG OPENSSH_VERSION
ARG VSFTPD_VERSION

LABEL org.opencontainers.image.title="SFTPWarden" \
      org.opencontainers.image.description="Lightweight OpenSSH SFTP runtime with declarative user provisioning" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SFTPWARDEN_CONFIG=/etc/sftpwarden/sftpwarden.yaml

RUN apk upgrade --no-cache \
    && apk add --no-cache "openssh-server=$OPENSSH_VERSION" shadow tini 'zlib>=1.4-r0' "vsftpd=$VSFTPD_VERSION" \
    && mkdir -p /etc/sftpwarden/host_keys /etc/sftpwarden/authorized_keys /var/lib/sftpwarden /data /run/sshd

COPY --from=session-build /out/ /
COPY --from=ftp-build /out/ /
RUN if [ "$(apk --print-arch)" = x86_64 ]; then \
    cd / && sha256sum -c usr/share/sftpwarden/vsftpd.sha256; fi
RUN cd / && sha256sum -c usr/lib/ssh/sshd-session.sha256 \
    && apk info -e "openssh-server=$OPENSSH_VERSION" \
    && /usr/sbin/sshd -V
COPY docker/runtime/sshd_config.template /etc/ssh/sshd_config
COPY docker/runtime/newusers.pam /etc/pam.d/newusers
COPY docker/runtime/vsftpd.pam /etc/pam.d/sftpwarden
COPY docker/runtime/entrypoint.sh /usr/local/bin/sftpwarden-entrypoint
RUN chmod 0755 /usr/local/bin/sftpwarden-entrypoint

EXPOSE 22
ENTRYPOINT ["tini", "--", "sftpwarden-entrypoint"]
CMD ["/usr/sbin/sshd", "-D", "-e"]

FROM base AS session-test
RUN apk add --no-cache "openssh-client-default=$OPENSSH_VERSION"
COPY docker/runtime/qualify-session.sh /
RUN --network=none sh /qualify-session.sh

FROM base AS dependencies
# PyMongo ships no musllinux wheels. Isolate its locked build backend from the image.
COPY requirements/mongo-build.txt /mongo-build.txt
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r /mongo-build.txt
COPY requirements/runtime.txt /dependencies.txt
RUN NO_EXT=1 pip install --no-cache-dir --no-compile --ignore-installed --prefix=/deps \
    --require-hashes --only-binary=:all: --no-binary=pymongo --no-build-isolation -r /dependencies.txt

FROM base AS source-build
WORKDIR /opt/sftpwarden
COPY requirements/backend.txt /backend.txt
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r /backend.txt
COPY pyproject.toml README.md LICENSE ./
COPY sftpwarden ./sftpwarden
RUN pip wheel --no-index --no-deps --no-build-isolation --wheel-dir /candidate .

FROM base AS installed-dependencies
RUN --mount=type=bind,from=session-test,source=/qualified,target=/qualified test -f /qualified
COPY --from=dependencies /deps/ /usr/local/

FROM installed-dependencies AS runtime-source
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

FROM installed-dependencies AS runtime-wheel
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

FROM runtime-source AS runtime
