#!/usr/bin/env bash
# Build an n64net example with no local toolchain -- everything runs in Docker.
#
#   cd examples/hello-net && ../../tools/build-docker.sh
#
# Only Docker is required. The first run builds a local image (a few minutes);
# every run after that is fast.
#
# Two things about the official image are worth knowing, because neither is
# obvious and both were found the hard way:
#
#   1. ghcr.io/dragonminded/libdragon ships ONLY the mips64-elf cross-toolchain.
#      libdragon itself -- n64.mk, libdragon.a, and the host tools n64tool /
#      n64sym / n64elfcompress -- is NOT in it. Running `make` straight in that
#      image fails immediately. So we derive an image that has libdragon built
#      into $N64_INST. It has to be baked in rather than done at run time: with
#      `docker run --rm`, anything installed into the image's own filesystem is
#      discarded when the container exits.
#
#   2. The image is published for linux/amd64 only. On Apple Silicon and other
#      ARM hosts `docker pull` fails with "no matching manifest" unless you pass
#      --platform linux/amd64, which we do below. It then runs under emulation,
#      so that first build is slow.
set -euo pipefail

BASE_IMAGE="ghcr.io/dragonminded/libdragon:latest"
LOCAL_IMAGE="n64net-build:latest"
PLATFORM="linux/amd64"

EXAMPLE_DIR="$(pwd)"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

if [ ! -f "$EXAMPLE_DIR/Makefile" ]; then
    echo "Run this from an example directory, e.g.:" >&2
    echo "    cd examples/hello-net && ../../tools/build-docker.sh" >&2
    exit 1
fi

if ! docker image inspect "$LOCAL_IMAGE" >/dev/null 2>&1; then
    echo "=== first run: building $LOCAL_IMAGE (libdragon preview) ==="
    echo "=== this takes a few minutes; later builds reuse it ==="
    docker build --platform "$PLATFORM" -t "$LOCAL_IMAGE" - <<DOCKERFILE
FROM $BASE_IMAGE
RUN git clone --depth 1 -b preview https://github.com/DragonMinded/libdragon /tmp/libdragon \\
 && cd /tmp/libdragon && ./build.sh \\
 && rm -rf /tmp/libdragon
DOCKERFILE
fi

exec docker run --rm --platform "$PLATFORM" \
    -v "$REPO_ROOT:/n64net" \
    -w "/n64net/examples/$(basename "$EXAMPLE_DIR")" \
    "$LOCAL_IMAGE" make "$@"
