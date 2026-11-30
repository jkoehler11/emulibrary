PYTHON ?= python3
export PYTHONPATH := .

.PHONY: test serve check

test:
	$(PYTHON) -m unittest discover -v

serve:
	$(PYTHON) -m emuledger serve

check:
	$(PYTHON) -m compileall -q emuledger
	$(PYTHON) -m unittest tests.test_catalog -v
