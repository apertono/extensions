#!/usr/bin/env bash
# FT-902: download pinned rqbit 9.0.1 from GitHub into .tools/rqbit for the extensions repository.
# Same pins as scripts/ensure_rqbit.sh (the core one also knows a private mirror, so it is not in this slice).
# Missing binary or checksum mismatch is a hard fail.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="9.0.1"
DEST="$ROOT/.tools/rqbit"
BASE="https://github.com/ikatson/rqbit/releases/download/v${VERSION}"

case "$(uname -s)-$(uname -m)" in
  Darwin-*) asset="rqbit-osx-universal"; sha256="de8b957b2927dc5bf911506bf3c24c8e77e24a6d21ecd80f6fcffd2db30eb672" ;;
  Linux-x86_64|Linux-amd64) asset="rqbit-linux-amd64"; sha256="82ed2c23f4c7b91bb2c92eaab92e4a850d386cdf337bcdf9e0971c8ce3da4335" ;;
  Linux-aarch64|Linux-arm64) asset="rqbit-linux-arm64"; sha256="9ac50a7d1917cd458111265a12346a924b4f7cea7520327782ed5bd6f423b561" ;;
  *) echo "unsupported platform for rqbit: $(uname -s)-$(uname -m)" >&2; exit 1 ;;
esac

_sha256() { python3 -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$1"; }

mkdir -p "$ROOT/.tools"
if [[ -x "$DEST" && "$(_sha256 "$DEST")" == "$sha256" ]]; then
  echo "rqbit ${VERSION} ready: $DEST"
  exit 0
fi

tmp="${DEST}.tmp"
rm -f "$tmp"
curl -fsSL --connect-timeout 10 --max-time 180 "${BASE}/${asset}" -o "$tmp"
got="$(_sha256 "$tmp")"
if [[ "$got" != "$sha256" ]]; then
  echo "rqbit checksum mismatch for ${asset}: got ${got} want ${sha256}" >&2
  rm -f "$tmp"
  exit 1
fi
chmod +x "$tmp"
mv "$tmp" "$DEST"
echo "rqbit ${VERSION} installed: $DEST"
