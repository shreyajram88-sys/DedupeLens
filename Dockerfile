FROM python:3.13-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
# Reads the text in scanned PDFs. Poppler draws the pages and Tesseract reads them.
RUN apt-get update \
    && apt-get install -y --no-install-recommends poppler-utils tesseract-ocr \
    && rm -rf /var/lib/apt/lists/*
# Several pages are read at once, so each one should use a single processor core.
ENV OMP_THREAD_LIMIT=1
COPY pyproject.toml README.md ./
COPY src ./src

# docker build --target test .
# Runs the whole test suite on Linux. A failing test fails the build.
FROM base AS test
RUN --mount=type=cache,target=/root/.cache/pip pip install -e ".[dev]"
COPY scripts ./scripts
COPY tests ./tests
RUN useradd --uid 1000 --create-home app
USER app
RUN pytest -q -p no:cacheprovider

FROM base AS app
RUN --mount=type=cache,target=/root/.cache/pip pip install .
# An ordinary user, so a bug in the app cannot act as root.
RUN useradd --uid 1000 --create-home app \
    && install -d -o app -g app /data
USER app
ENV DEDUPELENS_HOME=/data
EXPOSE 8400
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8400/')"]
# 0.0.0.0 is needed for Docker to reach the app inside the container. The compose
# files publish the port on 127.0.0.1 only, so it stays private to this computer.
ENTRYPOINT ["dedupelens", "web", "--no-browser", "--host", "0.0.0.0"]
CMD ["--demo"]
