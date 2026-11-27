# syntax=docker/dockerfile:1
FROM python:3.12-slim-trixie AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.21 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12-slim-trixie
LABEL org.opencontainers.image.source="https://github.com/kcarterlabs/bargain-goblin" \
      org.opencontainers.image.description="Self-hosted hardware price monitor with ntfy alerts"
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin goblin
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 BARGAIN_GOBLIN_CONFIG=/config/config.yaml
USER 10001:10001
EXPOSE 9108
ENTRYPOINT ["bargain-goblin"]
CMD ["serve"]
