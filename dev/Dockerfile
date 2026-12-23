# potato-dev only (dev/run-dev.sh builds it): the normal image plus pytest and Playwright with
# headless Chromium and WebKit, to run the tests and check pages from inside it. The published
# image is the plain Dockerfile in the repository root, without any of this.
ARG BASE=potato:dev-base
FROM ${BASE}

ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
COPY requirements-dev.txt dev/requirements-pages.txt /tmp/req/
RUN pip install --no-cache-dir "$(grep '^pytest==' /tmp/req/requirements-dev.txt)" -r /tmp/req/requirements-pages.txt \
 && playwright install --with-deps --only-shell chromium webkit \
 && chmod -R a+rX /opt/playwright \
 && rm -rf /var/lib/apt/lists/* /tmp/req
