FROM debian:trixie-slim@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates iproute2 openssl python3 \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /opt/hostbox \
    && touch /opt/hostbox/__init__.py
COPY . /opt/hostbox/egress/
ENV PYTHONPATH=/opt PYTHONDONTWRITEBYTECODE=1 TMPDIR=/run
USER 65534:65534
CMD ["python3", "-m", "hostbox.egress"]
