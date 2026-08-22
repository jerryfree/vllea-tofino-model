.PHONY: test test-endpoint check-syntax

test: check-syntax test-endpoint

test-endpoint:
	PYTHONPYCACHEPREFIX=.cache/pycache python3 -m unittest discover \
		-s runtime/endpoint -p 'test_*.py' -v

check-syntax:
	PYTHONPYCACHEPREFIX=.cache/pycache python3 -m py_compile \
		scripts/*.py runtime/endpoint/*.py runtime/test.py
	@for script in scripts/*.sh rdma_verbs/*.sh; do bash -n "$$script"; done
