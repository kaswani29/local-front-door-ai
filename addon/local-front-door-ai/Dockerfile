FROM python:3.12-slim AS builder
WORKDIR /build
ENV PATH="/opt/venv/bin:${PATH}"
COPY . .
# Supervisor supplies only the add-on directory. Repository-root builds use
# the local checkout directly, including unpublished changes.
RUN if [ ! -f pyproject.toml ]; then \
        python3 fetch_source.py && \
        mkdir -p addon/local-front-door-ai && cp run.sh addon/local-front-door-ai/; \
    fi && \
    python3 -m venv /opt/venv && pip install --no-cache-dir .

FROM python:3.12-slim
ENV PATH="/opt/venv/bin:${PATH}" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /build/addon/local-front-door-ai/run.sh /usr/local/bin/run.sh
RUN chmod 0755 /usr/local/bin/run.sh && \
    useradd --uid 10001 --create-home loop && \
    install -d -m 0700 -o loop -g loop /data /data/local-identity-loop
USER 10001
EXPOSE 8765
ENTRYPOINT ["/usr/local/bin/run.sh"]
