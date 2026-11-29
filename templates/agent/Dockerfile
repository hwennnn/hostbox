ARG HOSTBOX_BASE=hostbox-template-base
FROM $HOSTBOX_BASE
LABEL hostbox.min_mem_mib="1024" \
    hostbox.egress_hosts='["api.anthropic.com","pypi.org","files.pythonhosted.org","registry.npmjs.org"]'
ENV DISABLE_AUTOUPDATER=1
RUN set -eu; \
    case "$(dpkg --print-architecture)" in \
    arm64) arch=arm64 \
        claude=ec1abeda9e3a52da2be26e13e5ff912dd9934a33fa23f8ac4184131aa54324a02e84313a771101170ff4cb33bf3c6a9c998462e3998978dfcb9f55d0a8716172 \
        vendor=f73d7bb786db509f540886f8f4ee0fa00fa48bee39ab7addf2767c3de1fab189e52a406577f5e9a3f392de1dd38bde78f9fa2c857e28ee4e53094f0def3cea40 ;; \
    amd64) arch=x64 \
        claude=714007f56ecaadc7cce6fee15a3befd6bbabbc0020bce7be0557ce964d7bb171f756a87d57eb558f45998a7e91889f0c899ed1a44b557da54a3dc82b637c7a57 \
        vendor=97ae8d664420764d82de96dc7d42c3cf8db2114079f3531503a23e638dd6a78388a84cbbdc709d999d064e37801d8db272e1f8374d1df55b0baf04f58f1b214f ;; \
    *) exit 1 ;; \
    esac; \
    npm=https://registry.npmjs.org codex=/usr/local/lib/node_modules/@openai/codex; cd /tmp; \
    curl -fsSL --retry 3 -o claude.tgz "$npm/@anthropic-ai/claude-code-linux-$arch/-/claude-code-linux-$arch-2.1.323.tgz"; \
    curl -fsSL --retry 3 -o codex.tgz "$npm/@openai/codex/-/codex-0.171.0.tgz"; \
    curl -fsSL --retry 3 -o vendor.tgz "$npm/@openai/codex/-/codex-0.171.0-linux-$arch.tgz"; \
    printf '%s  %s\n' "$claude" claude.tgz "$vendor" vendor.tgz \
        d48385ccbd9783cead2ddc3a903a371a829b91010d8108bb4c8eab944bcdd77d91ee7812c3b48d3884284dc9cacd2659f247fd37d1b29c2c1e4a86856ea93612 codex.tgz \
        | sha512sum -c -; \
    tar -xzf claude.tgz --no-same-owner --strip-components=1 -C /usr/local/bin package/claude; \
    mkdir -p "$codex" && tar -xzf codex.tgz --no-same-owner --strip-components=1 -C "$codex"; \
    tar -xzf vendor.tgz --no-same-owner --strip-components=1 -C "$codex" package/vendor; \
    ln -s ../lib/node_modules/@openai/codex/bin/codex.js /usr/local/bin/codex; \
    chmod -R go-w,a+rX "$codex" /usr/local/bin/claude && rm -rf /tmp/*
