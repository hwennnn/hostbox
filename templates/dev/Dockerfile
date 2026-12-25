ARG HOSTBOX_BASE=hostbox-template-base
FROM rust:1.100.0-slim-trixie@sha256:e9d95b74296f7126a83ae3d041aeaba1ff4c478f13abc5cc034fcf7c131c3d4a AS rust
RUN rustup component add clippy rustfmt \
    && chmod -R go-w /usr/local/rustup /usr/local/cargo

FROM $HOSTBOX_BASE
LABEL hostbox.min_mem_mib="1024"
COPY toolchains.sh /etc/profile.d/
COPY launch /usr/local/lib/hostbox-toolchain
RUN case "$(dpkg --print-architecture)" in arm64|amd64) ;; *) exit 1;; esac \
    && rm /etc/passwd /etc/group \
    && cp /etc/hostbox/passwd /etc/hostbox/group /etc/ \
    && apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-pip python3-venv \
        openjdk-21-jdk-headless build-essential pkg-config git git-lfs gh ripgrep \
        fd-find jq make unzip zip xz-utils sqlite3 openssh-client less procps ca-certificates \
    && ln -s /usr/bin/fdfind /usr/local/bin/fd \
    && rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/* /usr/local/lib/node_modules \
    && mv /etc/passwd /etc/group /etc/hostbox/ \
    && ln -s ../run/passwd /etc/passwd \
    && ln -s ../run/group /etc/group
COPY --from=node:26.13.1-trixie-slim@sha256:e6bedef217677b276c591795e169840edd9096dbf13f29df8ef8d1856b8820bc /usr/local/bin/node /usr/local/bin/
COPY --from=node:26.13.1-trixie-slim@sha256:e6bedef217677b276c591795e169840edd9096dbf13f29df8ef8d1856b8820bc /usr/local/lib/node_modules /usr/local/lib/node_modules
COPY --from=ghcr.io/astral-sh/uv:0.11.33@sha256:77280f2f771df71f90786c314fe1bbc1e023feac652969bbf139c280babf2eb7 /uv /uvx /usr/local/bin/
COPY --from=golang:1.27.4-trixie@sha256:b54b2639de8c1bfe538ec5ffc45f29b1932235ac5f6d63c059853646677112d9 /usr/local/go /usr/local/go
COPY --from=rust /usr/local/rustup /opt/rustup
COPY --from=rust /usr/local/cargo/bin /opt/cargo/bin
COPY --from=oven/bun:1.4.3@sha256:ec06c3b6cea04192ae6770c434f668ca41d343ad19fa6472216c7b48be39c598 /usr/local/bin/bun /usr/local/bin/
RUN curl -fsSL --retry 3 https://registry.npmjs.org/corepack/-/corepack-0.36.0.tgz -o /tmp/corepack.tgz \
    && echo '9128cfe26aee0c99f4fc68c15c6b8b12309a68be0de2c012cdfea2a463cb722f  /tmp/corepack.tgz' | sha256sum -c - \
    && mkdir /usr/local/lib/node_modules/corepack \
    && tar -xzf /tmp/corepack.tgz --strip-components=1 -C /usr/local/lib/node_modules/corepack \
    && ln -s ../lib/node_modules/corepack/dist/corepack.js /usr/local/bin/corepack \
    && corepack enable \
    && ln -s bun /usr/local/bin/bunx \
    && ln -s /usr/local/go/bin/* /opt/rustup/toolchains/*/bin/* /usr/local/bin/ \
    && chmod 755 /usr/local/lib/hostbox-toolchain \
    && for tool in cargo rustc rustdoc cargo-clippy clippy-driver cargo-fmt rustfmt go gofmt npm npx uv uvx corepack yarn yarnpkg pnpm pnpx bun bunx; do \
        mv /usr/local/bin/$tool /usr/local/bin/.$tool; \
        ln -s /usr/local/lib/hostbox-toolchain /usr/local/bin/$tool; done \
    && ln -sf .bun /usr/local/bin/.bunx \
    && ln -s /usr/local/lib/hostbox-toolchain /usr/local/bin/rustup \
    && find / -xdev -type f -perm /6000 -exec chmod a-s {} + \
    && dpkg-query -W > /etc/hostbox/dev-packages \
    && rm -rf /tmp/* /root/.cache
