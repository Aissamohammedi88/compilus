#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
COMPILUS — app de compilation automatisée d'archives ZIP (5 étapes).

Utilisation :
    python3 Compilus.py                    → interface web locale (http://localhost:8765)
    python3 Compilus.py --zip mon.zip      → pipeline complet dans le terminal
    python3 Compilus.py --find FORGE       → chercher un zip sur la machine
    python3 Compilus.py --demo             → auto-test complet avec un zip de démo

Méthode (les 5 étapes) :
  [1/5] Prérequis : vérification des outils, rien n'est installé en cachette.
  [2/5] Archive : extraction en zone TEMPORAIRE, détection du vrai dossier
        racine via des fichiers repères (build.sh, Makefile, package.json,
        nexus.py…), même enfouie dans des sous-dossiers. Copie vers ~/<Nom> ;
        si le dossier existe déjà il est renommé <Nom>.ancien.<date>, jamais
        écrasé.
  [3/5] Compilation avec le système de build fourni par l'app (build.sh,
        Makefile, CMake, cargo, npm, compileall, g++…) — jamais inventé.
  [4/5] Validation : selftest lancé si présent ; verdict honnête, pas de
        faux « PASS ».
  [5/5] Lancement : premier port libre à partir de 3000, sans jamais tuer
        le processus qui occupe un port.

Garde-fous : pas de set -euo pipefail ni de exit brutal dans les scripts
générés, pas de pkill -9, pas de sed global à l'aveugle. Si le zip n'a pas
pu être lu, son contenu réel est affiché pour corriger d'après des faits.

Python standard uniquement : aucune dépendance à installer.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

VERSION = "1.0"
HOME = Path.home()
BASE_WORK = HOME / ".compilus" / "work"
PROJECT_BASE = str(HOME)  # dossier où sont copiés les projets compilés

# ------------------------------------------------------------------
# Tables de détection
# ------------------------------------------------------------------
# fichier repère -> (type de projet, priorité)
LANDMARKS = {
    "build.sh":          ("script maison (bash)", 100),
    "Makefile":          ("C/C++ (make)", 90),
    "makefile":          ("C/C++ (make)", 89),
    "CMakeLists.txt":    ("C/C++ (CMake)", 85),
    "Cargo.toml":        ("Rust (cargo)", 80),
    "package.json":      ("Node / JavaScript", 75),
    "nexus.py":          ("Python (nexus)", 72),
    "pyproject.toml":    ("Python (pyproject)", 70),
    "manage.py":         ("Python (Django)", 68),
    "app.py":            ("Python", 60),
    "main.py":           ("Python", 60),
    "server.py":         ("Python", 60),
    "Modelfile":         ("Agent Ollama", 50),
    "agent_config.json": ("Agent Ollama", 50),
}
JUNK_DIRS = {"node_modules", ".git", "__pycache__", "venv", ".venv",
             "dist", "build", ".idea", ".vscode", "site-packages", ".next",
             "__MACOSX"}

TOOLS = [
    ("unzip", "extraire les archives", "sudo apt install unzip"),
    ("python3", "Python (obligatoire)", "sudo apt install python3"),
    ("bash", "lancer build.sh", ""),
    ("curl", "téléchargements", "sudo apt install curl"),
    ("git", "clones / patchs", "sudo apt install git"),
    ("g++", "compilation C/C++", "sudo apt install g++"),
    ("make", "Makefile", "sudo apt install make"),
    ("cmake", "projets CMake", "sudo apt install cmake"),
    ("node", "applications Node.js", "sudo apt install nodejs npm"),
    ("npm", "paquets Node", "sudo apt install npm"),
    ("cargo", "projets Rust", "sudo apt install cargo"),
    ("ollama", "agents Ollama", "voir https://ollama.com"),
]

ZIP_MAX = 2 * 1024 ** 3  # 2 Go

# ------------------------------------------------------------------
# Petits utilitaires
# ------------------------------------------------------------------

def sanitize_name(nom: str) -> str:
    n = re.sub(r"[^A-Za-z0-9._-]+", "-", nom).strip("-.")
    return n or "projet"


def find_free_port(start: int = 3000, end: int | None = None) -> int:
    """Premier port libre à partir de `start` — ne tue jamais personne."""
    end = end or (start + 100)
    for p in range(start, end):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    raise RuntimeError(f"aucun port libre entre {start} et {end}")


def check_tools() -> list[dict]:
    out = []
    for name, role, hint in TOOLS:
        p = shutil.which(name)
        out.append({"name": name, "role": role, "ok": bool(p),
                    "path": p or "", "hint": hint})
    return out


def install_missing() -> None:
    """Étape 1 en mode terminal : installe SEULEMENT ce qui manque (apt)."""
    tools = check_tools()
    missing = [t["name"] for t in tools if not t["ok"]]
    if not missing:
        print("✓ tous les outils sont déjà présents")
        return
    print("outils manquants :", ", ".join(missing))
    apt_pkgs = {"unzip": "unzip", "python3": "python3", "curl": "curl",
                "git": "git", "g++": "g++", "make": "make", "cmake": "cmake",
                "node": "nodejs", "npm": "npm", "cargo": "cargo"}
    pkgs = [apt_pkgs[m] for m in missing if m in apt_pkgs]
    others = [m for m in missing if m not in apt_pkgs]
    if pkgs and shutil.which("apt-get"):
        cmd = ["sudo", "-n", "apt-get", "install", "-y"] + pkgs
        print("$", " ".join(shlex.quote(c) for c in cmd))
        try:
            subprocess.run(cmd, stdin=subprocess.DEVNULL)
        except Exception as e:
            print("!! installation automatique impossible :", e)
            print("   installez-les à la main :", " ".join(pkgs))
    elif pkgs:
        print("!! apt-get absent — installez à la main :", " ".join(pkgs))
    for m in others:
        t = next(t for t in tools if t["name"] == m)
        if t["hint"]:
            print(f"   {m} : {t['hint']}")


def find_zip_candidates(nom: str) -> list[dict]:
    """Cherche *nom*.zip dans Téléchargements, Downloads, Bureau, Desktop, $HOME."""
    dirs = []
    for d in ("Téléchargements", "Downloads", "Bureau", "Desktop"):
        p = HOME / d
        if p.is_dir():
            dirs.append(p)
    dirs += [HOME, Path.cwd()]
    needle = (nom or "").lower().strip()
    found, seen = [], set()
    for d in dirs:
        try:
            for p in sorted(d.glob("*.zip")):
                if needle and needle not in p.name.lower():
                    continue
                rp = p.resolve()
                if rp in seen:
                    continue
                seen.add(rp)
                st = p.stat()
                found.append({"path": str(p), "size": st.st_size,
                              "mtime": _dt.datetime.fromtimestamp(
                                  st.st_mtime).isoformat(timespec="minutes")})
        except OSError:
            pass
    return found[:50]


# ------------------------------------------------------------------
# Jobs (un job = une archive à compiler)
# ------------------------------------------------------------------

def new_job(nom: str, zip_path: Path | None) -> dict:
    jid = f"{_dt.datetime.now():%Y%m%d-%H%M%S}-{os.getpid():x}-{len(JOBS):x}"
    workdir = BASE_WORK / jid
    workdir.mkdir(parents=True, exist_ok=True)
    return {
        "id": jid, "nom": nom, "zip_path": zip_path,
        "workdir": workdir, "extract_dir": None, "project_dir": None,
        "detection": None, "validation": None, "tools": None,
        "steps": {"1": "pending", "2": "pending", "3": "pending",
                  "4": "pending", "5": "pending"},
        "logs": [], "lock": threading.RLock(), "proc": None,
        "port": None, "url": None, "busy": False, "error": None,
        "adjoints": [], "mirror": False, "base_dir": PROJECT_BASE,
        "created": _dt.datetime.now().isoformat(timespec="seconds"),
    }


JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()


def register(job: dict) -> None:
    with JOBS_LOCK:
        JOBS[job["id"]] = job


def job_log(job: dict, msg: str) -> None:
    line = f"[{_dt.datetime.now():%H:%M:%S}] {msg}"
    with job["lock"]:
        job["logs"].append(line)
    if job.get("mirror"):
        try:
            print(line)
        except Exception:
            pass


def job_run(job: dict, fn) -> tuple[bool, str]:
    """Lance fn() dans un thread ; un seul travail à la fois par job."""
    if job["busy"]:
        return False, "une opération est déjà en cours sur ce projet"
    job["busy"] = True

    def worker():
        try:
            fn()
        except Exception as e:  # jamais de crash silencieux
            job_log(job, f"!! erreur interne : {e}")
        finally:
            with job["lock"]:
                job["busy"] = False

    threading.Thread(target=worker, daemon=True).start()
    return True, ""


# ------------------------------------------------------------------
# Étape 2 : archive — extraction sûre, racine, normalisation
# ------------------------------------------------------------------

def extract_zip_safe(zip_path: Path, dest: Path, job: dict | None = None) -> list[str]:
    """Extraction en zone temporaire, protection zip-slip, entrées parasites filtrées."""
    def log(m):
        if job is not None:
            job_log(job, m)
        else:
            print(m)
    names = []
    with zipfile.ZipFile(zip_path) as z:
        dest_r = str(dest.resolve())
        for info in z.infolist():
            n = info.filename
            base = os.path.basename(n)
            if n.startswith("__MACOSX") or "/__MACOSX" in n or base in (".DS_Store", "Thumbs.db"):
                continue
            if not n.strip():
                continue
            target = (dest / n).resolve()
            if not str(target).startswith(dest_r):
                raise ValueError(f"entrée dangereuse dans le zip (zip-slip) : {n}")
            names.append(n)
        z.extractall(dest)
    log(f"   {len(names)} entrées extraites dans {dest}")
    return names


def _dir_depth(key: str) -> int:
    return 0 if key == "." else key.count("/") + 1


def find_project_root(extract_dir: Path, job: dict | None = None) -> Path:
    """Trouve la VRAIE racine grâce aux fichiers repères, même enfouie
    (ex. FORGE-2.0/ ou sumuxVm/ au fond du zip)."""
    def log(m):
        if job is not None:
            job_log(job, m)
        else:
            print(m)
    scores: dict[str, tuple[int, int]] = {}  # rel dir -> (score, nb repères)
    for dirpath, dirnames, filenames in os.walk(extract_dir):
        dirnames[:] = [d for d in dirnames
                       if d not in JUNK_DIRS and not d.startswith("__MACOSX")]
        rel = Path(dirpath).relative_to(extract_dir)
        key = "." if str(rel) == "." else str(rel)
        hits = [f for f in filenames if f in LANDMARKS]
        if hits:
            s, c = scores.get(key, (0, 0))
            scores[key] = (s + sum(LANDMARKS[f][1] for f in hits), c + len(hits))
    if scores:
        best_key, best_val = max(
            scores.items(),
            key=lambda kv: (kv[1][1], kv[1][0], -_dir_depth(kv[0])))
        root = extract_dir if best_key == "." else extract_dir / best_key
        log(f"   racine repérée via fichiers témoins ({best_val[1]}) : "
            f"{'racine du zip' if best_key == '.' else best_key}")
        return root
    # fallback : un seul dossier à la racine du zip
    try:
        children = list(extract_dir.iterdir())
    except OSError:
        children = []
    dirs = [c for c in children if c.is_dir()]
    if len(dirs) == 1 and len(children) == 1:
        log(f"   aucun fichier repère trouvé ; un seul dossier racine dans le zip : {dirs[0].name}")
        return dirs[0]
    log("   aucun fichier repère trouvé ; la racine du zip sert de racine de projet")
    return extract_dir


def make_tree(root: Path, limit: int = 300) -> list[str]:
    """Mini-arborescence (3 niveaux) pour l'interface — on MONTRE le contenu."""
    out: list[str] = []
    n = 0

    def walk(d: Path, prefix: str, depth: int):
        nonlocal n
        if depth > 3 or n >= limit:
            return
        try:
            entries = sorted(d.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
        except OSError:
            return
        for p in entries:
            if n >= limit:
                out.append("…  (tronqué)")
                return
            if p.name in (".DS_Store", "Thumbs.db") or p.name.startswith("__MACOSX"):
                continue
            if p.is_dir():
                if p.name in JUNK_DIRS:
                    continue
                out.append(prefix + p.name + "/")
                n += 1
                walk(p, prefix + "    ", depth + 1)
            else:
                try:
                    sz = p.stat().st_size
                except OSError:
                    sz = 0
                out.append(f"{prefix}{p.name}   ({sz} o)")
                n += 1
    walk(root, "", 0)
    return out


# ------------------------------------------------------------------
# Détection du type de projet et des cibles de compilation
# ------------------------------------------------------------------

def detect_project(root: Path) -> dict:
    det = {"root": str(root), "landmarks": [], "targets": [], "entries": [],
           "type": "inconnu", "entry": None, "selftest": None,
           "selftest_cmd": None, "url_hint": False, "tree": []}
    try:
        present = {p.name for p in root.iterdir() if p.is_file()}
    except OSError:
        present = set()
    det["landmarks"] = sorted(n for n in present if n in LANDMARKS)
    if det["landmarks"]:
        det["type"] = LANDMARKS[max(det["landmarks"],
                                    key=lambda n: LANDMARKS[n][1])][0]

    all_files = [p for p in root.rglob("*")
                 if p.is_file() and not any(x in JUNK_DIRS for x in p.parts)]
    py_root = sorted(p for p in all_files if p.suffix == ".py" and p.parent == root)
    cpp = sorted(p for p in all_files if p.suffix in (".cpp", ".cc", ".cxx"))
    conly = sorted(p for p in all_files if p.suffix == ".c")
    iso = [p for p in all_files if p.suffix.lower() in (".iso", ".img")]

    scripts = {}
    if "package.json" in present:
        try:
            scripts = (json.loads((root / "package.json")
                       .read_text(encoding="utf-8", errors="replace"))
                       .get("scripts") or {})
        except Exception:
            scripts = {}

    cpu = str(os.cpu_count() or 4)

    def add(tid, label, steps, note=""):
        det["targets"].append({"id": tid, "label": label,
                               "steps": steps, "note": note})

    # Cibles dans l'ordre de priorité — la 1re est la recommandée
    if "build.sh" in present:
        add("build.sh", "build.sh — script maison de l'app",
            [["bash", "build.sh"]])
    if "Makefile" in present or "makefile" in present:
        add("make", "Makefile — make -j$(nproc)", [["make", "-j", cpu]])
    if "CMakeLists.txt" in present:
        add("cmake", "CMakeLists.txt — cmake + cmake --build",
            [["cmake", "-S", ".", "-B", "build"],
             ["cmake", "--build", "build", "-j", cpu]])
    if "Cargo.toml" in present:
        add("cargo", "Cargo.toml — cargo build --release",
            [["cargo", "build", "--release"]])
    if "package.json" in present:
        steps = []
        if not (root / "node_modules").exists():
            steps.append(["npm", "install"])
        if "build" in scripts:
            steps.append(["npm", "run", "build"])
        note = "" if "build" in scripts else "aucun script build dans package.json — npm install seul"
        add("npm", "package.json — npm install + npm run build", steps, note)
    if py_root or "pyproject.toml" in present:
        add("compileall", "Python — python3 -m compileall",
            [[sys.executable, "-m", "compileall", "-q", "."]])
    if cpp or conly:
        srcs = [str(p.relative_to(root)) for p in (cpp + conly)][:50]
        mains = [s for s in srcs
                 if Path(s).stem.lower() in ("main", "app", "server")] or srcs
        det["entries"] = srcs
        add("g++",
            "C/C++ — g++ (" + ", ".join(srcs[:3]) + ("…" if len(srcs) > 3 else "") + ")",
            None, "c++23 puis repli c++20 / c++17 — binaire : app_compilus")
        det["targets"][-1]["srcs"] = srcs
        det["targets"][-1]["main"] = mains[0]
    if "Modelfile" in present or "agent_config.json" in present:
        add("ollama", "Agent Ollama — Modelfile / agent_config.json", None,
            "non compilable ici : ollama create <nom> -f Modelfile (voir README du projet)")
    if iso:
        add("iso", "Image OS — " + iso[0].name, None,
            "lancer avec QEMU : qemu-system-x86_64 -m 2G -cdrom " + iso[0].name)
    if not det["targets"]:
        add("none", "aucun système de build reconnu", None,
            "voir l'arborescence : le README du projet indique sans doute comment compiler")

    # point d'entrée pour le lancement (étape 5)
    for name in ("app.py", "main.py", "server.py", "manage.py", "run.py", "start.py"):
        if name in present:
            det["entries"].append(name)
            if det["entry"] is None:
                det["entry"] = name
    if det["entry"] is None and py_root:
        det["entry"] = py_root[0].name

    # selftest pour la validation (étape 4)
    for name in ("selftest.py", "self_test.py", "run_selftest.py", "test_selftest.py"):
        if name in present:
            det["selftest"] = name
            det["selftest_cmd"] = [sys.executable, name]
            break
    if det["selftest"] is None:
        cands = [p.name for p in py_root
                 if "selftest" in p.name.lower() or "self_test" in p.name.lower()]
        if cands:
            det["selftest"] = cands[0]
            det["selftest_cmd"] = [sys.executable, cands[0]]
    if det["selftest"] is None and "test" in scripts:
        det["selftest"] = "npm test"
        det["selftest_cmd"] = ["npm", "test"]
    if det["selftest"] is None and ("Makefile" in present or "makefile" in present):
        try:
            mk = (root / "Makefile").read_text(encoding="utf-8", errors="replace")
            if re.search(r"(?m)^test\s*:", mk):
                det["selftest"] = "make test"
                det["selftest_cmd"] = ["make", "test"]
        except OSError:
            pass
    if det["selftest"] is None and ((root / "tests").is_dir() or (root / "test").is_dir()):
        det["selftest"] = "pytest (dossier tests/)"
        det["selftest_cmd"] = [sys.executable, "-m", "pytest", "-q"]

    # l'app est-elle une app web ?
    if det["entry"]:
        try:
            txt = (root / det["entry"]).read_text(encoding="utf-8", errors="replace")[:200000]
            det["url_hint"] = bool(re.search(
                r"http\.server|HTTPServer|flask|Flask|fastapi|FastAPI|uvicorn|sanic|django|aiohttp|bottle|tornado",
                txt))
        except OSError:
            pass
    det["tree"] = make_tree(root)
    return det


# ------------------------------------------------------------------
# Étape 2 : préparation du projet (~/<Nom>, renommage .ancien.<date>)
# ------------------------------------------------------------------

def prepare_project(job: dict) -> bool:
    ex = job["workdir"] / "extract"
    ex.mkdir(exist_ok=True)
    job_log(job, f"[2/5] Archive « {job['zip_path'].name} » — extraction en zone temporaire : {ex}")
    try:
        with zipfile.ZipFile(job["zip_path"]) as z:
            z.testzip()  # intégrité rapide
        extract_zip_safe(job["zip_path"], ex, job)
    except Exception as e:
        job["steps"]["2"] = "fail"
        job["error"] = str(e)
        job_log(job, f"!! extraction impossible : {e}")
        job_log(job, "   contenu du zip, tel qu'il est (pour corriger d'après des faits) :")
        try:
            with zipfile.ZipFile(job["zip_path"]) as z:
                for i in z.infolist()[:80]:
                    job_log(job, f"   - {i.filename} ({i.file_size} o)")
        except Exception:
            job_log(job, "   (le fichier n'est pas un zip lisible)")
        return False

    root = find_project_root(ex, job)
    det = detect_project(root)
    job["detection"] = det
    job["extract_dir"] = str(ex)
    job_log(job, f"   type détecté : {det['type']} ; cibles : "
                 f"{', '.join(t['id'] for t in det['targets'])}")

    base = Path(job["base_dir"])
    base.mkdir(parents=True, exist_ok=True)
    nom = sanitize_name(job["nom"])
    proj = base / nom
    if proj.exists():
        ts = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        anc = Path(f"{proj}.ancien.{ts}")
        k = 1
        while anc.exists():
            anc = Path(f"{proj}.ancien.{ts}-{k}")
            k += 1
        os.rename(proj, anc)
        job_log(job, f"   « {proj} » existait déjà → renommé « {anc.name} » (rien n'est écrasé)")
    shutil.copytree(root, proj)
    job["project_dir"] = str(proj)
    job_log(job, f"   projet prêt : {proj}")
    job["steps"]["2"] = "done"
    return True


# ------------------------------------------------------------------
# Exécution de commandes avec journal en direct
# ------------------------------------------------------------------

def run_steps(job: dict, steps: list[list[str]], cwd: Path,
              timeout: int = 1800, echo: bool = True) -> tuple[bool, int, list[str]]:
    """Lance chaque commande, flux de sortie en direct dans le journal.
    stdin fermé (pas de question interactive qui bloque), timeout surveillé."""
    all_lines: list[str] = []
    for argv in steps:
        if echo:
            job_log(job, "$ " + " ".join(shlex.quote(a) for a in argv)
                    + f"   (cwd={cwd})")
        try:
            proc = subprocess.Popen(
                argv, cwd=str(cwd), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, errors="replace", bufsize=1,
                start_new_session=True)
        except FileNotFoundError:
            job_log(job, f"!! commande introuvable : {argv[0]} — installez-la (étape 1)")
            return False, 127, all_lines
        except Exception as e:
            job_log(job, f"!! impossible de lancer {argv[0]} : {e}")
            return False, 126, all_lines

        def watchdog():
            t0 = time.time()
            while time.time() - t0 < timeout and proc.poll() is None:
                time.sleep(1.0)
            if proc.poll() is None:
                job_log(job, f"!! timeout après {timeout}s — SIGTERM au processus de build")
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except Exception:
                    proc.terminate()

        threading.Thread(target=watchdog, daemon=True).start()
        lines = []
        for line in proc.stdout:
            line = line.rstrip()
            lines.append(line)
            job_log(job, "  " + line)
        code = proc.wait()
        all_lines.extend(lines)
        if code != 0:
            job_log(job, f"!! commande échouée (code de sortie {code})")
            return False, code, all_lines
    return True, 0, all_lines


# ------------------------------------------------------------------
# Option : dossiers adjoints
# ------------------------------------------------------------------

def apply_adjoints(job: dict, paths: list[str]) -> None:
    if not job.get("project_dir"):
        job_log(job, "!! préparez d'abord l'archive (étape 2) avant d'ajouter des dossiers")
        return
    root = Path(job["project_dir"])
    for raw in paths:
        s = (raw or "").strip()
        if not s:
            continue
        src = Path(s).expanduser()
        if not src.exists():
            job_log(job, f"!! dossier adjoint introuvable : {s} — ignoré (je n'invente rien)")
            continue
        if src.is_dir():
            dest = root / src.name
            shutil.copytree(src, dest, dirs_exist_ok=True)
            job_log(job, f"✓ dossier adjoint « {src.name} » copié → {dest}")
        else:
            shutil.copy2(src, root / src.name)
            job_log(job, f"✓ fichier adjoint « {src.name} » copié → racine du projet")
        job["adjoints"].append({"type": "dossier" if src.is_dir() else "fichier",
                                "src": str(src)})


def act_adjoints(job: dict, paths: list[str]) -> None:
    apply_adjoints(job, paths)


def act_adjoint_zip(job: dict, zpath: Path) -> None:
    if not job.get("project_dir"):
        job_log(job, "!! préparez d'abord l'archive (étape 2)")
        return
    tmp = Path(tempfile.mkdtemp(prefix="compilus_adjoint_"))
    try:
        job_log(job, f"[adjoint] fusion du zip « {zpath.name} » dans le projet")
        extract_zip_safe(zpath, tmp, job)
        src = find_project_root(tmp, job)
        shutil.copytree(src, Path(job["project_dir"]), dirs_exist_ok=True)
        job["adjoints"].append({"type": "zip", "src": str(zpath)})
        job_log(job, f"✓ contenu du zip adjoint fusionné → {job['project_dir']}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------
# Étape 3 : compilation selon ce que contient l'archive
# ------------------------------------------------------------------

def build_gxx(job: dict, tgt: dict, main_file: str | None) -> bool:
    root = Path(job["project_dir"])
    srcs = [main_file] if main_file else tgt["srcs"]
    srcs = [s for s in srcs if (root / s).exists()]
    if not srcs:
        job_log(job, "!! aucune source C/C++ à compiler")
        return False
    for std in ("c++23", "c++20", "c++17"):
        argv = ["g++", f"-std={std}", "-O2", "-Wall"] + srcs + ["-o", "app_compilus"]
        job_log(job, "$ " + " ".join(shlex.quote(a) for a in argv) + f"   (cwd={root})")
        ok, _code, _ = run_steps(job, [argv], root, timeout=1800, echo=False)
        if ok:
            job_log(job, f"✓ binaire « app_compilus » produit (standard {std})")
            return True
        job_log(job, f"… échec avec {std}" +
                ("" if std != "c++17" else " — g++ a échoué sur toutes les normes"))
    return False


def build_dispatch(job: dict, target_id: str | None = None,
                   main_file: str | None = None) -> str:
    """Renvoie 'done', 'fail' ou 'skip' — jamais de faux succès."""
    if not job.get("project_dir"):
        job_log(job, "!! compilez d'abord l'archive (étape 2)")
        job["steps"]["3"] = "fail"
        return "fail"
    det = job["detection"] or {}
    tgts = det.get("targets") or []
    tgt = (next((t for t in tgts if t["id"] == target_id), None)
           if target_id else (tgts[0] if tgts else None))
    if tgt is None:
        job_log(job, "!! cible inconnue — choisissez-en une dans la liste détectée")
        job["steps"]["3"] = "fail"
        return "fail"
    job["steps"]["3"] = "running"
    job["choosen_target"] = tgt["id"]
    job_log(job, f"[3/5] Compilation — cible choisie : {tgt['label']}")
    if tgt.get("note"):
        job_log(job, f"   ℹ {tgt['note']}")
    if tgt["id"] in ("ollama", "iso", "none"):
        job_log(job, "   cette cible n'est pas compilable automatiquement — étape marquée SANS OBJET")
        job["steps"]["3"] = "skip"
        return "skip"
    ok = False
    if tgt["id"] == "g++":
        ok = build_gxx(job, tgt, main_file)
    elif tgt["steps"]:
        ok, _code, _ = run_steps(job, tgt["steps"], Path(job["project_dir"]), timeout=1800)
    job["steps"]["3"] = "done" if ok else "fail"
    if ok:
        job_log(job, "✓ compilation terminée")
    else:
        job_log(job, "!! compilation échouée — les messages ci-dessus montrent la vraie erreur")
    return job["steps"]["3"]


# ------------------------------------------------------------------
# Étape 4 : validation (selftest) — verdict honnête
# ------------------------------------------------------------------

PASS_WORDS = ("PASS", "OK", "SUCCESS", "ALL TESTS", "RÉUSSI", "REUSSI")
FAIL_WORDS = ("FAIL", "ÉCHEC", "ECHEC", "TRACEBACK", "ASSERTIONERROR")


def run_validation(job: dict) -> dict:
    det = job["detection"] or {}
    cmd = det.get("selftest_cmd")
    if not cmd:
        job_log(job, "[4/5] Aucun selftest détecté dans le projet — validation ignorée (pas de faux « PASS »)")
        return {"status": "skip", "verdict": "SANS TEST", "exit": None}
    job_log(job, f"[4/5] Validation — selftest détecté : {det['selftest']}")
    ok, code, lines = run_steps(job, [cmd], Path(job["project_dir"]), timeout=900)
    up_lines = [l.upper() for l in lines]
    nfail = sum(1 for l in up_lines if any(w in l for w in FAIL_WORDS))
    npass = sum(1 for l in up_lines if any(w in l for w in PASS_WORDS))
    if code != 0 or nfail > 0:
        verdict = "FAIL"
    elif npass > 0:
        verdict = "PASS"
    else:
        verdict = "PASS (code 0, sans marqueur explicite — à lire soi-même)"
    job_log(job, f"   verdict validation : {verdict} (code de sortie {code}, "
                 f"{npass} ligne(s) positive(s), {nfail} négative(s))")
    return {"status": "done", "verdict": verdict, "exit": code}


# ------------------------------------------------------------------
# Étape 5 : lancement — premier port libre, rien n'est tué
# ------------------------------------------------------------------

def launch_app(job: dict, port: int | None = None) -> str:
    root = Path(job["project_dir"])
    det = job["detection"] or {}
    port = int(port) if port else find_free_port(3000)
    job["port"] = port

    pkg_scripts = {}
    pkg = root / "package.json"
    if pkg.exists():
        try:
            pkg_scripts = (json.loads(pkg.read_text(encoding="utf-8",
                           errors="replace")).get("scripts") or {})
        except Exception:
            pkg_scripts = {}
    binp = root / "app_compilus"
    if not binp.exists() and (root / "dist" / "app_compilus").exists():
        binp = root / "dist" / "app_compilus"

    cmd, url = None, None
    if "start" in pkg_scripts:
        cmd, url = ["npm", "start"], f"http://localhost:{port}"
    elif binp.exists() and os.access(binp, os.X_OK):
        cmd = [str(binp)]
    elif det.get("entry"):
        entry = det["entry"]
        if entry == "manage.py":
            cmd = [sys.executable, "manage.py", "runserver", f"127.0.0.1:{port}"]
            url = f"http://localhost:{port}"
        else:
            cmd = [sys.executable, entry]
            if det.get("url_hint"):
                url = f"http://localhost:{port}"

    if cmd is None:
        job_log(job, "[5/5] Mode de lancement inconnu — voir le README du projet. "
                     f"Rien n'est lancé ; le projet compilé reste dans {root}")
        return "skip"

    env = dict(os.environ)
    env["PORT"] = str(port)
    env["HOST"] = "127.0.0.1"
    env["FLASK_RUN_PORT"] = str(port)
    job_log(job, f"[5/5] Lancement — port {port} (premier port libre ≥ 3000 ; "
                 "le processus qui occupe un port n'est JAMAIS tué)")
    job_log(job, "$ " + " ".join(shlex.quote(a) for a in cmd) + f"   (cwd={root})")
    try:
        logfile = open(job["workdir"] / "run.log", "ab")
        proc = subprocess.Popen(cmd, cwd=str(root), stdout=logfile,
                                stderr=subprocess.STDOUT, env=env,
                                stdin=subprocess.DEVNULL, start_new_session=True)
    except Exception as e:
        job_log(job, f"!! lancement impossible : {e}")
        return "fail"
    job["proc"] = proc
    time.sleep(2.0)
    if proc.poll() is not None:
        job_log(job, f"!! le processus s'est arrêté immédiatement (code {proc.returncode})")
        job_log(job, "   dernières lignes de run.log :")
        try:
            tail = (job["workdir"] / "run.log").read_text(errors="replace").strip().splitlines()[-12:]
            for l in tail:
                job_log(job, "   | " + l)
        except OSError:
            pass
        return "fail"
    if url:
        online = False
        for _ in range(6):
            try:
                with urllib.request.urlopen(url, timeout=1) as r:
                    online = (r.status == 200)
                    break
            except Exception:
                time.sleep(0.8)
        if online:
            job["url"] = url
            job_log(job, f"✓ app en ligne : {url}")
        else:
            job_log(job, f"ℹ processus démarré, mais rien ne répond encore sur {url} "
                         "(peut être une app non web)")
    else:
        job["url"] = None
        job_log(job, "✓ processus lancé en arrière-plan (app non web — sortie dans run.log)")
    return "done"


def stop_app(job: dict) -> None:
    proc = job.get("proc")
    if not proc or proc.poll() is not None:
        job_log(job, "ℹ aucun process lancé par Compilus à arrêter")
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            # secours UNIQUEMENT sur le process que Compilus a lui-même lancé
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            proc.wait(timeout=5)
        job_log(job, "■ processus Compilus arrêté (SIGTERM d'abord, jamais de pkill global)")
    except (ProcessLookupError, PermissionError) as e:
        job_log(job, f"ℹ arrêt : {e}")
    job["proc"] = None


# ------------------------------------------------------------------
# Actions pilotées par l'interface (1 seule à la fois par job)
# ------------------------------------------------------------------

def act_prepare(job: dict) -> None:
    job["steps"]["1"] = "running"
    job["tools"] = check_tools()
    miss = [t["name"] for t in job["tools"] if not t["ok"]]
    msg = f"[1/5] Prérequis — {len(job['tools']) - len(miss)}/{len(job['tools'])} outils présents"
    if miss:
        msg += " ; manquants : " + ", ".join(miss) + " (consignes dans l'onglet 1)"
    job_log(job, msg)
    job["steps"]["1"] = "done"
    job["steps"]["2"] = "running"
    if not prepare_project(job) and job["steps"]["2"] == "running":
        job["steps"]["2"] = "fail"


def act_build(job: dict, target_id: str | None, main_file: str | None) -> None:
    build_dispatch(job, target_id, main_file)


def act_validate(job: dict) -> None:
    if not job.get("project_dir"):
        job_log(job, "!! préparez d'abord l'archive (étape 2)")
        job["steps"]["4"] = "fail"
        return
    job["steps"]["4"] = "running"
    res = run_validation(job)
    job["validation"] = res
    job["steps"]["4"] = res.get("status", "fail") if res.get("status") != "fail" else "fail"


def act_launch(job: dict, port: int | None) -> None:
    if not job.get("project_dir"):
        job_log(job, "!! préparez d'abord l'archive (étape 2)")
        job["steps"]["5"] = "fail"
        return
    job["steps"]["5"] = "running"
    r = launch_app(job, port)
    job["steps"]["5"] = r if r in ("skip", "fail") else "done"


# ------------------------------------------------------------------
# Export du script .sh (à coller dans un fichier, jamais dans le terminal)
# ------------------------------------------------------------------

def build_script(job: dict) -> str:
    nom = sanitize_name(job["nom"])
    det = job["detection"] or {}
    proj = job.get("project_dir") or f"$HOME/{nom}"
    root_rel = "."
    if det.get("root") and job.get("extract_dir"):
        try:
            root_rel = str(Path(det["root"]).relative_to(job["extract_dir"]))
        except ValueError:
            root_rel = "."
    L = [
        "#!/usr/bin/env bash",
        "# ============================================================",
        f"# COMPILUS {VERSION} — script de compilation pour « {job['nom']} »",
        f"# généré le {_dt.datetime.now():%Y-%m-%d %H:%M}",
        f"# à lancer avec :  bash compilus_{nom}.sh   (pas dans le terminal directement)",
        "# Garde-fous : pas de set -euo pipefail, pas de exit brutal,",
        "#             pas de pkill -9, pas de sed global à l'aveugle.",
        "# ============================================================",
        f'NOM="{nom}"',
        f'PROJET="{proj}"',
        f'ZIP="{job["zip_path"]}"',
        "",
        'etape() { echo ""; echo "=== $1 ==="; }',
        "",
        'etape "1/5 Prérequis"',
        'command -v unzip >/dev/null 2>&1 || echo "ℹ unzip absent : sudo apt install unzip"',
        'command -v python3 >/dev/null 2>&1 || echo "ℹ python3 absent : sudo apt install python3"',
        "",
        'etape "2/5 Archive → $PROJET"',
        'if [ -d "$PROJET" ]; then',
        '  echo "ℹ $PROJET existe déjà — rien n\'est écrasé."',
        '  echo "  Pour repartir de zéro : mv \"$PROJET\" \"$PROJET.ancien.$(date +%Y%m%d-%H%M%S)\""',
        "else",
        '  TMP="$(mktemp -d)"',
        '  unzip -q "$ZIP" -d "$TMP"',
        f'  CP_ROOT="$TMP/{root_rel}"',
        '  mkdir -p "$(dirname "$PROJET")"',
        '  cp -r "$CP_ROOT" "$PROJET"',
        '  rm -rf "$TMP"',
        '  echo "✓ projet copié dans $PROJET"',
        "fi",
    ]
    for a in job.get("adjoints", []):
        L.append(f'# adjoint : {a["type"]} {a["src"]}')
    tgt = None
    tgts = det.get("targets") or []
    tid = job.get("choosen_target")
    tgt = next((t for t in tgts if t["id"] == tid), None) or (tgts[0] if tgts else None)
    L += ["", f'etape "3/5 Compilation (cible : {tgt["id"] if tgt else "?"})"',
          'cd "$PROJET" || true']
    if tgt and tgt.get("steps"):
        for st in tgt["steps"]:
            L.append(" ".join(shlex.quote(a) for a in st))
    elif tgt:
        L.append(f'echo "ℹ {tgt.get("note", "cible non automatisable")}"')
    else:
        L.append('echo "ℹ aucune cible détectée — voir le README du projet"')
    L += ["", 'etape "4/5 Validation"']
    if det.get("selftest_cmd"):
        L.append(" ".join(shlex.quote(a) for a in det["selftest_cmd"]) +
                 ' || echo "!! validation échouée — voir les messages au-dessus"')
    else:
        L.append('echo "ℹ aucun selftest dans le projet — pas de faux PASS"')
    L += ["", 'etape "5/5 Lancement"',
          'PORT="$(python3 -c \'import socket;s=socket.socket();'
          'print(next(p for p in range(3000,3100) if not s.connect_ex(("127.0.0.1",p))))\' 2>/dev/null || echo 3000)"',
          'echo "ℹ premier port libre détecté : $PORT"',
          'echo "ℹ lancez ensuite : cd \\"$PROJET\\" && PORT=\\"$PORT\\" <commande de l\'app>"',
          'echo ""', 'echo "=== fin du script Compilus — rien n\'a été forcé, rien n\'a été tué ==="']
    return "\n".join(L) + "\n"


# ------------------------------------------------------------------
# Zip de démo (pour l'auto-test et pour essayer l'app)
# ------------------------------------------------------------------

DEMO_APP_PY = '''import os
from http.server import BaseHTTPRequestHandler, HTTPServer


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"Compilus demo OK - FORGE-DEMO 2.0\\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "3000"))
    print("FORGE-DEMO en ecoute sur http://localhost:" + str(port))
    HTTPServer(("127.0.0.1", port), H).serve_forever()
'''

DEMO_SELFTEST_PY = '''import pathlib
import sys

need = ["build.sh", "app.py", "nexus.py", "modules/extra.py"]
ok = True
for n in need:
    if not pathlib.Path(n).exists():
        print("SELFTEST FAIL: " + n + " manquant")
        ok = False
print("SELFTEST: PASS (3/3 verifications)" if ok else "SELFTEST: FAIL")
sys.exit(0 if ok else 1)
'''


def make_demo_zip(dest_dir: Path) -> Path:
    src = dest_dir / "src"
    root = src / "FORGE-DEMO-2.0"
    (root / "modules").mkdir(parents=True, exist_ok=True)
    (root / "nexus.py").write_text(
        '"""NEXUS — fichier repère de la plateforme de démo."""\nVERSION = "2.0"\n',
        encoding="utf-8")
    (root / "modules" / "extra.py").write_text(
        "def bonus():\n    return 42\n", encoding="utf-8")
    (root / "build.sh").write_text(
        '#!/usr/bin/env bash\necho "[build.sh] compilation de la plateforme de démo..."\n'
        'mkdir -p dist\ncp app.py nexus.py dist/\necho "[build.sh] BUILD OK"\n',
        encoding="utf-8")
    (root / "app.py").write_text(DEMO_APP_PY, encoding="utf-8")
    (root / "selftest.py").write_text(DEMO_SELFTEST_PY, encoding="utf-8")
    (root / "README.md").write_text(
        "# FORGE-DEMO 2.0\n\nPlateforme d'exemple pour tester Compilus :\n"
        "`bash build.sh` puis `python3 selftest.py` puis `PORT=3000 python3 app.py`\n",
        encoding="utf-8")
    zpath = dest_dir / "FORGE-DEMO.zip"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(root.rglob("*")):
            if p.is_file():
                zi = zipfile.ZipInfo(str(p.relative_to(src)),
                                     date_time=_dt.datetime.now().timetuple()[:6])
                zi.external_attr = ((0o755 if p.suffix == ".sh" else 0o644) << 16)
                z.writestr(zi, p.read_bytes())
    return zpath


# ------------------------------------------------------------------
# Mode terminal : pipeline complet sur un zip
# ------------------------------------------------------------------

def run_cli(args) -> int:
    zpath = Path(args.zip).expanduser()
    nom = zpath.stem
    if not zpath.exists():
        found = find_zip_candidates(nom)
        if not found:
            print(f"!! « {args.zip} » introuvable, et aucun zip « {nom} » "
                  "dans Téléchargements, Downloads, Bureau, Desktop, $HOME")
            return 1
        zpath = Path(found[0]["path"])
        print(f"→ zip trouvé : {zpath}")
    job = new_job(sanitize_name(nom), zpath)
    job["base_dir"] = str(Path(args.dir).expanduser() if args.dir else HOME)
    job["mirror"] = True
    register(job)
    act_prepare(job)
    if job["steps"]["2"] != "done":
        return 1
    det = job["detection"]
    print("→ cibles détectées :")
    for t in det["targets"]:
        print(f"   - {t['id']} : {t['label']}")
    if args.adjoint:
        act_adjoints(job, args.adjoint)
    target = args.cible or det["targets"][0]["id"]
    print(f"→ cible choisie : {target}")
    build_dispatch(job, target, None)
    act_validate(job)
    if not args.no_run:
        act_launch(job, args.port)
    print("\n=== RÉSUMÉ COMPILUS ===")
    labels = {"1": "prérequis", "2": "archive", "3": "compilation",
              "4": "validation", "5": "lancement"}
    for n in "12345":
        print(f"   étape {n} ({labels[n]}) : {job['steps'][n]}")
    print(f"   projet : {job.get('project_dir')}")
    if job.get("url"):
        print(f"   URL : {job['url']}")
    return 0 if job["steps"]["3"] in ("done", "skip") else 1


def run_demo() -> int:
    print(f"COMPILUS {VERSION} — auto-test complet (zip de démo, zone temporaire)")
    tmp = Path(tempfile.mkdtemp(prefix="compilus_demo_"))
    zp = make_demo_zip(tmp)
    print(f"zip de démo : {zp}")
    job = new_job("FORGE-DEMO", zp)
    job["base_dir"] = str(tmp / "home")
    job["mirror"] = True
    register(job)
    act_prepare(job)
    ok2 = job["steps"]["2"] == "done"
    if ok2:
        det = job["detection"]
        print("→ racine :", det["root"])
        print("→ cibles :", ", ".join(t["id"] for t in det["targets"]))
        build_dispatch(job, None, None)
        res4 = run_validation(job)
        job["validation"] = res4
        act_launch(job, None)
    url_ok = False
    if job.get("url"):
        try:
            with urllib.request.urlopen(job["url"], timeout=2) as r:
                url_ok = b"Compilus demo OK" in r.read()
        except Exception:
            pass
    if job.get("proc"):
        stop_app(job)
    checks = [
        ("étape 2 — extraction + racine", ok2 and job["steps"]["2"] == "done"),
        ("étape 3 — compilation build.sh", job["steps"]["3"] == "done"),
        ("étape 4 — validation PASS", str((job.get("validation") or {}).get("verdict", "")).startswith("PASS")),
        ("étape 5 — lancement HTTP + réponse", url_ok),
    ]
    allok = all(v for _, v in checks)
    print("\n=== RÉSUMÉ DE L'AUTO-TEST ===")
    for n, v in checks:
        print(f"   [{'PASS' if v else 'FAIL'}] {n}")
    print("AUTO-TEST :", "PASS — Compilus est prêt" if allok else "FAIL — voir les logs ci-dessus")
    shutil.rmtree(tmp, ignore_errors=True)
    return 0 if allok else 1


# ------------------------------------------------------------------
# Interface web locale (127.0.0.1 uniquement)
# ------------------------------------------------------------------
HTML_PAGE = r"""<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Compilus — compilateur d'archives ZIP</title>
<style>
:root{--bg:#0b0f17;--pan:#121826;--pan2:#0e1420;--txt:#e6ecf5;--mut:#8b98ad;--acc:#6d8cff;--acc2:#37d4c0;--ok:#3ecf8e;--bad:#ff5f6d;--warn:#ffc861;--line:#1f2a3d}
*{box-sizing:border-box}
body{margin:0;background:radial-gradient(1200px 600px at 80% -10%,#16203a 0%,var(--bg) 55%);color:var(--txt);font:15px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
header{display:flex;flex-wrap:wrap;gap:.4rem 1rem;align-items:baseline;padding:clamp(14px,3vw,26px) clamp(14px,4vw,40px) 4px}
h1{font-size:clamp(1.4rem,4vw,2.1rem);margin:0;letter-spacing:.05em}
h1 .logo{background:linear-gradient(90deg,var(--acc),var(--acc2));-webkit-background-clip:text;background-clip:text;color:transparent}
header .tag{color:var(--mut);font-size:.88rem}
main{display:grid;grid-template-columns:240px minmax(0,1fr);gap:clamp(12px,2vw,24px);padding:clamp(10px,2vw,20px) clamp(14px,4vw,40px) 60px;max-width:1400px;margin:0 auto}
main>section{min-width:0}
@media(max-width:880px){main{grid-template-columns:minmax(0,1fr)}}
.steps{display:flex;flex-direction:column;gap:10px;position:sticky;top:14px;align-self:start;min-width:0}
@media(max-width:880px){.steps{flex-direction:row;overflow-x:auto;position:static;padding-bottom:6px;min-width:0}}
.step{background:var(--pan);border:1px solid var(--line);border-radius:12px;padding:10px 12px;cursor:pointer;display:flex;gap:10px;align-items:center;flex:none;min-width:150px}
.step:hover{border-color:var(--acc)}
.dot{width:12px;height:12px;border-radius:50%;flex:none;background:#2a3550}
.step[data-st=done] .dot{background:var(--ok)}
.step[data-st=running] .dot{background:var(--warn);animation:pulse 1s infinite}
.step[data-st=fail] .dot{background:var(--bad)}
.step[data-st=skip] .dot{background:#4a5670}
@keyframes pulse{50%{opacity:.3}}
.step b{font-size:.9rem;font-weight:600}
.card{background:var(--pan);border:1px solid var(--line);border-radius:14px;padding:clamp(14px,2.5vw,22px);margin-bottom:18px;min-width:0}
.card h2{margin:0 0 6px;font-size:1.05rem}
.card .sub{color:var(--mut);font-size:.87rem;margin:0 0 14px}
.row{display:flex;flex-wrap:wrap;gap:10px;align-items:center}
button{background:linear-gradient(90deg,var(--acc),#5566d8);color:#fff;border:0;border-radius:10px;padding:9px 16px;font-weight:600;font-size:.92rem;cursor:pointer}
button:hover{filter:brightness(1.12)}
button.ghost{background:transparent;border:1px solid var(--line);color:var(--txt)}
button.danger{background:linear-gradient(90deg,#c0392b,#8e2a20)}
button:disabled{opacity:.4;cursor:not-allowed;filter:none}
input,textarea,select{background:var(--pan2);border:1px solid var(--line);color:var(--txt);border-radius:10px;padding:9px 12px;font:inherit;max-width:100%}
textarea{width:100%;min-height:60px;resize:vertical}
.drop{border:2px dashed var(--line);border-radius:14px;padding:clamp(18px,4vw,34px);text-align:center;color:var(--mut);transition:.2s;cursor:pointer}
.drop.on{border-color:var(--acc2);color:var(--txt);background:#101b2c}
.journal{background:#070a12;border:1px solid var(--line);border-radius:10px;padding:10px 12px;font:12.5px/1.5 ui-monospace,Consolas,monospace;max-height:280px;overflow:auto;white-space:pre-wrap;word-break:break-word;color:#a8b8d0}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin:8px 0}
.chip{background:#182338;border:1px solid var(--line);border-radius:99px;padding:3px 10px;font-size:.8rem;color:var(--acc2)}
.tblwrap{overflow-x:auto;border:1px solid var(--line);border-radius:10px;margin-top:12px;min-width:0}
table{border-collapse:collapse;width:100%;min-width:480px}
td,th{padding:7px 10px;border-bottom:1px solid var(--line);text-align:left;font-size:.85rem;white-space:nowrap}
th{color:var(--mut);font-weight:600;background:#0e1420}
.ok{color:var(--ok)}.bad{color:var(--bad)}.warn{color:var(--warn)}.mut{color:var(--mut)}
.badge{display:inline-block;padding:3px 14px;border-radius:99px;font-weight:700;font-size:.85rem}
.badge.pass{background:#113327;color:var(--ok);border:1px solid #1d5c44}
.badge.fail{background:#3a1418;color:var(--bad);border:1px solid #7c2a33}
.badge.skip{background:#232c40;color:#9fb0cc}
pre.tree{max-height:200px;overflow:auto;background:#070a12;border:1px solid var(--line);border-radius:10px;padding:10px;font:12px/1.5 ui-monospace,monospace;color:#9fb0cc;margin:8px 0 0}
a{color:var(--acc2)}
label{font-size:.85rem;color:var(--mut)}
.tgt{display:block;margin:7px 0;padding:10px 12px;background:var(--pan2);border:1px solid var(--line);border-radius:10px;cursor:pointer}
.tgt:hover{border-color:var(--acc)}
.tgt input{margin-right:8px}
.tgt .note{display:block;color:var(--mut);font-size:.8rem;margin-left:22px}
.detbox{margin-top:14px}
#url5{font-size:1.05rem;font-weight:700}
.modal{position:fixed;inset:0;background:rgba(0,0,0,.6);display:none;align-items:center;justify-content:center;padding:20px}
.modal.on{display:flex}
.modal .box{background:var(--pan);border:1px solid var(--line);border-radius:14px;max-width:860px;width:100%;max-height:86vh;display:flex;flex-direction:column;padding:18px;gap:10px}
.modal pre{overflow:auto;background:#070a12;border-radius:10px;padding:12px;font:12px/1.5 ui-monospace,monospace;max-height:60vh;margin:0}
footer{max-width:1400px;margin:0 auto;padding:0 clamp(14px,4vw,40px) 30px;color:var(--mut);font-size:.8rem}
</style>
</head>
<body>
<header>
  <h1><span class="logo">⚙ COMPILUS</span></h1>
  <span class="tag">compilateur d'archives ZIP — 5 étapes · 100 % local (127.0.0.1), rien ne sort de la machine</span>
</header>
<main>
  <nav class="steps">
    <div class="step" id="st1" data-st="pending" onclick="goto('s1')"><span class="dot"></span><b>1 · Prérequis</b></div>
    <div class="step" id="st2" data-st="pending" onclick="goto('s2')"><span class="dot"></span><b>2 · Archive</b></div>
    <div class="step" id="st3" data-st="pending" onclick="goto('s3')"><span class="dot"></span><b>3 · Compilation</b></div>
    <div class="step" id="st4" data-st="pending" onclick="goto('s4')"><span class="dot"></span><b>4 · Validation</b></div>
    <div class="step" id="st5" data-st="pending" onclick="goto('s5')"><span class="dot"></span><b>5 · Lancement</b></div>
  </nav>
  <section>

    <div class="card" id="s1">
      <h2>1 · Prérequis système</h2>
      <p class="sub">Outils détectés sur cette machine. Compilus n'installe rien en cachette : si un outil manque, la commande d'installation est proposée, jamais exécutée depuis le navigateur. (En terminal : <code>python3 Compilus.py --install-missing</code>.)</p>
      <div class="row"><button class="ghost" id="btnTools" onclick="loadTools()">Vérifier les outils</button><span class="mut" id="toolsSum"></span></div>
      <div class="tblwrap"><table id="toolsTbl"><thead><tr><th>Outil</th><th>Sert à</th><th>État</th><th>Si absent</th></tr></thead><tbody></tbody></table></div>
    </div>

    <div class="card" id="s2">
      <h2>2 · Archive ZIP</h2>
      <p class="sub">Déposez le zip de la plateforme. Extraction en zone temporaire, détection du vrai dossier racine par fichiers repères (même enfouie dans FORGE-2.0/ ou sumuxVm/), puis copie vers ~/&lt;Nom&gt; — l'existant est renommé &lt;Nom&gt;.ancien.&lt;date&gt;, jamais écrasé.</p>
      <div class="drop" id="drop">
        <div style="font-size:1.05rem;color:var(--txt)">Glissez le <b>.zip</b> ici</div>
        <div>ou cliquez pour choisir un fichier</div>
        <input type="file" id="file" accept=".zip" hidden>
      </div>
      <div class="row" style="margin-top:12px">
        <label>Chercher un zip déjà présent sur cette machine :</label>
        <input type="text" id="findNom" placeholder="ex. FORGE, sumuxVm…" style="flex:1;min-width:160px">
        <button class="ghost" onclick="doFind()">Chercher</button>
      </div>
      <div id="findRes"></div>
      <div class="detbox" id="detSum" hidden>
        <h2 style="font-size:.95rem">Résultat de la préparation</h2>
        <div id="detSumBody"></div>
        <pre class="tree" id="tree"></pre>
      </div>
    </div>

    <div class="card" id="s3">
      <h2>3 · Compilation</h2>
      <p class="sub">Compilus utilise le système de build fourni par l'app — il n'en invente jamais. Choisissez le document/cible à compiler si l'archive en contient plusieurs.</p>
      <div id="tgtList" class="mut">Aucune cible encore — préparez d'abord une archive (étape 2).</div>
      <div class="row" style="margin-top:10px" id="mainRow" hidden>
        <label>Fichier principal (g++) :</label>
        <select id="mainSel"></select>
      </div>
      <div style="margin-top:14px">
        <label>Dossiers adjoints (chemins locaux, un par ligne — copiés dans le projet avant compilation) :</label>
        <textarea id="adjPaths" placeholder="/home/moi/config-secrete&#10;/home/moi/modules-perso"></textarea>
        <div class="row" style="margin-top:8px">
          <button class="ghost" onclick="addAdjoints()">Ajouter les dossiers adjoints</button>
          <label style="margin-left:auto">…ou un zip adjoint :</label>
          <input type="file" id="adjZip" accept=".zip">
        </div>
      </div>
      <div class="row" style="margin-top:14px">
        <button id="btnBuild" onclick="doBuild()" disabled>⚙ Compiler</button>
        <button class="ghost" id="btnScript" onclick="doScript()" disabled>Exporter le script .sh</button>
      </div>
    </div>

    <div class="card" id="s4">
      <h2>4 · Validation</h2>
      <p class="sub">Le selftest fourni par le projet est lancé s'il existe (selftest.py, npm test, make test…). Verdict honnête : pas de faux « PASS », et « sans test » est dit clairement.</p>
      <div id="valInfo" class="mut">Aucune information — préparez d'abord une archive.</div>
      <div class="row" style="margin-top:12px">
        <button id="btnVal" onclick="doValidate()" disabled>▶ Lancer la validation</button>
        <span id="valBadge"></span>
      </div>
    </div>

    <div class="card" id="s5">
      <h2>5 · Lancement</h2>
      <p class="sub">Premier port libre à partir de 3000. Le processus qui occupe déjà un port n'est jamais tué — Compilus prend le suivant.</p>
      <div class="row">
        <label>Port souhaité :</label>
        <input type="number" id="port5" value="3000" min="1024" max="65535" style="width:110px">
        <button id="btnLaunch" onclick="doLaunch()" disabled>🚀 Lancer l'app</button>
        <button class="danger" id="btnStop" onclick="doStop()" disabled>■ Arrêter</button>
      </div>
      <div style="margin-top:12px" id="url5"></div>
    </div>

    <div class="card">
      <h2>Journal</h2>
      <p class="sub">Sortie réelle des commandes, en direct. En cas d'échec, c'est ici qu'on voit le vrai contenu du projet — on corrige d'après des faits.</p>
      <div class="journal" id="journal">— en attente d'une archive —</div>
    </div>

  </section>
</main>
<footer>Compilus · garde-fous : pas de set -e, pas d'exit brutal, pas de pkill -9, pas de sed à l'aveugle · extraction temporaire, ancien dossier renommé, jamais écrasé.</footer>
<div class="modal" id="modal"><div class="box">
  <h2 style="margin:0">Script de compilation généré</h2>
  <pre id="modalPre"></pre>
  <div class="row"><button class="ghost" onclick="copyScript()">Copier</button><a id="dlScript" href="#"><button class="ghost">Télécharger</button></a><button onclick="closeModal()">Fermer</button></div>
</div></div>
<script>
const $ = s => document.querySelector(s);
let JOB = null, since = 0, detShown = false, myScript = '';

function goto(id) { document.getElementById(id).scrollIntoView({behavior: 'smooth', block: 'start'}); }
function setStep(n, st) { const el = document.getElementById('st' + n); if (el) el.dataset.st = st; }
function esc(s) { const d = document.createElement('div'); d.textContent = String(s == null ? '' : s); return d.innerHTML; }

const J = $('#journal');
function lg(lines) {
  if (!lines || !lines.length) return;
  const atBottom = J.scrollTop + J.clientHeight >= J.scrollHeight - 40;
  J.textContent += lines.join('\n') + '\n';
  if (atBottom) J.scrollTop = J.scrollHeight;
}

async function api(path, body) {
  const opt = body !== undefined
    ? {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)}
    : {};
  const r = await fetch(path, opt);
  const j = await r.json().catch(() => ({error: r.statusText}));
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}

async function loadTools(tools) {
  try {
    if (!tools) tools = (await api('/api/tools')).tools;
    renderTools(tools);
  } catch (e) { $('#toolsSum').textContent = 'erreur : ' + e.message; }
}
function renderTools(tools) {
  const tb = $('#toolsTbl tbody'); tb.innerHTML = '';
  let okN = 0;
  for (const t of tools) {
    if (t.ok) okN++;
    tb.innerHTML += '<tr><td><b>' + esc(t.name) + '</b></td><td class="mut">' + esc(t.role) +
      '</td><td class="' + (t.ok ? 'ok' : 'bad') + '">' + (t.ok ? '✓ présent' : '✗ absent') +
      '</td><td class="mut">' + esc(t.hint || '—') + '</td></tr>';
  }
  $('#toolsSum').textContent = okN + '/' + tools.length + ' outils présents';
}

/* ---- étape 2 : upload / recherche ---- */
const dz = $('#drop');
dz.onclick = () => $('#file').click();
$('#file').onchange = e => { if (e.target.files[0]) upload(e.target.files[0]); };
dz.ondragover = e => { e.preventDefault(); dz.classList.add('on'); };
dz.ondragleave = () => dz.classList.remove('on');
dz.ondrop = e => {
  e.preventDefault(); dz.classList.remove('on');
  const f = e.dataTransfer.files[0]; if (f) upload(f);
};

function resetAll() {
  since = 0; detShown = false;
  J.textContent = '';
  for (const n of '12345') setStep(n, 'pending');
  $('#detSum').hidden = true;
  $('#tgtList').innerHTML = '<span class="mut">Aucune cible encore — préparez d\'abord une archive (étape 2).</span>';
  $('#valInfo').textContent = 'Aucune information — préparez d\'abord une archive.';
  $('#valBadge').innerHTML = '';
  $('#url5').textContent = '';
  $('#btnBuild').disabled = $('#btnVal').disabled = $('#btnLaunch').disabled = $('#btnScript').disabled = true;
  $('#btnStop').disabled = true;
}

async function upload(f) {
  resetAll();
  J.textContent += '[envoi] « ' + f.name + ' » (' + fmtSize(f.size) + ')…\n';
  const r = await fetch('/api/upload?filename=' + encodeURIComponent(f.name),
                        {method: 'POST', body: f});
  const j = await r.json().catch(() => ({error: r.statusText}));
  if (j.error) { lg(['!! ' + j.error]); return; }
  JOB = j.id;
  lg(['[envoi] reçu — préparation en cours (étapes 1 et 2)…']);
}

function fmtSize(n) { return n >= 1048576 ? (n / 1048576).toFixed(1) + ' Mo' : (n / 1024).toFixed(1) + ' Ko'; }
async function doFind() {
  const nom = $('#findNom').value.trim();
  if (!nom) return;
  $('#findRes').innerHTML = '<span class="mut">recherche…</span>';
  try {
    const j = await api('/api/find', {nom});
    if (!j.found.length) { $('#findRes').innerHTML = '<p class="mut">Aucun zip « ' + esc(nom) + ' » trouvé dans Téléchargements, Downloads, Bureau, Desktop, $HOME ni ici.</p>'; return; }
    let h = '<div class="tblwrap"><table><thead><tr><th>Zip trouvé</th><th>Taille</th><th>Modifié</th><th></th></tr></thead><tbody>';
    for (const x of j.found) {
      h += '<tr><td>' + esc(x.path) + '</td><td>' + fmtSize(x.size) + '</td><td class="mut">' + esc(x.mtime) +
           '</td><td><button class="ghost" onclick="useLocal(this)" data-p="' + esc(x.path) + '">Utiliser</button></td></tr>';
    }
    $('#findRes').innerHTML = h + '</tbody></table></div>';
  } catch (e) { $('#findRes').innerHTML = '<p class="bad">erreur : ' + esc(e.message) + '</p>'; }
}
async function useLocal(btn) {
  resetAll();
  try { const j = await api('/api/use_local', {path: btn.dataset.p}); JOB = j.id; }
  catch (e) { lg(['!! ' + e.message]); }
}
async function addAdjoints() {
  if (!JOB) { lg(['!! préparez d\'abord une archive']); return; }
  const paths = $('#adjPaths').value.split('\n').map(s => s.trim()).filter(Boolean);
  if (paths.length) await api('/api/adjoint', {id: JOB, paths});
  lg(['[adjoint] demande envoyée (' + paths.length + ' chemin(s))']);
}
$('#adjZip').onchange = async e => {
  const f = e.target.files[0];
  if (!f || !JOB) { if (!JOB) lg(['!! préparez d\'abord une archive']); return; }
  await fetch('/api/adjoint_upload?id=' + JOB + '&filename=' + encodeURIComponent(f.name),
              {method: 'POST', body: f});
  lg(['[adjoint] zip « ' + f.name + ' » envoyé pour fusion']);
  e.target.value = '';
};

/* ---- rendu de la détection ---- */
function renderDet(det) {
  detShown = true;
  $('#detSum').hidden = false;
  $('#detSumBody').innerHTML =
    '<p style="margin:4px 0">Racine détectée : <b>' + esc(det.root) + '</b></p>' +
    '<p class="mut" style="margin:4px 0">Type : ' + esc(det.type) + '</p>' +
    '<div class="chips">' + det.landmarks.map(l => '<span class="chip">🧭 ' + esc(l) + '</span>').join('') + '</div>';
  $('#tree').textContent = det.tree.join('\n') || '(dossier vide)';
  const tl = $('#tgtList');
  if (!det.targets.length) { tl.innerHTML = '<span class="bad">Aucun système de build reconnu — voir l\'arborescence ci-dessus.</span>'; return; }
  tl.innerHTML = det.targets.map((t, i) =>
    '<label class="tgt"><input type="radio" name="tgt" value="' + esc(t.id) + '"' + (i === 0 ? ' checked' : '') + '>' +
    '<b>' + esc(t.label) + '</b>' + (i === 0 ? ' <span class="chip">recommandé</span>' : '') +
    (t.note ? '<span class="note">' + esc(t.note) + '</span>' : '') + '</label>').join('');
  if (det.targets.some(t => t.id === 'g++') && det.entries && det.entries.length > 1) {
    $('#mainRow').hidden = false;
    $('#mainSel').innerHTML = det.entries.map(s => '<option>' + esc(s) + '</option>').join('');
  }
  $('#valInfo').innerHTML = det.selftest
    ? 'Selftest détecté : <b>' + esc(det.selftest) + '</b>'
    : '<span class="warn">Aucun selftest détecté — la validation dira « sans test », jamais « PASS ».</span>';
  $('#btnBuild').disabled = $('#btnVal').disabled = $('#btnLaunch').disabled = $('#btnScript').disabled = false;
}

/* ---- actions 3, 4, 5 ---- */
async function doBuild() {
  const t = document.querySelector('input[name=tgt]:checked');
  await api('/api/build', {id: JOB, target: t ? t.value : null,
                           main: $('#mainRow').hidden ? null : $('#mainSel').value});
}
async function doValidate() { await api('/api/validate', {id: JOB}); }
async function doLaunch() {
  await api('/api/launch', {id: JOB, port: parseInt($('#port5').value, 10) || null});
}
async function doStop() { await api('/api/stop', {id: JOB}); }

async function doScript() {
  const r = await fetch('/api/script?id=' + JOB);
  if (!r.ok) { lg(['!! script impossible : archive pas encore préparée']); return; }
  myScript = await r.text();
  $('#modalPre').textContent = myScript;
  const blob = new Blob([myScript], {type: 'text/x-shellscript'});
  $('#dlScript').href = URL.createObjectURL(blob);
  $('#dlScript').download = 'compilus_' + (JOB) + '.sh';
  $('#modal').classList.add('on');
}
function closeModal() { $('#modal').classList.remove('on'); }
function copyScript() { navigator.clipboard.writeText(myScript); }
$('#modal').addEventListener('click', e => { if (e.target === $('#modal')) closeModal(); });

/* ---- polling ---- */
function renderVal(v) {
  const cls = v.verdict && v.verdict.startsWith('PASS') ? 'pass' : (v.verdict === 'FAIL' ? 'fail' : 'skip');
  $('#valBadge').innerHTML = '<span class="badge ' + cls + '">' + esc(v.verdict) + '</span>';
}
let lastSteps = {};
setInterval(async () => {
  if (!JOB) return;
  let s;
  try { const r = await fetch('/api/status?id=' + JOB + '&since=' + since); if (!r.ok) return; s = await r.json(); }
  catch (e) { return; }
  lg(s.logs); since = s.log_total;
  for (const n of '12345') { if (s.steps[n] !== lastSteps[n]) { setStep(n, s.steps[n]); lastSteps[n] = s.steps[n]; } }
  if (s.tools) renderTools(s.tools);
  if (s.detection && !detShown) renderDet(s.detection);
  if (s.validation) renderVal(s.validation);
  if (s.project_dir && detShown) {
    $('#detSumBody').innerHTML += '';
  }
  $('#btnStop').disabled = !s.running;
  $('#btnBuild').disabled = $('#btnVal').disabled = $('#btnLaunch').disabled = $('#btnScript').disabled = s.busy;
  if (s.running && s.url) {
    $('#url5').innerHTML = '✓ app en ligne : <a href="' + esc(s.url) + '" target="_blank">' + esc(s.url) + '</a> <span class="mut">(port ' + s.port + ')</span>';
  } else if (s.running) {
    $('#url5').textContent = '✓ processus lancé (port ' + s.port + ') — app non web probablement';
  } else if (s.steps['5'] === 'fail') {
    $('#url5').innerHTML = '<span class="bad">!! lancement échoué — voir le journal (sortie réelle du process)</span>';
  }
  if (s.error) lg(['!! ' + s.error]);
}, 1200);

loadTools();
</script>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "Compilus/" + VERSION

    def log_message(self, fmt, *args):  # silence dans le terminal
        pass

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _text(self, s: str, ctype: str, code: int = 200):
        self._send(code, s.encode("utf-8"), ctype)

    def _read_json(self) -> dict:
        ln = int(self.headers.get("Content-Length") or 0)
        if ln <= 0 or ln > 1 << 20:
            return {}
        try:
            return json.loads(self.rfile.read(ln).decode("utf-8"))
        except Exception:
            return {}

    def _save_stream(self, dest: Path, max_bytes: int) -> tuple[bool, int]:
        ln = int(self.headers.get("Content-Length") or 0)
        if ln <= 0 or ln > max_bytes:
            return False, ln
        written = 0
        with open(dest, "wb") as f:
            while written < ln:
                chunk = self.rfile.read(min(1 << 20, ln - written))
                if not chunk:
                    break
                f.write(chunk)
                written += len(chunk)
        return written == ln, written

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/":
            self._text(HTML_PAGE, "text/html; charset=utf-8")
        elif u.path == "/api/ping":
            self._json({"ok": True, "version": VERSION})
        elif u.path == "/api/tools":
            self._json({"tools": check_tools()})
        elif u.path == "/api/jobs":
            with JOBS_LOCK:
                lst = [{"id": j["id"], "nom": j["nom"], "created": j["created"],
                        "steps": dict(j["steps"])}
                       for j in sorted(JOBS.values(), key=lambda x: x["created"],
                                       reverse=True)[:20]]
            self._json({"jobs": lst})
        elif u.path == "/api/status":
            job = JOBS.get((q.get("id") or [""])[0])
            if not job:
                self._json({"error": "job inconnu"}, 404)
                return
            since = int((q.get("since") or ["0"])[0] or 0)
            with job["lock"]:
                self._json({
                    "id": job["id"], "nom": job["nom"],
                    "steps": dict(job["steps"]), "busy": job["busy"],
                    "logs": job["logs"][since:],
                    "log_total": len(job["logs"]),
                    "tools": job["tools"],
                    "detection": job["detection"],
                    "validation": job["validation"],
                    "project_dir": job.get("project_dir"),
                    "port": job.get("port"), "url": job.get("url"),
                    "running": bool(job.get("proc")
                                    and job["proc"].poll() is None),
                    "error": job.get("error"),
                })
        elif u.path == "/api/script":
            job = JOBS.get((q.get("id") or [""])[0])
            if not job or not job.get("detection"):
                self._json({"error": "job inconnu ou archive pas encore préparée"}, 404)
                return
            self._text(build_script(job), "text/x-shellscript; charset=utf-8")
        else:
            self._json({"error": "route inconnue"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        data = self._read_json() if "upload" not in u.path and "adjoint_upload" not in u.path else {}
        try:
            if u.path == "/api/upload":
                fn = sanitize_name(self.headers.get("X-Filename") or "archive.zip")
                job = new_job(fn[:-4] if fn.lower().endswith(".zip") else fn, None)
                dest = job["workdir"] / "upload.zip"
                ok, n = self._save_stream(dest, ZIP_MAX)
                if not ok:
                    shutil.rmtree(job["workdir"], ignore_errors=True)
                    self._json({"error": f"transfert invalide ({n} octets, max {ZIP_MAX})"}, 400)
                    return
                job["zip_path"] = dest
                register(job)
                job_run(job, lambda: act_prepare(job))
                self._json({"id": job["id"], "nom": job["nom"]})
            elif u.path == "/api/use_local":
                p = Path((data.get("path") or "").strip()).expanduser()
                if not p.is_file() or p.suffix.lower() != ".zip":
                    self._json({"error": "chemin zip invalide : " + str(p)}, 400)
                    return
                job = new_job(sanitize_name(p.stem), p)
                job["zip_path"] = p
                register(job)
                job_run(job, lambda: act_prepare(job))
                self._json({"id": job["id"], "nom": job["nom"]})
            elif u.path == "/api/find":
                self._json({"found": find_zip_candidates(data.get("nom") or "")})
            elif u.path == "/api/adjoint":
                job = JOBS.get(data.get("id") or "")
                if not job:
                    self._json({"error": "job inconnu"}, 404)
                    return
                paths = data.get("paths") or []
                job_run(job, lambda: act_adjoints(job, paths))
                self._json({"ok": True})
            elif u.path == "/api/adjoint_upload":
                job = JOBS.get((q.get("id") or [""])[0])
                if not job:
                    self._json({"error": "job inconnu"}, 404)
                    return
                dest = job["workdir"] / ("adjoint_" + sanitize_name(
                    self.headers.get("X-Filename") or "adjoint.zip"))
                ok, n = self._save_stream(dest, ZIP_MAX)
                if not ok:
                    self._json({"error": "transfert adjoint invalide"}, 400)
                    return
                job_run(job, lambda: act_adjoint_zip(job, dest))
                self._json({"ok": True})
            elif u.path == "/api/build":
                job = JOBS.get(data.get("id") or "")
                if not job:
                    self._json({"error": "job inconnu"}, 404)
                    return
                job_run(job, lambda: act_build(job, data.get("target"),
                                               data.get("main")))
                self._json({"ok": True})
            elif u.path == "/api/validate":
                job = JOBS.get(data.get("id") or "")
                if not job:
                    self._json({"error": "job inconnu"}, 404)
                    return
                job_run(job, lambda: act_validate(job))
                self._json({"ok": True})
            elif u.path == "/api/launch":
                job = JOBS.get(data.get("id") or "")
                if not job:
                    self._json({"error": "job inconnu"}, 404)
                    return
                port = data.get("port") or None
                job_run(job, lambda: act_launch(job, port))
                self._json({"ok": True})
            elif u.path == "/api/stop":
                job = JOBS.get(data.get("id") or "")
                if not job:
                    self._json({"error": "job inconnu"}, 404)
                    return
                stop_app(job)
                self._json({"ok": True})
            else:
                self._json({"error": "route inconnue"}, 404)
        except Exception as e:
            self._json({"error": f"erreur serveur : {e}"}, 500)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve_web(args) -> None:
    global PROJECT_BASE
    BASE_WORK.mkdir(parents=True, exist_ok=True)
    base_dir = str(Path(args.dir).expanduser()) if args.dir else str(HOME)
    PROJECT_BASE = base_dir
    port = args.ui_port or find_free_port(8765, 8865)
    srv = Server(("127.0.0.1", port), Handler)
    url = f"http://localhost:{port}"
    print(f"COMPILUS {VERSION} — interface : {url}   (Ctrl+C pour quitter)")
    print(f"les projets compilés seront copiés dans : {base_dir}/<Nom>")
    print("serveur local uniquement (127.0.0.1) — rien ne sort de la machine")
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nCompilus fermé — les projets compilés restent en place.")


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="Compilus",
        description="Compilateur d'archives ZIP en 5 étapes (interface web locale incluse).")
    ap.add_argument("--zip", help="chemin du zip à compiler (mode terminal)")
    ap.add_argument("--find", metavar="NOM",
                    help="chercher un zip par nom (Téléchargements, Downloads, Bureau, Desktop, $HOME)")
    ap.add_argument("--adjoint", nargs="*", metavar="CHEMIN",
                    help="dossiers/fichiers à adjoindre au projet avant compilation")
    ap.add_argument("--cible", metavar="ID",
                    help="cible de compilation (build.sh, make, cmake, cargo, npm, compileall, g++)")
    ap.add_argument("--port", type=int, metavar="PORT",
                    help="port de lancement de l'app compilée (défaut : premier libre ≥ 3000)")
    ap.add_argument("--no-run", action="store_true",
                    help="ne pas lancer l'app après compilation")
    ap.add_argument("--dir", metavar="DOSSIER",
                    help="dossier de base des projets compilés (défaut : $HOME)")
    ap.add_argument("--ui-port", type=int, metavar="PORT",
                    help="port de l'interface web (défaut : premier libre ≥ 8765)")
    ap.add_argument("--no-browser", action="store_true",
                    help="ne pas ouvrir le navigateur automatiquement")
    ap.add_argument("--install-missing", action="store_true",
                    help="[étape 1] installer les outils manquants via apt (mode terminal)")
    ap.add_argument("--demo", action="store_true",
                    help="auto-test complet avec un zip de démo")
    a = ap.parse_args()
    BASE_WORK.mkdir(parents=True, exist_ok=True)
    if a.demo:
        return run_demo()
    if a.install_missing:
        install_missing()
        return 0
    if a.find:
        found = find_zip_candidates(a.find)
        if not found:
            print(f"aucun zip « {a.find} » trouvé dans Téléchargements, "
                  "Downloads, Bureau, Desktop, $HOME ni le dossier courant")
        for x in found:
            print(f"  {x['path']}   ({x['size'] / 1048576:.1f} Mo, modifié {x['mtime']})")
        return 0
    if a.zip:
        return run_cli(a)
    serve_web(a)
    return 0


if __name__ == "__main__":
    sys.exit(main())
