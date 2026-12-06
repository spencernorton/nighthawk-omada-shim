FROM python:3.13-slim

ARG VERSION=0.12.5
ARG REVISION=unknown

LABEL org.opencontainers.image.title="Nighthawk Omada Shim" \
      org.opencontainers.image.description="Connect Netgear Nighthawk RS700/RS700S access points (stock SOAP or custom RS700S firmware) to a TP-Link Omada controller over ECSP" \
      org.opencontainers.image.source="https://github.com/spencernorton/nighthawk-omada-shim" \
      org.opencontainers.image.url="https://norvitech.com/nighthawk-omada-shim/" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}"

RUN apt-get update && apt-get install -y --no-install-recommends openssh-client \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
COPY agent.py ./

RUN pip install --no-cache-dir .

ENV OMADA_STATE_FILE=/state/agent-state.json
VOLUME ["/state"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD ["python", "-m", "open_omada_device_agent", "--healthcheck"]

ENTRYPOINT ["python", "-m", "open_omada_device_agent"]
