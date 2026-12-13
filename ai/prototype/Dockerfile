FROM node:22.22.2-alpine3.22@sha256:b77017c37f430e4466ff497058948a2f16e8b59779600d53711eeb7b999b0f4e
WORKDIR /prototype
COPY ai/prototype/package.json ai/prototype/package-lock.json ./
RUN --mount=type=tmpfs,target=/root/.npm npm ci --omit=dev --ignore-scripts
COPY ai/prototype/*.js ./
COPY ai/prototype/test/ ./test/
ARG SCHEMII_SOURCE_COMMIT=unknown
LABEL org.opencontainers.image.revision=$SCHEMII_SOURCE_COMMIT
ENV npm_config_cache=/tmp/npm-cache
USER node
CMD ["npm", "test"]
