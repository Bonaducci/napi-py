test: lint unit-test acceptance-test
all: clean test build

PDM = pdm

clean:
	@echo "---- Doing cleanup ----"
	@rm -rf .mypy_cache .pytest_cache dist

configure:
	@echo "---- Syncing the Python 3.13 project, OCR, translation, and ASR dependencies ----"
	@$(PDM) sync --dev -G ocr -G stable-ts -G stable-ts-fw -G whisperx
	@$(PDM) run python -m napi.configure_alass
	@$(PDM) run python -m napi.configure_whisperx_gpu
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
