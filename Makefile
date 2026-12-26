test: lint unit-test acceptance-test
all: clean test build

PDM = pdm

clean:
	@echo "---- Doing cleanup ----"
	@rm -rf .mypy_cache .pytest_cache dist

configure:
	@echo "---- Syncing project, development, CPU OCR, and translation dependencies ----"
	@$(PDM) sync --dev -G ocr
	@$(PDM) run python -m napi.configure_gpu_ocr

install: configure

lint:
	@echo "---- Running type check and linter ---- "
	@$(PDM) run mypy napi
	@$(PDM) run black --check napi

unit-test:
	@echo "---- Running unit tests ---- "
	@$(PDM) run pytest -ra -vv test/unit

acceptance-test:
	@echo "---- Running acceptance tests ---- "
	@$(PDM) run pytest -ra -vv test/acceptance

build:
	@echo "---- Build distributable ---- "
	@$(PDM) build

.PHONY: all configure config test build clean setup install lint ut at
