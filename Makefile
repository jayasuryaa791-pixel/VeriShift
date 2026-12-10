.PHONY: backend frontend test images verify-sample cleanup

PY ?= python

backend:
	cd backend && uvicorn app.main:app --reload

frontend:
	cd frontend && npm run dev

test:
	$(PY) -m pytest -q

images:
	$(PY) sandbox/scripts/build_images.py

verify-sample:
	$(PY) sandbox/runner/verify_sample.py --workdir runs/verify-sample --repeat 3

cleanup:
	$(PY) sandbox/runner/run_case.py cleanup
