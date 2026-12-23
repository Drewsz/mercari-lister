# For a later move to a server; not used on the Mac. See docs/running.md.
FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
WORKDIR /app
ENV PLAYWRIGHT_BROWSERS_PATH=/browsers PATH=/app/.venv/bin:/usr/local/bin:/usr/bin:/bin
# Named files only: the config, the data and the keys can never end up in an image.
COPY pyproject.toml uv.lock ./
COPY contracts contracts
COPY src src
COPY packs packs
RUN uv sync --frozen --no-dev --no-editable && playwright install --with-deps chromium
RUN useradd --create-home --home-dir /state app
USER app
ENV HOME=/state DEALFINDER_CONFIG=/state/config.local.toml
VOLUME /state
CMD ["python", "-m", "dealfinder"]
