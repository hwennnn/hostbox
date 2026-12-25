export RUSTUP_HOME=${RUSTUP_HOME:-/opt/rustup} GOTOOLCHAIN=${GOTOOLCHAIN:-local}
export UV_PYTHON_DOWNLOADS=${UV_PYTHON_DOWNLOADS:-never}
if [ "$(/usr/bin/id -un)" != agent ]; then return; fi
export CARGO_HOME=${CARGO_HOME:-/data/home/.cargo}
export GOPATH=${GOPATH:-/data/home/go} GOCACHE=${GOCACHE:-/data/home/.cache/go-build}
export UV_CACHE_DIR=${UV_CACHE_DIR:-/data/home/.cache/uv}
export UV_TOOL_DIR=${UV_TOOL_DIR:-/data/home/.local/share/uv/tools}
export UV_TOOL_BIN_DIR=${UV_TOOL_BIN_DIR:-/data/home/.local/bin}
export npm_config_cache=${npm_config_cache:-/data/home/.cache/npm}
export npm_config_prefix=${npm_config_prefix:-/data/home/.local}
export COREPACK_HOME=${COREPACK_HOME:-/data/home/.cache/corepack}
export BUN_INSTALL_CACHE_DIR=${BUN_INSTALL_CACHE_DIR:-/data/home/.cache/bun}
export PATH="$CARGO_HOME/bin:$GOPATH/bin:$npm_config_prefix/bin:$UV_TOOL_BIN_DIR:$PATH"
