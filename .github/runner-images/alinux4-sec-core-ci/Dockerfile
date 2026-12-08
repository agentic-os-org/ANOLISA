# Build for the x64 runners that run the sec-core RPM, raw, and source jobs.
# docker build --pull --no-cache --platform linux/amd64 -t alinux4-sec-core-ci:local \
#   .github/runner-images/alinux4-sec-core-ci

ARG BASE_IMAGE=alibaba-cloud-linux-4-registry.cn-hangzhou.cr.aliyuncs.com/alinux4/alinux4@sha256:e3fd398154003b60e9a1649ae6a2f209dc0466bae971ba21afcc4e5c5cb5dff8
FROM ${BASE_IMAGE}

USER root

# The V2 RPM spec requires distro RPMs for both cargo and rust at this version.
ARG RUST_TOOLCHAIN=1.93.1

COPY setup.sh /tmp/sec-core-ci-setup.sh
RUN sh /tmp/sec-core-ci-setup.sh && rm /tmp/sec-core-ci-setup.sh
