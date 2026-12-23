FROM python:3.12-slim
ARG BACKEND=core
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 XDG_DATA_HOME=/data
WORKDIR /app
COPY pyproject.toml LICENSE README.md ./
COPY src ./src
COPY examples/demo_synthetic.py ./examples/
RUN set -eu; \
    case "$BACKEND" in \
      core) extras=yaml ;; \
      cpu) extras=vision,mqtt,yaml ;; \
      cuda) extras=cuda,mqtt,yaml ;; \
      *) exit 2 ;; \
    esac; \
    apt-get update; \
    apt-get install -y --no-install-recommends iproute2 iputils-ping libglib2.0-0 libgl1; \
    if [ "$BACKEND" != core ]; then apt-get install -y --no-install-recommends build-essential; fi; \
    python -m pip install --no-cache-dir ".[${extras}]"; \
    rm -rf /var/lib/apt/lists/*; \
    useradd --create-home --uid 10001 loop; \
    install -d -m 0700 -o loop -g loop /data /data/local-identity-loop
USER loop
VOLUME ["/data"]
ENTRYPOINT ["local-identity-loop"]
CMD ["providers"]
