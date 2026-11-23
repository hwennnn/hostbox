FROM debian:trixie-slim@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2
COPY base/snapshot.sh /etc/apt/
RUN sh /etc/apt/snapshot.sh && apt-get update \
    && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends e2fsprogs \
    && rm -rf /var/lib/apt/lists/*
COPY export/export.sh /usr/local/bin/
ENTRYPOINT ["/bin/sh", "/usr/local/bin/export.sh"]
