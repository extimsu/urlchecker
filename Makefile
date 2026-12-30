BIN     := urlchecker
VERSION ?= $(shell git describe --tags --match 'v*' --dirty 2>/dev/null | sed 's/^v//' || echo dev)
COMMIT  ?= $(shell git rev-parse --short HEAD 2>/dev/null || echo unknown)
DATE    ?= $(shell date -u +%Y-%m-%dT%H:%M:%SZ)
IMAGE   ?= ghcr.io/extimsu/urlchecker

.PHONY: build test e2e lint image clean help
.DEFAULT_GOAL := help

build: ## Build bin/urlchecker
	VERSION='$(VERSION)' COMMIT='$(COMMIT)' DATE='$(DATE)' hack/build.sh bin/$(BIN)

test: ## Run the unit tests
	blood test

e2e: build ## Test the binary against local servers (ICMP and Kubernetes cases need Linux and root)
	python3 tests/e2e.py bin/$(BIN)

lint: ## Type-check and lint
	blood check
	blood lint

image: ## Build a local image, IMAGE:VERSION
	docker build --build-arg VERSION=$(VERSION) --build-arg COMMIT=$(COMMIT) --build-arg DATE=$(DATE) -t $(IMAGE):$(VERSION) .

clean: ## Remove build output
	rm -rf bin dist

help: ## Show this help
	@grep -E '^[a-z0-9-]+:.*## ' $(MAKEFILE_LIST) | awk -F ':.*## ' '{printf "  %-10s %s\n", $$1, $$2}'
