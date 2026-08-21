#!/usr/bin/env bash
# Build an n64net example.
#
#   cd examples/hello-net && ../../tools/build.sh
#
# Requires libdragon (the "preview" branch) with N64_INST pointing at it -- the
# standard libdragon convention, so if you already build libdragon examples this
# will just work.
#
#   git clone -b preview https://github.com/DragonMinded/libdragon
#   cd libdragon && ./build.sh
#   export N64_INST=/opt/libdragon
#
# No local toolchain? libdragon ships an official Docker wrapper:
#
#   npm i -g libdragon && libdragon init && libdragon make
set -euo pipefail

if [ -z "${N64_INST:-}" ]; then
    cat >&2 <<'EOF'
N64_INST is not set.

n64net builds with libdragon (preview branch). Install it and point N64_INST at
the result:

    git clone -b preview https://github.com/DragonMinded/libdragon
    cd libdragon && ./build.sh
    export N64_INST=/opt/libdragon

Or use libdragon's official Docker wrapper, which needs no local toolchain:

    npm i -g libdragon
    libdragon init
    libdragon make
EOF
    exit 1
fi

if [ ! -f "$N64_INST/include/n64.mk" ]; then
    echo "N64_INST=$N64_INST does not look like a libdragon install" >&2
    echo "(expected $N64_INST/include/n64.mk)" >&2
    exit 1
fi

exec make -j"$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 4)" "$@"
