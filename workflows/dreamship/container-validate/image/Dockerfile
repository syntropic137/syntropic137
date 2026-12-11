# Deployment-local workspace image: the pinned default toolchain image plus the
# AweHelm build-service client (`bs`). bs is private, deployment-specific and
# AweHelm's, so it does not belong in the generic agentic-workspace images
# (design gap G5). Build with a `bs` binary for the image's architecture in the
# context, push to a registry, and point SYN_WORKSPACE_DOCKER_IMAGE at the
# resulting DIGEST (tags are refused).
#
#   docker build --build-arg BASE=<PINNED toolchain ref> -t <registry>/toolchain-bs:local <ctx>
ARG BASE
FROM ${BASE}
USER root
COPY --chmod=0755 bs /usr/local/bin/bs
USER agent
