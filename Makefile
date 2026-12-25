.PHONY: agent bench-ceilings gate slo test-docker test-isolation test-kvm kernel release

AGENT_OUT ?= hostbox-agent

agent: export agent_out := $(AGENT_OUT)
agent:
	case "$$agent_out" in /*) ;; *) agent_out="$$PWD/$$agent_out" ;; esac; \
	cd agent && CGO_ENABLED=0 GOOS=linux go build -ldflags=-E=main.entry -o "$$agent_out" .

gate:
	uv run ruff check hostbox tests sdk
	uv run lint-imports
	uv run pytest -q -rs -n 4 --dist loadgroup -m 'not docker and not isolation and not kvm and not install and not load'

test-docker:
	uv run pytest -q -m docker

test-isolation:
	uv run pytest -q -rs -s -m isolation tests/isolation

bench-ceilings:
	uv run hostbox template build base
	HOSTBOX_PORT=0 uv run hostbox bench ceilings --runtime docker

load-%:
	uv run python -m hostbox.bench.load $* $(ARGS)

slo:
	uv run python -m hostbox.bench.load table

test-kvm:
	uv sync --locked
	sudo -E env "PATH=$$PATH" HOME=/root .venv/bin/python -m pytest -q -rs -s -p no:cacheprovider -m kvm

release:
	scripts/release.sh

kernel:
	mkdir -p out/kernel
	docker run --rm --label hostbox.template=kernel -v "$(CURDIR)/templates/kernel:/src:ro" \
		-v "$(CURDIR)/templates/base/snapshot.sh:/snapshot.sh:ro" \
		-v "$(CURDIR)/out/kernel:/out" debian:trixie-slim@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2 /src/build.sh
