#!/bin/bash
# release.sh <out-dir> [qemu-bundle-dir]
# Builds the release files: volent-<os>-<arch>.tar.gz for macOS and Linux
# (the Apple Silicon one carries the QEMU bundle from bundle-qemu-macos.sh),
# install.sh, and SHA256SUMS over all of them. Each tarball holds volent/.
set -euo pipefail
out=${1:?out dir}
qemu=${2:-}
here=$(cd "$(dirname "$0")/.." && pwd)
rm -rf "$out"; mkdir -p "$out"
work=$(mktemp -d); trap 'rm -rf "$work"' EXIT

for target in darwin/arm64 darwin/amd64 linux/amd64 linux/arm64; do
  os=${target%/*}; arch=${target#*/}
  d="$work/$os-$arch/volent"; mkdir -p "$d"
  (cd "$here" && CGO_ENABLED=0 GOOS=$os GOARCH=$arch go build -trimpath -ldflags "-s -w" -o "$d/volent" .)
  cp "$here/LICENSE" "$d/LICENSE"
  if [[ $os/$arch == darwin/arm64 && -n $qemu ]]; then
    cp -R "$qemu" "$d/qemu"
    cat >"$d/qemu/SOURCE.txt" <<'EOF'
This folder holds QEMU and the libraries it loads, built by Homebrew, unmodified
apart from their library paths and an ad-hoc code signature. QEMU is GPL-2.0;
the libraries carry their own licences (LGPL, GPL, BSD, MIT and others).

The complete corresponding source of everything here, with the Homebrew build
recipes that record each version and patch, is published next to this release:
  https://github.com/vinpatel/volent-cli/releases  (volent-qemu-macos-sources.tar)
It stays there for at least three years. To ask for it another way, open an
issue at https://github.com/vinpatel/volent-cli/issues
EOF
  fi
  tar -C "$work/$os-$arch" -czf "$out/volent-$os-$arch.tar.gz" volent
done
cp "$here/install.sh" "$out/install.sh"
(cd "$out" && shasum -a 256 volent-*.tar.gz install.sh >SHA256SUMS)
cat "$out/SHA256SUMS"
