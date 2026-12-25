FROM debian:trixie-slim@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2
COPY snapshot.sh /etc/apt/
RUN sh /etc/apt/snapshot.sh && apt-get update \
    && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends ca-certificates curl git python3 socat \
    && rm -rf /var/lib/apt/lists/* \
    && sed -i '/^if \[ "$(id -u)" -eq 0 \]; then$/,/^export PATH$/d' /etc/profile \
    && ! grep -q PATH /etc/profile \
    && ln -s python3 /usr/bin/python \
    && ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && useradd -u 1000 -d /data/home -s /bin/bash agent \
    && useradd -u 1001 -d / -s /usr/sbin/nologin init \
    && useradd -u 1002 -d /data/desktop -s /bin/bash desktop \
    && install -d -m 1777 /data \
    && mkdir /etc/hostbox \
    && mv /etc/passwd /etc/group /etc/hostbox/ \
    && ln -s ../run/passwd /etc/passwd \
    && ln -s ../run/group /etc/group
COPY --from=ghcr.io/astral-sh/uv:0.9.7@sha256:ba4857bf2a068e9bc0e64eed8563b065908a4cd6bfb66b531a9c424c8e25e142 /uv /uvx /usr/local/bin/
COPY --from=node:24-trixie-slim@sha256:0820eaa85e07d0490446dd01d14707e17e6108a36988cf374899cd057eb3812d /usr/local/bin/node /usr/local/bin/
COPY --from=node:24-trixie-slim@sha256:0820eaa85e07d0490446dd01d14707e17e6108a36988cf374899cd057eb3812d /usr/local/lib/node_modules /usr/local/lib/node_modules
COPY hostbox-init hostbox-job /usr/local/bin/
