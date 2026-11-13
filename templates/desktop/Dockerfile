FROM hostbox-template-base
RUN rm /etc/passwd /etc/group \
    && cp /etc/hostbox/passwd /etc/hostbox/group /etc/ \
    && apt-get update \
    && apt-get install -y --no-install-recommends tigervnc-standalone-server xauth \
        openbox chromium fonts-dejavu-core xdotool scrot procps iproute2 \
    && rm -rf /var/lib/apt/lists/* \
    && mv /etc/passwd /etc/group /etc/hostbox/ \
    && ln -s ../run/passwd /etc/passwd \
    && ln -s ../run/group /etc/group
COPY --chmod=0755 hostbox-desktop /usr/local/bin/
