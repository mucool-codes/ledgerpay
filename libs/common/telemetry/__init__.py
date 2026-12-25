"""Metrics (Prometheus) and traces (OpenTelemetry) for every service.

``metrics``   every metric the project exposes, in one list, plus the /metrics server
``tracing``   set-up, and helpers to stop a trace at a process boundary and resume it later
``http``      ASGI middleware for requests coming in, an httpx client for requests going out
``db``        one span per SQL statement
``samplers``  background loops that measure things nobody "does": lag and backlog
"""
