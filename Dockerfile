# syntax=docker/dockerfile:1
# The tool and its locked dependencies; the source code stays in the build stage.

FROM python:3.15-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /bin/uv
ENV UV_PYTHON_DOWNLOADS=0 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
WORKDIR /app
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-install-project --no-dev --no-editable
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

FROM python:3.15-slim
RUN useradd --system --uid 1000 --user-group --home-dir /data --no-create-home app \
    && mkdir /data /config \
    && chown app:app /data
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH \
    IMMICH_ICLOUD_SYNC_CONFIG=/config/config.toml \
    PYTHONUNBUFFERED=1
USER app
WORKDIR /data
VOLUME /data
EXPOSE 8787
ENTRYPOINT ["immich-icloud-sync"]
CMD ["daemon"]
