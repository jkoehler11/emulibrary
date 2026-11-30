PYTHON ?= python3
export PYTHONPATH := .

.PHONY: test serve check

test:
	$(PYTHON) -m unittest discover -v

serve:
	$(PYTHON) -m emulibrary serve

check:
	$(PYTHON) -m compileall -q emulibrary
	$(PYTHON) -m unittest tests.test_catalog -v
