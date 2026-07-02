.PHONY: test fixture-test local-test

# Unit tests — no network, no credentials needed.
test:
	python -m pytest tests/ -q

# Full pipeline against saved fixtures; prints the would-be emails.
fixture-test:
	python main.py --fixture fixtures/notices.xml --fixture fixtures/companies.xml --dry-run

# THE real-world test (needs .env filled in; run on your laptop):
#   1. login smoke test   2. live fetch, printing parsed records
#   3. full pipeline, printing the would-be email, saving nothing
# This is the moment the # ASSUMPTION: markers in fetch.py get validated.
local-test:
	python erp_session.py --check-login
	python fetch.py --live
	python main.py --dry-run
