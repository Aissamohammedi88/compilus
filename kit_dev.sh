#!/usr/bin/env bash
# kit_dev.sh — kit d'outils de dev pour Compilus (Linux Mint / Ubuntu)
# N'installe QUE ce qui manque, groupe par groupe, avec Oui/Non.
# Options : --oui (tout accepter)   --simuler (montrer sans installer)
# Aissa Mohammedi DGK — Compilus
AUTO=0; SIM=0
for a in "$@"; do case "$a" in --oui) AUTO=1 ;; --simuler) SIM=1 ;; esac; done

GROUPES=(
 "Compilation C/C++|build-essential cmake ninja-build clang gdb ccache pkg-config make"
 "Python|python3-venv python3-pip python3-dev python3-tk"
 "Node.js|nodejs npm"
 "Rust + Go|rustc cargo golang-go"
 "Java + Maven|default-jdk maven"
 ".NET|dotnet-sdk-8.0"
 "Analyse bas niveau|valgrind strace ltrace shellcheck binutils elfutils hexedit"
 "Archives (zip, tar, 7z, iso)|zip unzip p7zip-full zstd xz-utils bzip2"
 "VM / OS|qemu-system-x86 qemu-utils ovmf nasm xorriso grub-pc-bin mtools"
 "Réseau / git|git curl wget net-tools"
)

echo "[1/5] Système"
. /etc/os-release 2>/dev/null; echo "  $PRETTY_NAME — $(uname -m) — $(nproc) cœurs — $(free -h | awk '/^Mem/{print $2}') RAM"
command -v apt-get >/dev/null 2>&1 || { echo "  apt-get absent : ce script vise Mint/Ubuntu"; exit 1; }

echo "[2/5] Inventaire (ce qui manque)"
declare -a A_INSTALLER
for g in "${GROUPES[@]}"; do
  nom="${g%%|*}"; pk="${g#*|}"; manq=""
  for p in $pk; do dpkg -s "$p" >/dev/null 2>&1 || manq="$manq $p"; done
  if [ -z "$manq" ]; then echo "  [OK]      $nom"; else echo "  [MANQUE]  $nom :$manq"; A_INSTALLER+=("$nom|$manq"); fi
done
[ ${#A_INSTALLER[@]} -eq 0 ] && echo "  rien à installer" 

echo "[3/5] Installation (Oui/Non par groupe)"
if [ ${#A_INSTALLER[@]} -gt 0 ] && [ $SIM -eq 0 ]; then
  sudo apt-get update -qq
  for g in "${A_INSTALLER[@]}"; do
    nom="${g%%|*}"; pk="${g#*|}"
    if [ $AUTO -eq 1 ]; then rep=o; else read -r -p "  Installer « $nom » ($pk ) ? [o/N] " rep; fi
    case "$rep" in
      o|O|oui|y|Y)
        dispo=""
        for p in $pk; do apt-cache show "$p" >/dev/null 2>&1 && dispo="$dispo $p" || echo "    (absent des dépôts : $p)"; done
        [ -n "$dispo" ] && sudo apt-get install -y $dispo ;;
      *) echo "    ignoré" ;;
    esac
  done
elif [ $SIM -eq 1 ]; then echo "  mode simulation : rien installé"; fi

echo "[4/5] Réglages utiles (sans risque)"
if command -v ccache >/dev/null 2>&1; then echo "  ccache : $(ccache -s 2>/dev/null | grep -iE 'cache size|max' | head -1)"; fi
W=$(cat /proc/sys/fs/inotify/max_user_watches 2>/dev/null)
echo "  inotify max_user_watches = $W  (Theia/Node aiment >= 524288 : echo fs.inotify.max_user_watches=524288 | sudo tee /etc/sysctl.d/60-dev.conf && sudo sysctl --system)"

echo "[5/5] Vérification réelle (version lue, pas supposée)"
for c in gcc g++ clang cmake ninja make gdb ccache python3 pip3 node npm yarn cargo rustc go java mvn dotnet valgrind strace shellcheck 7z zstd qemu-system-x86_64 nasm git; do
  if command -v "$c" >/dev/null 2>&1; then
    v=$("$c" --version 2>&1 | head -1); [ "$c" = go ] && v=$(go version); [ "$c" = java ] && v=$(java -version 2>&1 | head -1)
    [ "$c" = 7z ] && v=$(7z 2>&1 | grep -m1 -i 7-zip)
    printf '  %-20s %s\n' "$c" "${v:0:70}"
  else
    printf '  %-20s %s\n' "$c" "-- absent"
  fi
done
