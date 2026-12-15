# SPDX-License-Identifier: AGPL-3.0-or-later
# Build context: the recommender/ directory.
#   docker build -t jvm-vpa-recommender:dev recommender/

# ---- build stage: resolve and install everything into a self-contained venv ----
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS build
ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
WORKDIR /src
COPY pyproject.toml ./
COPY src ./src
RUN /opt/venv/bin/pip install .

# ---- runtime stage: only the venv, no build tooling, no source tree ----
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
RUN groupadd --system --gid 10001 recommender \
 && useradd --system --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin recommender
COPY --from=build /opt/venv /opt/venv
USER 10001:10001
EXPOSE 9102
ENTRYPOINT ["jvm-vpa-recommender"]
