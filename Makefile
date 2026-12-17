PYTHON ?= python3
export PYTHONPATH := .

.PHONY: test check

test:
	$(PYTHON) -m unittest discover -v

check:
	$(PYTHON) -m compileall -q emulibrary
	$(PYTHON) -m unittest tests.test_catalog -v
