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
  echo "AVISO: o shim ainda NÃO implementa gerenciamento de domínios/QEMU."
  echo "Ele registra somente perfis de rede user-mode. Não substitui o libvirt completo."
  ln -sf "$BIN/virsh-android" "$BIN/virsh"
  echo "Comando virsh instalado como shim experimental."
else
  echo "Instalado: virsh-android"
  echo "Para testar: virsh-android --help"
  echo "Não substituímos 'virsh' automaticamente porque a integração de domínios ainda não está pronta."
  echo "Quando quiser testar a compatibilidade experimental: bash install.sh --install-virsh-shim"
fi
