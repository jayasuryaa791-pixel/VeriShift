# Candidate Python image (no compiler). The harness is bind-mounted read-only at run time
# (see sandbox/runner/run_case.py), so there is a single source of truth for verishift_io / verishift_run.
# STATUS: Built and smoke-tested locally with Docker Desktop.
# BASE is passed by scripts/build_images.py from images.lock.json (a digest). The default is a floating tag.
ARG BASE=python:3.12-slim
FROM ${BASE}
ARG EXPECT_PY=3.12

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN python -c "import sys; assert '%d.%d' % sys.version_info[:2] == '${EXPECT_PY}', sys.version" \
 && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin verishift \
 && mkdir -p /work && chown 10001:10001 /work

WORKDIR /work
USER 10001:10001
