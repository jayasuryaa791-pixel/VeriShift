# CI (GitHub Actions)

Workflow: `.github/workflows/ci.yml`. This file says what a green run does and does not tell you.

## What runs on every push to `main` / `feature/**` and on every pull request

Job `tests` (Ubuntu 24.04, Python 3.12, about 1 to 3 minutes expected; not yet measured on GitHub):

1. Installs `backend/requirements.txt` as it is (no extra pins).
2. Installs `gnucobol3 gcc libc6-dev` from Ubuntu 24.04, the same three packages as the COBOL image (`gcc` only *recommends* `libc6-dev`, and the step uses `--no-install-recommends`), and fails unless the first line of `cobc --version` starts with `(GnuCOBOL)` or `cobc (GnuCOBOL)` and reports `3.1.2` followed by zero or more further dot-separated numeric components, for example `3.1.2`, `3.1.2.0` or `3.1.2.0.1` (any other prefix is rejected, and the version is matched on a component boundary, so `3.1.20` and `3.1.1.0` are rejected). The output is captured before it is tested, so there is no `| head | grep` pipeline that could die of SIGPIPE under `bash -eo pipefail`.
3. Repository hygiene, scoped to the files Member 1 owns and to shared build files: literal `\n` instead of line breaks, Makefile BOM/CRLF, `make -n` on the targets (catches lost recipe tabs), and `docker compose config -q` (validates `docker-compose.yml`, builds nothing).
4. `python sandbox/scripts/export_contracts.py --check`: `docs/contracts/*.schema.json` and the `verdict_*.json` fixtures must equal what the Pydantic models produce.
5. `python -m pytest -q -rs -m "not integration"`: unit tests, contract tests, backend tests, and the **native** tests against a real `cobc` (no container isolation). Test state goes to the runner's temp directory, not into the checkout.
6. `git status --porcelain` must be empty: a test run must not modify tracked files or leave new, non-ignored files in the checkout. Ignored caches and databases (`.pytest_cache`, `__pycache__`, `*.db`) do not count.

Every checkout uses `persist-credentials: false` (the workflow never pushes or runs authenticated git commands). Concurrency: ordinary push and pull-request runs cancel a superseded run on the same ref; manual (`workflow_dispatch`) runs use a separate group and are never cancelled by a push.

## What it does NOT cover

- **Docker integration tests do not run in the default job.** GitHub runners have a Docker daemon, so the tests would not skip; they need the two runner images, which the default job does not build. It therefore deselects them with `-m "not integration"`. A manual job exists: start the workflow by hand with `docker_integration` ticked. It builds both images with `sandbox/scripts/build_images.py` (digest-pinned bases from `sandbox/images.lock.json`) and then runs `pytest sandbox/tests/integration`. The test fixture builds the images with the same commands (`build_images.build_commands`), so the tests run against the digest-pinned images, not floating-tag builds. The second build is served from the layer cache. That job has **not been run on GitHub**; treat its first run as a trial.
- **Manual runs need the workflow on the default branch.** `workflow_dispatch` can only be launched for a workflow file that exists on the default branch (`main`). Until `ci.yml` is merged there, the manual Docker job cannot be started from a feature branch. (Stated from GitHub's documented behaviour; not tested for this repository.)
- **Container isolation is not proven by CI.** Memory, CPU, pid, no-network, read-only filesystem and non-root limits are only exercised by the Docker integration tests.
- **Windows and macOS.** Only Ubuntu is tested. The native tests are POSIX-only.
- **Image reproducibility.** The base images are digest-pinned, but apt packages inside the COBOL image are not fully pinned; only the `cobc` version is checked.
- **No linting or formatting.** The repository has no linter configuration and none was added.
- **No frontend job.** `frontend/` is not built or tested.
- **No evidence about translation quality.** Nothing here runs a model. A green run says the verification engine's own tests pass, not that any translation is correct.
- **The numeric runtime** (`verishift_num`) is a stub on this branch, so it is not tested.
- The workflow itself was written without being run on GitHub: the YAML parses, and each command was run locally where the tools exist (not `docker compose`, and not the native tests, because the machine used had neither Docker nor `cobc`).
