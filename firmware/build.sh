#!/usr/bin/env bash
# Build the TiSCHLab reference firmware (node + root images) for every supported
# LaunchPad and write them, with build metadata, to firmware/dist/.
#
#   firmware/build.sh [--contiki DIR] [--out DIR] [--docker [--image NAME]] [-- extra make args]
#
# Native builds need arm-none-eabi-gcc on PATH. Contiki-NG's official toolchain is
# GNU Arm Embedded 10.3-2021.10 (the one in the contiker/contiki-ng Docker image).
# --docker builds inside the image that Contiki-NG's own CI uses for the given tree:
# contiker/contiki-ng:<hash printed by tools/docker/print-dockerhash.sh>, so the
# compiler matches that release exactly. --image overrides it (e.g. :latest).
# Extra make arguments (e.g. TB_DEPLOYMENT=1 MAKE_WITH_ORCHESTRA=1 TB_SEND_INTERVAL=10)
# go after "--".
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
APP="$HERE/tb-6tisch-collect"
CONTIKI="${CONTIKI:-$HERE/../../contiki-ng}"
OUT="$HERE/dist"
DOCKER=0
IMAGE=""
EXTRA=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --contiki) CONTIKI="$2"; shift 2 ;;
    --out) OUT="$2"; shift 2 ;;
    --docker) DOCKER=1; shift ;;
    --image) IMAGE="$2"; shift 2 ;;
    --) shift; EXTRA=("$@"); break ;;
    *) echo "unknown option $1"; exit 2 ;;
  esac
done
CONTIKI="$(cd "$CONTIKI" && pwd)"
mkdir -p "$OUT"

# target  board  testbed-board-name
VARIANTS=(
  "cc26x0-cc13x0 launchpad/cc2650 cc2650-launchpad"
  "simplelink launchpad/cc26x2r1 cc26x2r1-launchpad"
)

if [[ $DOCKER == 1 && -z "$IMAGE" ]]; then
  if [[ -x "$CONTIKI/tools/docker/print-dockerhash.sh" ]]; then
    IMAGE="contiker/contiki-ng:$(CI='' "$CONTIKI/tools/docker/print-dockerhash.sh")"
  else
    IMAGE="contiker/contiki-ng:latest"
  fi
fi

# The image's entrypoint (remap-user.sh) starts as root and gives its user the
# host UID/GID from LOCAL_UID/LOCAL_GID, so build output stays owned by you.
# Do not use "docker run -u": the entrypoint then cannot switch users.
in_docker() {
  docker run --rm -e LOCAL_UID="$(id -u)" -e LOCAL_GID="$(id -g)" \
    -v "$CONTIKI:/home/user/contiki-ng" -v "$APP:/home/user/app" -w /home/user/app \
    "$IMAGE" "$@"
}

run_make() {
  if [[ $DOCKER == 1 ]]; then
    in_docker make CONTIKI=/home/user/contiki-ng "$@"
  else
    make -C "$APP" CONTIKI="$CONTIKI" "$@"
  fi
}

CNG_VERSION="$(git -C "$CONTIKI" describe --tags --always 2>/dev/null || echo unknown)"
APP_VERSION="$(git -C "$APP" describe --always --dirty 2>/dev/null || echo unversioned)"
if [[ $DOCKER == 1 ]]; then
  echo "Docker image: $IMAGE"
  GCC="$(in_docker arm-none-eabi-gcc --version | head -1) [docker $IMAGE]"
else
  GCC="$(arm-none-eabi-gcc --version | head -1)"
fi

for v in "${VARIANTS[@]}"; do
  read -r TARGET BOARD TBBOARD <<<"$v"
  for ROLE in node root; do
    ROOTFLAG=$([[ $ROLE == root ]] && echo 1 || echo 0)
    echo "== $TBBOARD $ROLE"
    run_make TARGET="$TARGET" BOARD="$BOARD" clean >/dev/null
    run_make TARGET="$TARGET" BOARD="$BOARD" TB_ROOT="$ROOTFLAG" ${EXTRA[@]+"${EXTRA[@]}"} node >/dev/null
    ELF="$APP/build/$TARGET/$BOARD/node.$TARGET"
    NAME="tb-collect-$ROLE-${TBBOARD%-launchpad}"
    cp "$ELF" "$OUT/$NAME.elf"
    SHA="$(sha256sum "$OUT/$NAME.elf" | cut -d' ' -f1)"
    cat > "$OUT/$NAME.json" <<EOF
{
  "application": "tb-6tisch-collect",
  "role": "$ROLE",
  "board": "$TBBOARD",
  "contiki_target": "TARGET=$TARGET BOARD=$BOARD",
  "make_args": "TB_ROOT=$ROOTFLAG ${EXTRA[*]:-}",
  "contiki_ng_version": "$CNG_VERSION",
  "app_version": "$APP_VERSION",
  "toolchain": "$GCC",
  "sha256": "$SHA",
  "built_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
}
EOF
    echo "   $OUT/$NAME.elf ($SHA)"
  done
done
echo "Upload with: tbctl firmware upload $OUT/<name>.elf --name <name> --meta $OUT/<name>.json"
