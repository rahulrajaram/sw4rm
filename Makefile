VENV=venv
PYTHON := $(VENV)/bin/python
PIP := $(VENV)/bin/pip
PY_OUT=sdks/py_sdk/sw4rm/protos
PROTO_DIR=protos
PROTOS=$(PROTO_DIR)/*.proto

.PHONY: protos
$(PY_OUT):
	mkdir -p $(PY_OUT)

# Generate into a temporary directory and move only changed files into place.
# Test suites run at the same time must never import a half-written stub.
protos: $(PY_OUT)
	@set -e; \
	tmp=$$(mktemp -d $(PY_OUT)/.tmp.XXXXXX); \
	trap 'rm -rf "$$tmp"' EXIT; \
	inc=$$($(PYTHON) -c "import pkg_resources, grpc_tools; print(pkg_resources.resource_filename('grpc_tools','_proto'))" 2>/dev/null || true); \
	$(PYTHON) -m grpc_tools.protoc -I$(PROTO_DIR) $${inc:+-I"$$inc"} --python_out="$$tmp" --grpc_python_out="$$tmp" --pyi_out="$$tmp" $(PROTOS); \
	sed -i 's/^import \(.*_pb2\)/from . import \1/' "$$tmp"/*_pb2.py "$$tmp"/*_pb2_grpc.py; \
	for file in "$$tmp"/*; do \
	  target=$(PY_OUT)/$${file##*/}; \
	  cmp -s "$$file" "$$target" || mv -f "$$file" "$$target"; \
	done

.PHONY: check-stubs
check-stubs:
	$(PYTHON) scripts/ensure_stubs_present.py

.PHONY: release
release: dev-deps protos check-stubs
	$(PYTHON) -m build

.PHONY: smoke-wheel
smoke-wheel:
	@set -e; \
	WHEEL=$$(ls -t dist/*.whl | head -n1); \
	if [ -z "$$WHEEL" ]; then echo "No wheel found in dist/. Run 'make release' first."; exit 1; fi; \
	. $(VENV)/bin/activate; \
	rm -f $(DEV_DEPS_STAMP); \
	python -m pip install --force-reinstall "$$WHEEL" >/dev/null; \
	python -c "import json; import subprocess; print('sw4rm import ok'); print(subprocess.run(['sw4rm-doctor'], capture_output=True, text=True).stdout)"

# -----------------------
# Dry-run and verification
# -----------------------
.PHONY: release-verify
release-verify: check-stubs
	@set -e; \
	echo "[verify] Running metadata verifier..."; \
	$(PYTHON) scripts/verify_dist_metadata.py; \
	if $(PYTHON) -m twine --version >/dev/null 2>&1; then \
	  echo "[verify] Running twine check..."; \
	  $(PYTHON) -m twine check dist/* || echo "[warn] 'twine check' failed; possibly due to older Twine not supporting Metadata-Version 2.4. Basic metadata verified."; \
	else \
	  echo "[verify] Twine not installed; skipping 'twine check'. Install with: $(PIP) install twine"; \
	fi

.PHONY: build-temp
build-temp: protos check-stubs
	@set -e; \
	outdir=$$(mktemp -d); \
	echo "[build-temp] Building into $$outdir"; \
	$(PYTHON) -m build --outdir "$$outdir"; \
	echo "[build-temp] Build complete. Cleaning $$outdir"; \
	rm -rf "$$outdir"; \
	echo "[build-temp] Done. No artifacts left behind."

.PHONY: publish-test
publish-test: release
	@set -e; \
	if ! $(PYTHON) -m twine --version >/dev/null 2>&1; then \
	  echo "[publish-test] twine not installed in venv. Install with: $(PIP) install twine"; \
	  exit 1; \
	fi; \
	$(PYTHON) -m twine upload --repository testpypi dist/*

.PHONY: publish
publish: release-verify
	@set -e; \
	if ! $(PYTHON) -m twine --version >/dev/null 2>&1; then \
	  echo "[publish] twine not installed in venv. Install with: $(PIP) install twine"; \
	  exit 1; \
	fi; \
	$(PYTHON) -m twine upload dist/*

.PHONY: tag
tag:
	@set -e; \
	ver=$$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml | head -n1); \
	if [ -z "$$ver" ]; then echo "[tag] version not found in pyproject.toml"; exit 1; fi; \
	if git rev-parse -q --verify "refs/tags/v$$ver" >/dev/null; then \
	  echo "[tag] tag v$$ver already exists"; \
	else \
	  git tag -a "v$$ver" -m "release v$$ver"; \
	  echo "[tag] created tag v$$ver"; \
	fi

.PHONY: tag-push
tag-push:
	@git push --tags

# -----------------------
# Release helpers
# -----------------------
.PHONY: tag-all tag-py tag-npm tag-rs

# Create all three tags for a version (requires versions already bumped)
tag-all:
	@set -e; \
	if [ -z "$(VER)" ]; then echo "Usage: make tag-all VER=X.Y.Z"; exit 1; fi; \
	python scripts/release_all.py $(VER) --push

# Create a single tag
tag-py:
	@set -e; \
	if [ -z "$(VER)" ]; then echo "Usage: make tag-py VER=X.Y.Z"; exit 1; fi; \
	python scripts/release.py py $(VER) --push

tag-npm:
	@set -e; \
	if [ -z "$(VER)" ]; then echo "Usage: make tag-npm VER=X.Y.Z"; exit 1; fi; \
	python scripts/release.py npm $(VER) --push

tag-rs:
	@set -e; \
	if [ -z "$(VER)" ]; then echo "Usage: make tag-rs VER=X.Y.Z"; exit 1; fi; \
	python scripts/release.py rs $(VER) --push

.PHONY: smoke
smoke:
	$(PYTHON) scripts/smoke_protos.py

# Ensure a repo-local virtualenv exists; error if it cannot be created.
.PHONY: venv
venv:
	@set -e; \
	if [ -x $(VENV)/bin/python ]; then \
	  echo "[make] venv exists"; \
	else \
	  echo "[make] creating venv..."; \
	  if command -v python3 >/dev/null 2>&1 && python3 -c "import ensurepip" >/dev/null 2>&1; then \
	    python3 -m venv $(VENV); \
	  elif command -v virtualenv >/dev/null 2>&1; then \
	    virtualenv -p $$(command -v python3 || echo python3) $(VENV); \
	  elif [ -x "$$HOME/3124/bin/virtualenv" ]; then \
	    "$$HOME/3124/bin/virtualenv" -p "$$HOME/3124/bin/python" $(VENV); \
	  elif [ -x "$$HOME/3124/bin/python" ]; then \
	    "$$HOME/3124/bin/python" -m venv $(VENV); \
	  else \
	    echo "[make] Error: cannot create venv (install python3-venv or virtualenv)"; exit 1; \
	  fi; \
	fi

.PHONY: dev-deps
# Reinstalls only when pyproject.toml changes, one process at a time, so test
# targets can run together. Installs what the test targets need, as CI does. Delete $(DEV_DEPS_STAMP) to force a reinstall.
DEV_DEPS_STAMP := $(VENV)/.dev-deps-stamp
DEPS_LOCK := $(shell command -v flock >/dev/null 2>&1 && echo flock $(VENV)/.deps-lock)

dev-deps: venv
	@$(DEPS_LOCK) sh -ec ' \
	if [ -f $(DEV_DEPS_STAMP) ] && [ ! pyproject.toml -nt $(DEV_DEPS_STAMP) ] \
	    && $(PYTHON) -m pip show -q sw4rm-sdk 2>/dev/null; then \
	  echo "[make] Python dependencies are up to date"; \
	else \
	  $(PYTHON) -m pip install -e ".[dev,test]" pyyaml pyflakes \
	    -r sdks/py_sdk/reference-services/requirements.txt; \
	  touch $(DEV_DEPS_STAMP); \
	fi'

# Documentation targets
.PHONY: docs-serve docs-build docs-deps
docs-deps: venv
	$(DEPS_LOCK) $(PIP) install -e ".[docs]"

docs-build: docs-deps protos
	$(PYTHON) -m mkdocs build

docs-serve: docs-deps protos
	$(PYTHON) -m mkdocs serve --dev-addr=0.0.0.0:8010

# Documentation linting
.PHONY: docs-lint docs-fix-spacing install-git-hooks
docs-lint:
	$(PYTHON) scripts/check_docs_style.py

docs-fix-spacing:
	$(PYTHON) scripts/fix_docs_style.py

install-git-hooks:
	bash scripts/install_git_hooks.sh

.PHONY: yarli-recursive-guard yarli-invariants yarli-preflight
yarli-recursive-guard:
	$(PYTHON) scripts/check_recursive_dispatch_guard.py --prompt PROMPT.md --plan IMPLEMENTATION_PLAN.md

yarli-invariants:
	$(PYTHON) scripts/check_yarli_invariants.py --config yarli.toml

yarli-preflight: yarli-recursive-guard yarli-invariants

# Add dev-deps as an implicit prerequisite for common tasks
protos: dev-deps
smoke: dev-deps

.PHONY: clean
clean:
	rm -rf dist build site sdks/py_sdk/sw4rm_sdk.egg-info

# -----------------------
# Swarm Core Orchestration
# -----------------------

# -----------------------
# Unified Testing
# -----------------------
.PHONY: test test-python test-repo test-rust test-rust-services test-js test-elixir test-lisp demo-examples

# Interpreter the JS, Rust and Elixir suites use for cross-SDK wire tests.
export SW4RM_TEST_PYTHON ?= $(CURDIR)/$(PYTHON)

# Runs an SDK test command against an ephemeral canonical RPC fixture server.
WITH_WIRE_SERVER = $(PYTHON) tests/sdk_parity/with_wire_server.py --

test: test-python test-repo test-rust test-rust-services test-js test-elixir test-lisp

test-python: dev-deps protos
	@echo "[python] Running unit tests..."
	@$(PYTHON) -m pytest -q sdks/py_sdk/tests

# Repository-level suites. Some drive the JS, Rust and Lisp toolchains.
test-repo: dev-deps protos
	@echo "[repo] Running repository-level and gateway tests..."
	@$(PYTHON) -m pytest -q tests a2a_gateway

test-rust: dev-deps protos
	@set -e; \
	if command -v protoc >/dev/null 2>&1; then \
	  echo "[rust] Running cargo tests..."; \
	  (cd sdks/rust_sdk && PROTO_DIR=$(CURDIR)/protos cargo test --all --locked --color=always); \
	  echo "[rust] Exchanging every canonical RPC with Python..."; \
	  (cd sdks/rust_sdk && cargo test --locked --test wire_contract --color=always -- --include-ignored); \
	  echo "[rust] Running cargo tests with the llm feature..."; \
	  (cd sdks/rust_sdk && PROTO_DIR=$(CURDIR)/protos cargo test --features llm --locked --color=always); \
	else \
	  echo "[rust] protoc not found. Install protobuf-compiler to run Rust tests."; \
	  exit 2; \
	fi

test-rust-services:
	@echo "[rust] Running reference-services tests..."
	@cd sdks/rust_sdk/reference-services && cargo test --locked --color=always

test-js: dev-deps protos
	@set -e; \
	if command -v node >/dev/null 2>&1; then \
	  echo "[js] Running JS tests..."; \
	  cd sdks/js_sdk; \
	  if [ ! -d node_modules ]; then \
	    if [ -n "$$NO_NPM_INSTALL" ]; then \
	      echo "[js] node_modules missing and NO_NPM_INSTALL set; skipping npm ci"; \
	    else \
	      npm ci; \
	    fi; \
	  fi; \
	  if [ ! -d reference-services/node_modules ] && [ -z "$$NO_NPM_INSTALL" ]; then \
	    npm ci --prefix reference-services; \
	  fi; \
    npm run build; \
    npm test --silent -- --run; \
	else \
	  echo "[js] Node.js not found. Install Node >= 20 to run JS tests."; \
	  exit 3; \
	fi

test-elixir: dev-deps protos
	@set -e; \
	if ! command -v mix >/dev/null 2>&1; then \
	  echo "[elixir] mix not found. Install Elixir >= 1.16 to run Elixir tests."; \
	  exit 6; \
	fi; \
	echo "[elixir] Running Elixir tests..."; \
	(cd sdks/ex_sdk && mix deps.get && mix compile --warnings-as-errors); \
	SW4RM_RUN_REFERENCE_INTEGRATION=1 $(WITH_WIRE_SERVER) sh -c 'cd sdks/ex_sdk && mix test'

test-lisp: dev-deps protos
	@set -e; \
	SBCL_BIN="$${SBCL_BIN:-$$(command -v sbcl 2>/dev/null || true)}"; \
	if [ -z "$$SBCL_BIN" ] && [ -x /usr/bin/sbcl ]; then \
	  SBCL_BIN=/usr/bin/sbcl; \
	  echo "[lisp] sbcl not found in PATH; using fallback $$SBCL_BIN"; \
	fi; \
	if [ -n "$$SBCL_BIN" ]; then \
	  if [ ! -f "$$HOME/quicklisp/setup.lisp" ]; then \
	    echo "[lisp] Quicklisp not found at $$HOME/quicklisp/setup.lisp. Install Quicklisp to run Lisp tests."; \
	    exit 4; \
	  fi; \
	  set -- "$$SBCL_BIN" --non-interactive --load "$$HOME/quicklisp/setup.lisp"; \
	elif command -v ros >/dev/null 2>&1; then \
	  set -- ros run --non-interactive --eval '(sb-ext:disable-debugger)'; \
	else \
	  echo "[lisp] SBCL not found. Install SBCL or Roswell, or set SBCL_BIN=/path/to/sbcl."; \
	  exit 5; \
	fi; \
	echo "[lisp] Running Common Lisp tests with $$1..."; \
	$(WITH_WIRE_SERVER) "$$@" \
	  --eval '(push (truename "$(CURDIR)/sdks/cl_sdk/") asdf:*central-registry*)' \
	  --eval '(ql:quickload :sw4rm-sdk :silent t)' \
	  --eval '(ql:quickload :fiveam :silent t)' \
	  --eval '(asdf:test-system :sw4rm-sdk)' </dev/null

# Run JS ACK demo examples that exercise Router + ACK flow
demo-examples:
	@set -e; \
	if ! command -v node >/dev/null 2>&1; then \
	  echo "[demo] Node.js not found. Install Node >= 20 to run examples."; \
	  exit 3; \
	fi; \
	if [ ! -d sdks/js_sdk/node_modules ]; then \
	  if [ -n "$$NO_NPM_INSTALL" ]; then \
	    echo "[demo] sdks/js_sdk/node_modules missing and NO_NPM_INSTALL set; aborting."; \
	    exit 4; \
	  else \
	    echo "[demo] Installing JS SDK deps..."; \
	    (cd sdks/js_sdk && npm ci); \
	  fi; \
	fi; \
	echo "[demo] Running ACK demo via examples/sdk-usage/run_all.sh"; \
	bash examples/sdk-usage/run_all.sh ack-demo
