#!/usr/bin/env bash
# A private, throwaway volary for the examples' local proof runs.
#
#   proof-volary.sh up      boot one (prints nothing secret; writes port + api-token)
#   proof-volary.sh down    stop it and delete its node directory
#   proof-volary.sh status
#
# It never touches the volary `volent up` runs: its own node directory
# ($VOLENT_PROOF_HOME, default ~/Library/Caches/volent-proof on macOS,
# ~/.cache/volent-proof on Linux), its own free port, its own disk overlay.
# The verified image is cloned, never written.
#
# Why not `volent up`: the examples serve their fixture services and the
# scripted test model on this machine, and the volary must reach them at an
# address the egress gate accepts (it refuses loopback, private and link-local
# ranges). QEMU's private network is therefore 192.88.99.0/24, whose host alias
# 192.88.99.2 is a public-range address, exactly as the image's own bench rigs
# do. The metadata address 169.254.169.254 is still served, by `volent _imds`,
# so the volary provisions itself the same way it does under `volent up`.
set -u
set -o pipefail

case "$(uname -s)" in
  Darwin) DEF_HOME="$HOME/Library/Caches/volent-proof"; DEF_IMG="$HOME/Library/Application Support/Volent/images/preview/volent-1.0.0-dev-x86_64.raw" ;;
  *)      DEF_HOME="${XDG_CACHE_HOME:-$HOME/.cache}/volent-proof"; DEF_IMG="${XDG_DATA_HOME:-$HOME/.local/share}/volent/images/preview/volent-1.0.0-dev-x86_64.raw" ;;
esac
PHOME="${VOLENT_PROOF_HOME:-$DEF_HOME}"
NODE="$PHOME/node"
IMG="${VOLENT_PROOF_IMAGE:-$DEF_IMG}"
LIBV="${VOLENT_LIB:-$HOME/.local/lib/volent}"
VOLENT_BIN="${VOLENT_BIN:-$LIBV/volent}"

die() { printf 'proof-volary: %s\n' "$*" >&2; exit 1; }

find_qemu() {
  for q in "${VOLENT_QEMU:-}" "$LIBV/qemu/qemu-system-x86_64" "$(command -v qemu-system-x86_64 2>/dev/null)"; do
    [ -n "$q" ] && [ -x "$q" ] && { QEMU="$q"; break; }
  done
  [ -n "${QEMU:-}" ] || die "no qemu-system-x86_64 (install volent, or set VOLENT_QEMU)"
  QDIR="$(dirname "$QEMU")"
  for f in "$QDIR/share/edk2-x86_64-code.fd" "$QDIR/../share/qemu/edk2-x86_64-code.fd" \
           /usr/share/edk2/x64/OVMF_CODE.4m.fd /usr/share/edk2-ovmf/x64/OVMF_CODE.4m.fd /usr/share/OVMF/OVMF_CODE.fd \
           /usr/share/qemu/edk2-x86_64-code.fd; do
    [ -f "$f" ] && { CODE="$f"; break; }
  done
  [ -n "${CODE:-}" ] || die "no x86_64 UEFI firmware found"
  QEMU_IMG="$QDIR/qemu-img"; [ -x "$QEMU_IMG" ] || QEMU_IMG="$(command -v qemu-img)" || die "no qemu-img"
}

pid_alive() { [ -r "$NODE/qemu.pid" ] && kill -0 "$(cat "$NODE/qemu.pid")" 2>/dev/null; }

health() {
  curl -s -o /dev/null -w '%{http_code}' --max-time 5 \
    -K <(printf 'header = "Authorization: Bearer %s"\n' "$(cat "$NODE/api-token")") \
    "http://127.0.0.1:$(cat "$NODE/port")/v1/system/health" 2>/dev/null || true
}

cmd_up() {
  if pid_alive; then echo "already running: port $(cat "$NODE/port"), node $NODE"; return 0; fi
  [ -r "$IMG" ] || die "no image at $IMG (run: volent fetch)"
  [ -x "$VOLENT_BIN" ] || die "no volent at $VOLENT_BIN (it serves the metadata address)"
  case "$VOLENT_BIN" in *[,\ ]*) die "volent is at a path with spaces or ',': $VOLENT_BIN" ;; esac
  case "$NODE" in *,*) die "node path has a ',': $NODE" ;; esac
  find_qemu
  # The image's signed manifest names its sha256; the copy we boot must match it.
  MAN="${IMG%.raw}.manifest"
  WANT="$(sed -n 's/^raw_sha256=//p' "$MAN" 2>/dev/null)"
  rm -rf "$NODE"; mkdir -p "$NODE"; chmod 700 "$NODE"
  if [ "$(uname -s)" = Darwin ]; then cp -c "$IMG" "$NODE/base.raw" 2>/dev/null || cp "$IMG" "$NODE/base.raw"
  else cp --reflink=auto --sparse=always "$IMG" "$NODE/base.raw"; fi
  chmod 400 "$NODE/base.raw"
  if [ -n "$WANT" ]; then
    GOT="$( (shasum -a 256 "$NODE/base.raw" 2>/dev/null || sha256sum "$NODE/base.raw") | cut -d' ' -f1)"
    [ "$GOT" = "$WANT" ] || die "image sha256 $GOT does not match its manifest ($WANT)"
    printf '%s\n' "$WANT" > "$NODE/image-sha256"
  fi
  "$QEMU_IMG" create -q -f qcow2 -F raw -b "$NODE/base.raw" "$NODE/disk.qcow2" || die "qemu-img failed"
  # Blank UEFI variable store sized to pair with the code image.
  sz=$(( 4194304 - $(wc -c < "$CODE") )); [ "$sz" -gt 0 ] || sz=540672
  dd if=/dev/zero of="$NODE/vars.fd" bs=1 count=0 seek="$sz" 2>/dev/null
  head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$NODE/api-token"; echo >> "$NODE/api-token"
  head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$NODE/imds-session"; echo >> "$NODE/imds-session"
  printf 'api_token: %s\napi_bind: 0.0.0.0\n' "$(cat "$NODE/api-token")" > "$NODE/user-data"
  chmod 600 "$NODE/api-token" "$NODE/imds-session" "$NODE/user-data"
  PORT="$(python3 -I -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1])')"
  echo "$PORT" > "$NODE/port"
  if [ "$(uname -s)" = Linux ] && [ -w /dev/kvm ]; then ACCEL=kvm CPU=host; else ACCEL="tcg,thread=multi" CPU=max; fi
  ACCEL="${VOLENT_ACCEL:-$ACCEL}"
  LARG=(); case "$CODE" in "$QDIR"/share/*) LARG=(-L "$QDIR/share") ;; esac
  # Two boots of the same overlay disk. Boot 1 is on QEMU's usual
  # 169.254.169.0/24 network, so the metadata address is inside it and served:
  # the volary provisions itself (API token, bind address) and records that on
  # its data partition. Boot 2 moves to 192.88.99.0/24; an already-provisioned
  # volary never opens the metadata window again, so nothing is lost.
  T_ALL=$(date +%s)
  boot 1 "169.254.169.0/24" "guestfwd=tcp:169.254.169.254:80-cmd:$VOLENT_BIN _imds," || die "first boot failed"
  stop_qemu
  boot 2 "192.88.99.0/24" "" || die "second boot failed"
  echo "proof volary healthy (boot 2 in $BOOT_S s, $(( $(date +%s) - T_ALL )) s in all, $ACCEL): http://127.0.0.1:$PORT  node $NODE"
}

stop_qemu() {
  pid_alive || return 0
  kill "$(cat "$NODE/qemu.pid")" 2>/dev/null
  for _ in 1 2 3 4 5 6 7 8 9 10; do pid_alive || return 0; sleep 0.5; done
  kill -9 "$(cat "$NODE/qemu.pid")" 2>/dev/null; sleep 0.5
}

boot() { # N NET EXTRA
  ( cd "$NODE" || exit 1; VOLENT_NODE_DIR="$NODE" exec nohup "$QEMU" -name volent-proof \
      -machine q35 -accel "$ACCEL" -cpu "$CPU" -smp "${VOLENT_CPUS:-2}" -m "${VOLENT_MEM_MB:-2048}" \
      -drive "if=pflash,format=raw,readonly=on,file=$CODE" \
      -drive "if=pflash,format=raw,file=$NODE/vars.fd" \
      -drive "if=none,id=disk0,format=qcow2,file=$NODE/disk.qcow2" -device virtio-blk-pci,drive=disk0 \
      -netdev "user,id=n0,net=$2,$3hostfwd=tcp:127.0.0.1:$PORT-:8080" \
      -device virtio-net-pci,netdev=n0,romfile= \
      -vga none -display none -monitor none \
      -chardev "file,id=ser0,path=$NODE/serial-$1.log" -serial chardev:ser0 \
      ${LARG[@]+"${LARG[@]}"} > "$NODE/qemu.err" 2>&1 ) &
  echo $! > "$NODE/qemu.pid"
  local t0; t0=$(date +%s)
  for _ in $(seq 1 "${VOLENT_TIMEOUT:-300}"); do
    pid_alive || { cat "$NODE/qemu.err" >&2; tail -n 20 "$NODE/serial-$1.log" >&2; return 1; }
    [ "$(health)" = 200 ] && { BOOT_S=$(( $(date +%s) - t0 )); return 0; }
    sleep 1
  done
  echo "no healthy answer after ${VOLENT_TIMEOUT:-300} s (see $NODE/serial-$1.log)" >&2; return 1
}

cmd_down() {
  stop_qemu
  rm -rf "$NODE"; echo "proof volary stopped"
}

cmd_status() {
  if pid_alive; then echo "running: port $(cat "$NODE/port"), health HTTP $(health), node $NODE"; else echo "not running"; return 1; fi
}

case "${1:-}" in
  up) cmd_up ;; down) cmd_down ;; status) cmd_status ;;
  node-dir) echo "$NODE" ;;
  *) echo "usage: $0 up|down|status|node-dir" >&2; exit 2 ;;
esac
