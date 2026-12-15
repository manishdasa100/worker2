# Executor image: one per slot, run under runsc with --network=none (ADR-0001).
# Holds nsjail, the toolchains and the executor; no secrets.
#
#   docker build -t codinglemons-executor .      # local: the Seam A harness does this
#   deploy/push-image.sh                          # production: built off the VM, pushed to OCIR
#
# Pinned: nsjail by commit; Go, Node and Rust by exact version and sha256; the rest
# (Python 3.12, GCC 13, Java 21, tini, the libraries) by the base stage's Ubuntu image
# digest and archive snapshot. A rebuild of a commit gets the same toolchains.

# Every stage starts here. apt installs from Ubuntu's archive as it was at UBUNTU_SNAPSHOT,
# and from nowhere else: the snapshot server is apt's only source. (apt's own
# APT::Snapshot also fetches indexes from the live mirrors, so a build would hang on them too.)
# To take Ubuntu's updates, move the digest and the snapshot on purpose, and run the test
# suites. If the snapshot service is down, a build fails at apt-get update: Error-Mode "any"
# fails it on any index it can't fetch, where apt would otherwise go on with the rest.
# Layers already in Docker's build cache don't reach the service, so only a build without
# them needs it.
# The image has no CA certificates to check the snapshot server's TLS. apt doesn't rely on
# TLS: it checks every index and package against the archive's signing key, in the image.
FROM ubuntu:24.04@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391 AS base
ARG UBUNTU_SNAPSHOT=20261209T000000Z
# The grep fails the build on any source left on a live mirror, such as a new base image's.
RUN sed -i "s|^URIs: .*|URIs: https://snapshot.ubuntu.com/ubuntu/$UBUNTU_SNAPSHOT/|" /etc/apt/sources.list.d/ubuntu.sources \
 && ! grep -rhs '^URIs:\|^deb' /etc/apt/sources.list /etc/apt/sources.list.d | grep -v "snapshot.ubuntu.com/ubuntu/$UBUNTU_SNAPSHOT/" \
 && printf '%s\n' 'APT::Update::Error-Mode "any";' 'Acquire::https::snapshot.ubuntu.com::Verify-Peer "false";' \
        > /etc/apt/apt.conf.d/50snapshot

FROM base AS nsjail
# nsjail tag 3.6
ARG NSJAIL_COMMIT=f78475530b46d0186111a9096b30725f816b55fe
RUN apt-get update && apt-get install -y --no-install-recommends \
        autoconf bison ca-certificates flex g++ gcc git libnl-route-3-dev \
        libprotobuf-dev libtool make pkg-config protobuf-compiler \
 && git clone https://github.com/google/nsjail.git /nsjail \
 && git -C /nsjail checkout "$NSJAIL_COMMIT" \
 && git -C /nsjail submodule update --init \
 && make -C /nsjail -j2

FROM base AS go
# Go 1.24, the official release, checked against go.dev's published sha256. The
# standard library is compiled once here (CGO off, so every binary links static)
# into its own cache, with an importcfg naming each package's archive: jobs
# compile and link against it read-only and never share a writable build cache.
ARG GO_VERSION=1.24.13
ARG GO_SHA256=1fc94b57134d51669c72173ad5d49fd62afb0f1db9bf3f798fd98ee423f8d730
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl \
 && curl -fsSL -o /go.tgz "https://go.dev/dl/go${GO_VERSION}.linux-amd64.tar.gz" \
 && echo "${GO_SHA256}  /go.tgz" | sha256sum -c - \
 && tar -C /usr/local -xzf /go.tgz \
 && mkdir -p /opt/go-std \
 && env -i PATH=/usr/local/go/bin:/usr/bin:/bin HOME=/tmp GOCACHE=/opt/go-std/cache \
        GOTOOLCHAIN=local CGO_ENABLED=0 GOFLAGS=-trimpath \
        go list -export -f '{{if .Export}}packagefile {{.ImportPath}}={{.Export}}{{end}}' std \
        > /opt/go-std/importcfg
# The self-test's probe (probe/probe.go, from judgebox): static, so a jail needs
# nothing mounted but the binary.
COPY probe/probe.go /probe/probe.go
RUN cd /probe && env -i PATH=/usr/local/go/bin:/usr/bin:/bin HOME=/tmp GOCACHE=/tmp/cache \
        GOTOOLCHAIN=local CGO_ENABLED=0 go build -trimpath -o /probe/probe probe.go

FROM base AS node
# Node 22 LTS, the official release, checked against nodejs.org's SHASUMS256.txt.
# Only the node binary is kept: no npm, no bundled node_modules.
ARG NODE_VERSION=22.23.5
ARG NODE_SHA256=cdeb8670a0c81f51b4dc4ac61919f9b1ad917b304bf8221eb939570663d240f8
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl xz-utils \
 && curl -fsSL -o /node.txz "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz" \
 && echo "${NODE_SHA256}  /node.txz" | sha256sum -c - \
 && mkdir -p /opt/node/bin \
 && tar -xJf /node.txz -C /opt/node/bin --strip-components=2 "node-v${NODE_VERSION}-linux-x64/bin/node"

FROM base AS rust
# Rust stable, exactly pinned: just rustc and the x86_64 gnu standard library, from
# static.rust-lang.org's tarballs, checked against their published sha256.
ARG RUST_VERSION=1.100.0
ARG RUSTC_SHA256=f1d0b1dec81dab6f523cd098507763487b0d4bd7fd2c87582f154128719be03b
ARG RUST_STD_SHA256=4591b6486594ded52ecd6135db95bf9355bbd3ca7a380888b141528bbcf9a5d4
ARG RUST_DIST=https://static.rust-lang.org/dist
ARG RUST_TARGET=x86_64-unknown-linux-gnu
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl xz-utils \
 && cd /tmp \
 && curl -fsSL -o rustc.txz "${RUST_DIST}/rustc-${RUST_VERSION}-${RUST_TARGET}.tar.xz" \
 && echo "${RUSTC_SHA256}  rustc.txz" | sha256sum -c - \
 && curl -fsSL -o rust-std.txz "${RUST_DIST}/rust-std-${RUST_VERSION}-${RUST_TARGET}.tar.xz" \
 && echo "${RUST_STD_SHA256}  rust-std.txz" | sha256sum -c - \
 && tar -xJf rustc.txz && tar -xJf rust-std.txz \
 && "rustc-${RUST_VERSION}-${RUST_TARGET}/install.sh" --prefix=/opt/rust --disable-ldconfig \
 && "rust-std-${RUST_VERSION}-${RUST_TARGET}/install.sh" --prefix=/opt/rust --disable-ldconfig
# Keep rustc, its shared libraries and the standard library. Jobs link with the
# system gcc, so rust-lld (rustlib/*/bin) goes too.
RUN cd /opt/rust && rm -rf share etc libexec bin/rust-gdb bin/rust-gdbgui bin/rust-lldb bin/rustdoc \
        lib/rustlib/etc lib/rustlib/x86_64-unknown-linux-gnu/bin lib/rustlib/[!x]*

FROM base
# Toolchains, by their 24.04 package names, at the base stage's snapshot: Python 3.12
# (python3), GCC 13 for C and C++ (g++-13 brings gcc-13 and the static libc and
# libstdc++), Java 21. tini is PID 1 (29): it reaps a jail's program that outlives
# its nsjail, which the executor, PID 1 without it, never would.
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 g++-13 openjdk-21-jdk-headless libnl-route-3-200 libprotobuf32t64 tini \
 && rm -rf /var/lib/apt/lists/*
COPY --from=nsjail /nsjail/nsjail /usr/local/bin/nsjail
# Only what a job's compile needs: the compiler, the linker and the prebuilt standard library.
COPY --from=go /usr/local/go/pkg/tool/linux_amd64/compile /usr/local/go/pkg/tool/linux_amd64/link \
     /usr/local/go/pkg/tool/linux_amd64/
COPY --from=go /opt/go-std /opt/go-std
COPY --from=node /opt/node /opt/node
COPY --from=rust /opt/rust /opt/rust
COPY --from=go /probe/probe /usr/local/bin/probe

WORKDIR /opt/executor
COPY *.py ./
COPY languages/ languages/
COPY sandbox/ sandbox/

ENV NSJAIL_PATH=/usr/local/bin/nsjail \
    NSJAIL_RUN_CONFIG_PATH=/opt/executor/sandbox/run.cfg \
    NSJAIL_COMPILE_CONFIG_PATH=/opt/executor/sandbox/compile.cfg \
    EXECUTOR_SOCKET=/run/executor/executor.sock

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python3", "-u", "executor.py"]
