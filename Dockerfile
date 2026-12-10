# syntax=docker/dockerfile:1

FROM debian:bookworm-slim AS build
ARG TARGETARCH
RUN apt-get update \
 && apt-get install -y --no-install-recommends gcc libc6-dev make \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY src/ ./src/
COPY Makefile ./
RUN make clean && make all

FROM debian:bookworm-slim AS runtime
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --system --uid 10001 --create-home --home-dir /home/tn tn
WORKDIR /app
COPY --from=build /src/bin/tn_main /app/bin/tn_main
COPY --from=build /src/bin/tn_packer /app/bin/tn_packer
COPY diag/ /app/diag/
RUN mkdir -p /var/lib/tn-diag/archive /var/lib/tn-diag/packers /var/lib/tn-diag/release \
 && chown -R tn:tn /app /var/lib/tn-diag \
 && chmod 0755 /app/bin/tn_main /app/bin/tn_packer
USER tn
ENV TN_HOST=127.0.0.1 \
    TN_PORT=21101 \
    TN_STATE_DIR=/var/lib/tn-diag \
    DIAG_API_HOST=0.0.0.0 \
    DIAG_API_PORT=18080 \
    DIAG_MAIN_BIN=/app/bin/tn_main \
    DIAG_PACKER_BIN=/app/bin/tn_packer
EXPOSE 18080
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
  CMD python3 -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:18080/health', timeout=2).status==200 else 1)"
ENTRYPOINT ["python3", "/app/diag/server.py"]
