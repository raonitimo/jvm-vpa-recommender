# SPDX-License-Identifier: AGPL-3.0-or-later
# Build context: the recommender/ directory.
#   docker build -t jvm-vpa-recommender:dev recommender/

# ---- build stage: resolve and install everything into a self-contained venv ----
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS build
ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
WORKDIR /src
COPY pyproject.toml ./
COPY src ./src
RUN /opt/venv/bin/pip install .

# ---- runtime stage: only the venv, no build tooling, no source tree ----
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
RUN groupadd --system --gid 10001 recommender \
 && useradd --system --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin recommender
COPY --from=build /opt/venv /opt/venv
USER 10001:10001
EXPOSE 9102
ENTRYPOINT ["jvm-vpa-recommender"]
