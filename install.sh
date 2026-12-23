#!/bin/sh
# Install VOLENT on macOS or Linux, as you: no administrator rights needed.
#
#   curl -fsSL https://github.com/vinpatel/volent-cli/releases/latest/download/install.sh | sh
#
# It puts the volent program in ~/.local/lib/volent (with QEMU, on a Mac),
# links it into ~/.local/bin, checks every download against SHA256SUMS from
# the same HTTPS release, then runs `volent login` (your volaries are hosted
# by VOLENT; nothing else to install). Remove everything with:
#   rm -rf ~/.local/lib/volent ~/.local/bin/volent
#
# VOLENT_VERSION=v0.1.0      install that release instead of the latest
# VOLENT_NO_SETUP=1          install only; do not sign in or start anything
# VOLENT_LOCAL=1             legacy: run the volary on this computer (QEMU), `volent setup`
# VOLENT_NO_MODIFY_PATH=1    do not add ~/.local/bin to your shell profile
set -eu

REPO="https://github.com/vinpatel/volent-cli/releases"
if [ -n "${VOLENT_VERSION:-}" ]; then BASE="$REPO/download/$VOLENT_VERSION"; else BASE="$REPO/latest/download"; fi
LIB="$HOME/.local/lib/volent"
BIN="$HOME/.local/bin"

if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
  T=$(printf '\033[38;2;61;220;196m'); O=$(printf '\033[38;2;242;128;59m'); D=$(printf '\033[38;2;161;161;161m'); R=$(printf '\033[0m')
else T=; O=; D=; R=; fi
# A terminal we can ask questions on (not just a /dev/tty node: without a
# controlling terminal, opening it fails).
has_tty() { (: </dev/tty) 2>/dev/null; }
say() { printf '  %s\n' "$*"; }
ok() { printf '  %s✓%s %s\n' "$T" "$R" "$*"; }
die() { printf '  %s✗%s %s\n' "$O" "$R" "$*" >&2; exit 1; }

printf '\n  V O L E N T\n  %sinstall%s\n\n' "$D" "$R"

os=$(uname -s); arch=$(uname -m)
case "$os" in
  Darwin) os=darwin ;;
  Linux) os=linux ;;
  *) die "this installer is for macOS and Linux. On Windows, see https://volent.dev/install" ;;
esac
case "$arch" in
  arm64 | aarch64) arch=arm64 ;;
  x86_64 | amd64) arch=amd64 ;;
  *) die "unsupported processor: $arch" ;;
esac
asset="volent-$os-$arch.tar.gz"

command -v curl >/dev/null 2>&1 || die "curl is needed"
if command -v sha256sum >/dev/null 2>&1; then sha() { sha256sum "$1" | cut -d' ' -f1; }
elif command -v shasum >/dev/null 2>&1; then sha() { shasum -a 256 "$1" | cut -d' ' -f1; }
else die "sha256sum or shasum is needed"; fi

tmp=$(mktemp -d "${TMPDIR:-/tmp}/volent-install.XXXXXX")
trap 'rm -rf "$tmp"' EXIT INT TERM

get() { curl -fsSL --proto '=https' --tlsv1.2 --retry 3 -o "$2" "$1" || die "could not download $1"; }

say "downloading $asset"
get "$BASE/SHA256SUMS" "$tmp/SHA256SUMS"
get "$BASE/$asset" "$tmp/$asset"
want=$(awk -v f="$asset" '$2 == f || $2 == "*" f { print $1 }' "$tmp/SHA256SUMS")
[ -n "$want" ] || die "$asset is not listed in SHA256SUMS"
[ "$(sha "$tmp/$asset")" = "$want" ] || die "REFUSED: $asset does not match SHA256SUMS; nothing was installed"
ok "download verified (sha256 $(printf '%s' "$want" | cut -c1-12))"

mkdir -p "$tmp/x" && tar -xzf "$tmp/$asset" -C "$tmp/x"
[ -x "$tmp/x/volent/volent" ] || die "the download is missing the volent program"
rm -rf "$LIB.new" && mkdir -p "$(dirname "$LIB")" && mv "$tmp/x/volent" "$LIB.new"
rm -rf "$LIB.old"; [ -d "$LIB" ] && mv "$LIB" "$LIB.old"
mv "$LIB.new" "$LIB" && rm -rf "$LIB.old"
mkdir -p "$BIN" && ln -sf "$LIB/volent" "$BIN/volent"
ok "installed $("$LIB/volent" version) in $LIB"

case ":$PATH:" in
  *":$BIN:"*) ;;
  *)
    if [ -z "${VOLENT_NO_MODIFY_PATH:-}" ]; then
      case "${SHELL:-}" in
        */zsh) rc="$HOME/.zshrc" ;;
        */bash) if [ "$os" = darwin ]; then rc="$HOME/.bash_profile"; else rc="$HOME/.bashrc"; fi ;;
        */fish) rc="$HOME/.config/fish/conf.d/volent.fish" ;;
        *) rc="$HOME/.profile" ;;
      esac
      if ! grep -qs 'VOLENT: ~/.local/bin' "$rc" 2>/dev/null; then
        mkdir -p "$(dirname "$rc")"
        case "$rc" in
          *.fish) printf '\n# VOLENT: ~/.local/bin\nfish_add_path -g %s\n' "$BIN" >>"$rc" ;;
          *) printf '\n# VOLENT: ~/.local/bin\nexport PATH="%s:$PATH"\n' "$BIN" >>"$rc" ;;
        esac
        ok "added ~/.local/bin to your PATH in $rc (open a new terminal to use it)"
      fi
    fi
    ;;
esac

if [ "$os" = linux ] && [ -n "${VOLENT_LOCAL:-}" ]; then
  if ! command -v qemu-system-x86_64 >/dev/null 2>&1; then
    printf '\n'
    say "VOLENT needs QEMU and UEFI firmware from your package manager."
    say "Installing system packages needs your password; volent itself never does."
    if command -v apt-get >/dev/null 2>&1; then pk="apt-get install -y qemu-system-x86 ovmf"
    elif command -v dnf >/dev/null 2>&1; then pk="dnf install -y qemu-system-x86 edk2-ovmf"
    elif command -v pacman >/dev/null 2>&1; then pk="pacman -S --needed qemu-base edk2-ovmf"
    elif command -v zypper >/dev/null 2>&1; then pk="zypper install -y qemu-x86 qemu-ovmf-x86_64"
    else pk=""; fi
    if [ -n "$pk" ] && has_tty && [ -z "${VOLENT_NO_SETUP:-}" ]; then
      printf '  Run "sudo %s" now? [Y/n] ' "$pk"
      read -r a </dev/tty || a=n
      case "$a" in n* | N*) VOLENT_NO_SETUP=1 ;; *) sudo $pk </dev/tty || die "the package install failed" ;; esac
    else
      [ -n "$pk" ] && say "Run: sudo $pk" || say "Install QEMU (qemu-system-x86_64) and OVMF with your package manager."
      VOLENT_NO_SETUP=1
    fi
  fi
  if [ ! -e /dev/kvm ] || [ ! -w /dev/kvm ]; then
    say "${D}No usable /dev/kvm: VOLENT will run under emulation, which is slower. On a PC, turn on virtualization in the firmware settings, and add yourself to the kvm group.${R}"
  fi
fi

if [ "$os" = darwin ] && [ -n "${VOLENT_LOCAL:-}" ] && [ ! -x "$LIB/qemu/qemu-system-x86_64" ] && ! command -v qemu-system-x86_64 >/dev/null 2>&1; then
  printf '\n'
  say "On an Intel Mac, VOLENT uses QEMU from Homebrew for now: brew install qemu"
  VOLENT_NO_SETUP=1
fi

printf '\n'
if [ -n "${VOLENT_LOCAL:-}" ]; then first=setup; else first=login; fi
if [ -n "${VOLENT_NO_SETUP:-}" ]; then
  if [ "$first" = setup ]; then say "Done. Start with: volent setup --local"; else say "Done. Sign in (free) with: volent login"; fi
elif has_tty; then
  if [ "$first" = setup ]; then exec "$LIB/volent" setup --local </dev/tty; fi
  exec "$LIB/volent" login </dev/tty
elif [ "$first" = login ]; then
  say "Done. Sign in (free) with: volent login"
else
  exec "$LIB/volent" setup --local
fi
