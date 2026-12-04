PYTHON ?= python3

.PHONY: test-media
test-media:
	PATH="$(CURDIR)/.tools/bin:$$PATH" PYTHONPATH="$(CURDIR)/src" $(PYTHON) test/test_native.py
