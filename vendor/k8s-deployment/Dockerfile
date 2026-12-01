FROM denoland/deno:2.3.3

WORKDIR /app

# Copy dependency manifest and cache dependencies
COPY deno.json ./
RUN deno install

# Copy server source
COPY index.ts ./

# Build identity (spec 001 T-108): ship-mcp.sh passes the git SHA so the
# running container can prove which build it serves (GET /healthz).
ARG GIT_SHA=dev
ENV BUILD_SHA=$GIT_SHA

# Run as non-root
USER deno

EXPOSE 8000

CMD ["deno", "run", "--allow-net", "--allow-env", "--allow-read", "index.ts"]
