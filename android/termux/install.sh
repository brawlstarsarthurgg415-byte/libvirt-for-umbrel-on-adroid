#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX="${PREFIX:-/data/data/com.termux/files/usr}"
BIN="$PREFIX/bin"
PYTHON="${PYTHON:-python}"

if ! command -v "$PYTHON" >/dev/null 2>&1; then
  echo "Python não encontrado. Instale com: pkg install python" >&2
  exit 1
fi

mkdir -p "$BIN"
install -m 0755 "$ROOT/virsh-android.py" "$BIN/virsh-android"

if [[ "${1:-}" == "--install-virsh-shim" ]]; then
  echo "AVISO: o shim é experimental e implementa apenas um subconjunto de domínios e redes QEMU."
  echo "Teste com uma VM descartável; ele não substitui o libvirt completo."
  ln -sf "$BIN/virsh-android" "$BIN/virsh"
  echo "Comando virsh instalado como shim experimental."
else
  echo "Instalado: virsh-android"
  echo "Para testar: virsh-android --help"
  echo "O comando 'virsh' não foi substituído automaticamente."
  echo "Para habilitar o nome compatível de forma explícita: bash install.sh --install-virsh-shim"
fi
