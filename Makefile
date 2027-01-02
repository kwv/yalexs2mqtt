DOCKERHUB_USER ?= kwv4
IMAGE_NAME ?= yalexs2mqtt
# VERSION is the strict, exact tag for releases
VERSION ?= $(shell git describe --tags --exact-match 2>/dev/null | sed 's/^v//' || git tag -l 'v*' | sort -V | tail -n1 | sed 's/^v//')

# DEV_VERSION gets a descriptive version for local builds (e.g., "1.2.3-1-gabcdef-dirty")
# Falls back to "local-dev" if no tags exist
DEV_VERSION := $(shell git describe --tags --dirty --always 2>/dev/null | sed 's/^v//' || echo "local-dev")

REMOTE_IMAGE := $(DOCKERHUB_USER)/$(IMAGE_NAME)

.PHONY: build build-dev clean test check-version show-version

test:
	# Run tests using the virtual environment
	./venv/bin/pytest

# New target for local development builds
build-dev:
	@echo "Building dev image: $(IMAGE_NAME):$(DEV_VERSION)"
	docker build -t $(IMAGE_NAME):$(DEV_VERSION) .

check-version:
	@if [ -z "$(VERSION)" ]; then \
		echo "❌ No Git tag found. Please tag your commit (e.g., git tag v1.2.3)"; \
		exit 1; \
	else \
		echo "✅ Using version: $(VERSION)"; \
	fi
show-version:
	@echo "Release VERSION: $(VERSION)"
	@echo "Dev VERSION: $(DEV_VERSION)"

# Build with the latest released version number
build:
	docker build -t $(IMAGE_NAME):$(VERSION) .

clean:
	-docker rmi $(IMAGE_NAME):$(VERSION) || true
	-docker rmi $(REMOTE_IMAGE):$(VERSION) || true
	-docker rmi $(REMOTE_IMAGE):latest || true
	# Also clean up the dev image
	-docker rmi $(IMAGE_NAME):$(DEV_VERSION) || true
