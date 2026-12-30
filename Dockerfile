# syntax=docker/dockerfile:1
# Builds the binary for the platform it runs on, and the image around it. Releases take the
# binaries from the `bin` stage and package them with Dockerfile.release.
FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979 AS build
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates clang curl git libc6-dev lld \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY package.blood package.lock ./
COPY hack ./hack
RUN hack/install-blood.sh /opt/blood
ENV PATH=/opt/blood:$PATH
COPY . .
ARG VERSION=dev
ARG COMMIT=unknown
ARG DATE=unknown
RUN --mount=type=cache,target=/root/.cache/blood \
    VERSION=$VERSION COMMIT=$COMMIT DATE=$DATE hack/build.sh /out/urlchecker

FROM scratch AS bin
COPY --from=build /out/urlchecker /urlchecker

FROM gcr.io/distroless/base-debian13:nonroot@sha256:90ec1ffea069bc956aefca8e868eaf22db7126950e25fc63913c07a5c518ec75
COPY --from=build /out/urlchecker /usr/local/bin/urlchecker
USER 65532:65532
EXPOSE 9090
ENTRYPOINT ["/usr/local/bin/urlchecker"]
