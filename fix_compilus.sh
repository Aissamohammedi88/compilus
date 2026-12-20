#!/usr/bin/env bash
# fix_compilus.sh — Compilus : accepte zip + tar.gz/tgz/tar/xz/bz2 (+ 7z/iso si 7z est installé)
# Corrige : nom de fichier perdu (query ?filename= ignorée), .tar.gz ouvert comme zip.
# Sauvegarde automatique, patch par ancres exactes, aucune modif si une ancre manque.
# Aissa Mohammedi DGK — Compilus
APP="${1:-$HOME/Compilus/Compilus.py}"

echo "[1/5] Prérequis"
command -v python3 >/dev/null 2>&1 || { echo "  python3 manquant"; exit 1; }
[ -f "$APP" ] || { echo "  introuvable : $APP"; exit 1; }
echo "  cible : $APP"

echo "[2/5] Sauvegarde"
BK="$APP.avant-fix-$(date +%Y%m%d-%H%M%S)"
cp -a "$APP" "$BK" && echo "  $BK"

echo "[3/5] Patch + [4/5] Vérification"
python3 - "$APP" <<'PYEOF'
import sys, re, io, os, tarfile, zipfile, tempfile, shutil, py_compile
from pathlib import Path

app = Path(sys.argv[1])
src = app.read_text(encoding="utf-8")
lines = src.split("\n")

HELPERS = r'''
# ------------------------------------------------------------------
# [fix_compilus] Formats d'archive : zip natif, tar.* reconditionné en zip,
# 7z/iso via la commande 7z si présente. Signature lue, jamais l'extension.
# ------------------------------------------------------------------
ARCHIVE_EXTS = (".tar.gz", ".tar.bz2", ".tar.xz", ".tgz", ".tbz2", ".txz",
                ".tar", ".zip", ".7z", ".iso")

def strip_archive_ext(name: str) -> str:
    low = name.lower()
    for e in ARCHIVE_EXTS:
        if low.endswith(e) and len(name) > len(e):
            return name[: -len(e)]
    return name

def is_archive_name(name: str) -> bool:
    return name.lower().endswith(ARCHIVE_EXTS)

def _fx_safe_name(n: str):
    import posixpath
    n = n.replace("\\", "/")
    while n.startswith("./"):
        n = n[2:]
    if not n or n.startswith("/"):
        return None
    n = posixpath.normpath(n)
    if n == "." or n == ".." or n.startswith("../"):
        return None
    return n

def _fx_zipinfo(name: str, mtime: float, mode: int, is_dir: bool):
    import time
    t = time.localtime(max(mtime or 0, 315532800))[:6]
    zi = zipfile.ZipInfo(name + ("/" if is_dir else ""), date_time=t)
    zi.external_attr = (((0o040000 if is_dir else 0o100000) | (mode & 0o7777)) << 16) | (0x10 if is_dir else 0)
    zi.compress_type = zipfile.ZIP_DEFLATED
    return zi

def _fx_tar_to_zip(src: Path, out: Path) -> int:
    import tarfile
    n = 0
    with tarfile.open(src, "r:*") as t, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for m in t.getmembers():
            name = _fx_safe_name(m.name)
            if name is None:
                raise ValueError(f"entrée dangereuse dans l'archive tar : {m.name}")
            if m.isdir():
                z.writestr(_fx_zipinfo(name, m.mtime, m.mode or 0o755, True), b"")
            elif m.isfile():
                f = t.extractfile(m)
                z.writestr(_fx_zipinfo(name, m.mtime, m.mode or 0o644, False), f.read() if f else b"")
                n += 1
    return n

def _fx_dir_to_zip(d: Path, out: Path) -> int:
    n = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(d.rglob("*")):
            if p.is_symlink():
                continue
            rel = p.relative_to(d).as_posix()
            st = p.stat()
            if p.is_dir():
                z.writestr(_fx_zipinfo(rel, st.st_mtime, st.st_mode, True), b"")
            elif p.is_file():
                z.writestr(_fx_zipinfo(rel, st.st_mtime, st.st_mode, False), p.read_bytes())
                n += 1
    return n

def archive_kind(path: Path) -> str:
    with open(path, "rb") as f:
        head = f.read(8)
        iso = b""
        try:
            f.seek(0x8001); iso = f.read(5)
        except OSError:
            pass
    if head[:4] in (b"PK\x03\x04", b"PK\x05\x06"):
        return "zip"
    if head[:6] == b"7z\xbc\xaf\x27\x1c":
        return "7z"
    if iso == b"CD001":
        return "iso"
    import tarfile
    try:
        if tarfile.is_tarfile(path):
            return "tar"
    except Exception:
        pass
    return "inconnu:" + head[:4].hex()

def ensure_zip(path: Path, workdir: Path) -> Path:
    """Renvoie un vrai zip : l'original s'il en est un, sinon une conversion."""
    path = Path(path); workdir = Path(workdir)
    kind = archive_kind(path)
    if kind == "zip":
        with zipfile.ZipFile(path) as z:
            bad = z.testzip()
        if bad:
            raise ValueError(f"zip abîmé (entrée corrompue : {bad})")
        return path
    workdir.mkdir(parents=True, exist_ok=True)
    out = workdir / "converted.zip"
    if kind == "tar":
        _fx_tar_to_zip(path, out)
        return out
    if kind in ("7z", "iso"):
        import subprocess
        exe = shutil.which("7z") or shutil.which("7za") or shutil.which("7zz")
        if not exe:
            raise ValueError(f"archive {kind} : installe p7zip-full (sudo apt install p7zip-full)")
        tmp = Path(tempfile.mkdtemp(prefix="compilus_7z_", dir=str(workdir)))
        try:
            r = subprocess.run([exe, "x", "-y", "-o" + str(tmp), str(path)],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=600)
            if r.returncode != 0:
                raise ValueError(f"7z a échoué (code {r.returncode})")
            for p in tmp.rglob("*"):
                if p.is_symlink():
                    p.unlink()
            _fx_dir_to_zip(tmp, out)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        return out
    raise ValueError(f"format non reconnu (signature {kind.split(':')[-1]}) : ni zip, ni tar.gz, ni 7z/iso")
'''

def find_block(expected, start=0):
    exp = [e.strip() for e in expected]
    for i in range(start, len(lines) - len(exp) + 1):
        if all(lines[i + k].strip() == exp[k] for k in range(len(exp))):
            return i
    return -1

def replace_block(tag, expected, new):
    i = find_block(expected)
    if i < 0:
        print(f"  [ÉCHEC] ancre introuvable : {tag}")
        return False
    if find_block(expected, i + 1) >= 0:
        print(f"  [ÉCHEC] ancre ambiguë (2 fois) : {tag}")
        return False
    ind = re.match(r"\s*", lines[i]).group(0)
    base = len(re.match(r"\s*", new[0]).group(0))
    lines[i:i + len(expected)] = [ind + l[base:] if l.strip() else "" for l in new]
    print(f"  [OK] {tag}")
    return True

if "[fix_compilus]" in src:
    print("  déjà patché — rien à faire"); sys.exit(0)

ok = True
# 1. route /api/upload : nom réel + conversion
ok &= replace_block("upload : nom + conversion", [
 'fn = sanitize_name(self.headers.get("X-Filename") or "archive.zip")',
 'job = new_job(fn[:-4] if fn.lower().endswith(".zip") else fn, None)',
 'dest = job["workdir"] / "upload.zip"',
 'ok, n = self._save_stream(dest, ZIP_MAX)',
 'if not ok:',
 'shutil.rmtree(job["workdir"], ignore_errors=True)',
 'self._json({"error": f"transfert invalide ({n} octets, max {ZIP_MAX})"}, 400)',
 'return',
 'job["zip_path"] = dest',
], [
 'fn = sanitize_name((q.get("filename") or [""])[0] or self.headers.get("X-Filename") or "archive.zip")',
 'job = new_job(strip_archive_ext(fn), None)',
 'dest = job["workdir"] / "upload.bin"',
 'ok, n = self._save_stream(dest, ZIP_MAX)',
 'if not ok:',
 '    shutil.rmtree(job["workdir"], ignore_errors=True)',
 '    self._json({"error": f"transfert invalide ({n} octets, max {ZIP_MAX})"}, 400)',
 '    return',
 'try:',
 '    job["zip_path"] = ensure_zip(dest, job["workdir"])',
 'except Exception as e:',
 '    shutil.rmtree(job["workdir"], ignore_errors=True)',
 '    self._json({"error": f"{fn} : {e}"}, 400)',
 '    return',
])
# 2. route /api/use_local
ok &= replace_block("use_local : formats + conversion", [
 'if not p.is_file() or p.suffix.lower() != ".zip":',
 'self._json({"error": "chemin zip invalide : " + str(p)}, 400)',
 'return',
 'job = new_job(sanitize_name(p.stem), p)',
 'job["zip_path"] = p',
], [
 'if not p.is_file() or not is_archive_name(p.name):',
 '    self._json({"error": "chemin d\'archive invalide : " + str(p)}, 400)',
 '    return',
 'job = new_job(sanitize_name(strip_archive_ext(p.name)), p)',
 'try:',
 '    job["zip_path"] = ensure_zip(p, job["workdir"])',
 'except Exception as e:',
 '    self._json({"error": f"{p.name} : {e}"}, 400)',
 '    return',
])
# 3. route /api/adjoint_upload
ok &= replace_block("adjoint_upload : nom + conversion", [
 'dest = job["workdir"] / ("adjoint_" + sanitize_name(',
 'self.headers.get("X-Filename") or "adjoint.zip"))',
 'ok, n = self._save_stream(dest, ZIP_MAX)',
 'if not ok:',
 'self._json({"error": "transfert adjoint invalide"}, 400)',
 'return',
 'job_run(job, lambda: act_adjoint_zip(job, dest))',
], [
 'dest = job["workdir"] / ("adjoint_" + sanitize_name(',
 '        (q.get("filename") or [""])[0] or self.headers.get("X-Filename") or "adjoint.zip"))',
 'ok, n = self._save_stream(dest, ZIP_MAX)',
 'if not ok:',
 '    self._json({"error": "transfert adjoint invalide"}, 400)',
 '    return',
 'try:',
 '    dest = ensure_zip(dest, job["workdir"] / ("adj_" + dest.name))',
 'except Exception as e:',
 '    self._json({"error": f"adjoint : {e}"}, 400)',
 '    return',
 'job_run(job, lambda: act_adjoint_zip(job, dest))',
])
# 4. helpers avant extract_zip_safe
i = next((k for k, l in enumerate(lines) if l.startswith("def extract_zip_safe(")), -1)
if i < 0:
    print("  [ÉCHEC] ancre introuvable : def extract_zip_safe"); ok = False
else:
    lines[i:i] = HELPERS.strip("\n").split("\n") + ["", ""]
    print("  [OK] fonctions ensure_zip / archive_kind ajoutées")

if not ok:
    print("  RIEN n'a été écrit : Compilus.py est intact."); sys.exit(2)

new = "\n".join(lines)
# 5. sélecteur de fichier côté page (optionnel)
n_acc = 0
for a in ('accept=".zip"', "accept='.zip'", 'accept=".zip,application/zip"'):
    if a in new:
        new = new.replace(a, 'accept=".zip,.tar,.tgz,.gz,.tar.gz,.tar.xz,.tar.bz2,.7z,.iso"'); n_acc += 1
print(f"  [OK] sélecteur de fichier élargi ({n_acc} endroit(s))" if n_acc else "  [info] pas d'attribut accept=.zip (rien à élargir)")

tmp = app.with_suffix(".py.tmp")
tmp.write_text(new, encoding="utf-8")
try:
    py_compile.compile(str(tmp), doraise=True)
except py_compile.PyCompileError as e:
    tmp.unlink(); print("  [ÉCHEC] syntaxe après patch, rien écrit :", e); sys.exit(3)

# [4/5] tests réels des fonctions ajoutées : attendu vs obtenu
ns = {"zipfile": zipfile, "shutil": shutil, "tempfile": tempfile, "Path": Path}
exec(HELPERS, ns)
w = Path(tempfile.mkdtemp(prefix="fixtest_"))
try:
    (w / "p/FORGE/src").mkdir(parents=True)
    (w / "p/FORGE/build.sh").write_text("echo ok\n"); os.chmod(w / "p/FORGE/build.sh", 0o755)
    (w / "p/FORGE/src/main.cpp").write_text("int main(){}\n")
    with tarfile.open(w / "a.tar.gz", "w:gz") as t: t.add(w / "p/FORGE", arcname="FORGE")
    zp = w / "a.zip"
    with zipfile.ZipFile(zp, "w") as z: z.write(w / "p/FORGE/build.sh", "FORGE/build.sh")
    (w / "bad.zip").write_bytes(bytes.fromhex("7c8e8613") + b"\0" * 64)
    with tarfile.open(w / "evil.tar.gz", "w:gz") as t:
        ti = tarfile.TarInfo("../evil.txt"); ti.size = 1; t.addfile(ti, io.BytesIO(b"x"))
    tests = []
    out = ns["ensure_zip"](w / "a.tar.gz", w / "j1")
    with zipfile.ZipFile(out) as z:
        names = sorted(z.namelist()); mode = (z.getinfo("FORGE/build.sh").external_attr >> 16) & 0o777
    tests.append(("tar.gz -> zip (fichiers)", "FORGE/build.sh" in names and "FORGE/src/main.cpp" in names))
    tests.append(("bit exécutable conservé", mode == 0o755))
    tests.append(("zip natif rendu tel quel", ns["ensure_zip"](zp, w / "j2") == zp))
    for nm, f in (("signature 7c8e8613 refusée", "bad.zip"), ("tar ../ refusé (zip-slip)", "evil.tar.gz")):
        try: ns["ensure_zip"](w / f, w / "j3"); tests.append((nm, False))
        except ValueError: tests.append((nm, True))
    tests.append(("nom FORGE-2.0.tar.gz -> FORGE-2.0", ns["strip_archive_ext"]("FORGE-2.0.tar.gz") == "FORGE-2.0"))
    allok = all(r for _, r in tests)
    for nm, r in tests: print(f"  [{'OK' if r else 'KO'}] test : {nm}")
finally:
    shutil.rmtree(w, ignore_errors=True)
if not allok:
    tmp.unlink(); print("  tests KO : rien écrit."); sys.exit(4)
os.replace(tmp, app)
print(f"  Compilus.py patché — {len(tests)}/{len(tests)} tests OK")
PYEOF
RC=$?
if [ $RC -ne 0 ]; then
  echo "  patch non appliqué (code $RC). Original intact, sauvegarde : $BK"; exit $RC
fi
rm -rf "$(dirname "$APP")/__pycache__"

echo "[5/5] Relance"
PIDS=$(pgrep -f '^python3 ([^ ]*/)?Compilus\.py' | grep -vx "$$")
if [ -n "$PIDS" ]; then kill -TERM $PIDS 2>/dev/null; sleep 1; echo "  ancienne instance Compilus arrêtée (PID $PIDS)"; fi
echo "  relance : python3 $APP   (retour arrière : cp \"$BK\" \"$APP\")"
cd "$(dirname "$APP")" && exec python3 "$APP"
