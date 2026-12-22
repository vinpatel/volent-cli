#!/bin/bash
# bundle-qemu-macos.sh <out-dir>
# Packs qemu-system-x86_64 + qemu-img, the libraries they load, and the x86_64
# UEFI firmware into <out-dir>/qemu, relinked to load only from there. The
# result runs on a Mac without Homebrew. QEMU is GPL-2.0: ship its licence
# and offer its source next to it.
set -euo pipefail
out=${1:?out dir}/qemu
prefix=$(brew --prefix)
rm -rf "$out"; mkdir -p "$out/lib" "$out/share"
for b in qemu-system-x86_64 qemu-img; do cp "$(readlink -f "$prefix/bin/$b")" "$out/$b"; chmod 755 "$out/$b"; done
cp "$prefix/share/qemu/edk2-x86_64-code.fd" "$out/share/"
# The option ROMs a q35 machine loads even with no display (volent passes -L).
for r in kvmvapic.bin linuxboot_dma.bin vgabios-stdvga.bin efi-virtio.rom; do cp "$prefix/share/qemu/$r" "$out/share/"; done
cp "$prefix/share/qemu/edk2-licenses.txt" "$out/share/" 2>/dev/null || true
cp "$(brew --cellar qemu)"/*/LICENSE "$out/LICENSE" 2>/dev/null || true

# Copy the closure of Homebrew dylibs and rewrite every reference.
queue=("$out/qemu-system-x86_64" "$out/qemu-img")
while ((${#queue[@]})); do
  f=${queue[0]}; queue=("${queue[@]:1}")
  while read -r dep; do
    [[ $dep == "$prefix"/* || $dep == @rpath/* || $dep == @loader_path/* ]] || continue
    name=${dep##*/}
    if [[ ! -f $out/lib/$name ]]; then
      src=""
      [[ -e $dep ]] && src=$dep
      [[ -n $src ]] || src=$(find -L "$prefix/lib" -maxdepth 2 -name "$name" 2>/dev/null | head -1)
      [[ -n $src ]] || { echo "cannot find $dep" >&2; exit 1; }
      cp "$(readlink -f "$src")" "$out/lib/$name"; chmod 644 "$out/lib/$name"
      install_name_tool -id "@loader_path/$name" "$out/lib/$name" 2>/dev/null
      queue+=("$out/lib/$name")
    fi
    if [[ $f == "$out/lib/"* ]]; then
      install_name_tool -change "$dep" "@loader_path/$name" "$f" 2>/dev/null
    else
      install_name_tool -change "$dep" "@executable_path/lib/$name" "$f" 2>/dev/null
    fi
  done < <(otool -L "$f" | tail -n +2 | awk '{print $1}')
done
# Changed Mach-O files must be re-signed (ad hoc) to run on Apple Silicon.
for f in "$out"/lib/*.dylib "$out/qemu-img" "$out/qemu-system-x86_64"; do codesign --force -s - "$f" 2>/dev/null; done
du -sh "$out"
