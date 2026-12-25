ARG HOSTBOX_BASE=hostbox-template-base
FROM $HOSTBOX_BASE
LABEL hostbox.desktop=true hostbox.min_mem_mib=2048
RUN rm /etc/passwd /etc/group \
    && cp /etc/hostbox/passwd /etc/hostbox/group /etc/ \
    && apt-get update \
    && apt-get install -y --no-install-recommends tigervnc-standalone-server xauth \
        openbox chromium fonts-dejavu-core xdotool wmctrl scrot procps iproute2 \
    && rm -rf /var/lib/apt/lists/* \
    && mv /etc/passwd /etc/group /etc/hostbox/ \
    && ln -s ../run/passwd /etc/passwd \
    && ln -s ../run/group /etc/group
COPY hostbox-desktop /usr/local/bin/
COPY browser.py /usr/local/lib/hostbox/
RUN chmod 0755 /usr/local/bin/hostbox-desktop && chmod 0644 /usr/local/lib/hostbox/browser.py
LABEL hostbox.vcpus=2
