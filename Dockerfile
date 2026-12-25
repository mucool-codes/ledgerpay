# One image for every Ledgerpay service; each compose service picks its own command.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml ./
COPY libs ./libs
COPY services ./services
COPY scripts ./scripts
RUN pip install --no-cache-dir .
COPY alembic.ini ./
COPY migrations ./migrations
RUN useradd --system --uid 10001 ledgerpay
USER ledgerpay
