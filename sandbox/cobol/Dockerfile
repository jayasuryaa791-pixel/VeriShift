# GnuCOBOL reference image.
# STATUS: Built and smoke-tested locally with Docker Desktop.
# The base image is digest-pinned; apt package versions are not fully pinned.
#  * BASE is passed by scripts/build_images.py from images.lock.json (a digest, not a floating tag).
#    The default below is a floating tag, used only for ad-hoc `docker build` without the script.
#  * The build FAILS unless cobc reports exactly the expected GnuCOBOL version, so a silent apt change of
#    the compiler cannot produce a reference image that differs from the one the native tests ran against
#    (Ubuntu 24.04, gnucobol3 3.1.2-5.1ubuntu1, cobc 3.1.2.0).
ARG BASE=ubuntu:24.04
FROM ${BASE}
ARG EXPECT_COBC=3.1.2

RUN apt-get update \
 && apt-get install -y --no-install-recommends gnucobol3 gcc libc6-dev \
 && rm -rf /var/lib/apt/lists/* \
 && (cobc --version | head -n1 | tee /dev/stderr | grep -F "(GnuCOBOL) ${EXPECT_COBC}") \
 && (id ubuntu >/dev/null 2>&1 && userdel -r ubuntu || true) \
 && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin verishift \
 && mkdir -p /work && chown 10001:10001 /work

WORKDIR /work
USER 10001:10001
# No ENTRYPOINT: the runner passes the command (cobc ... or /work/bin/prog).
