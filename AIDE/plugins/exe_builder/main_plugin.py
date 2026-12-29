# -*- coding: utf-8 -*-
"""
plugins/exe_builder/main_plugin.py

Bygger en .exe (PyInstaller, onefile som standard) av de filer som är
ikryssade i AIDE. Exportformat: "exe" -> AIDE Box/exe/<namn>/

ANVÄNDNING:
  1. Skanna projektets källmapp i AIDE.
  2. Kryssa ur det som INTE ska in i bygget (config/, assets/, plugins/,
     providers/ ... samt .env och annat känsligt).
  3. Justera eventuella byggval i AIDE:s "Plugin-inställningar"
     (onefile, fönsterläge, ikon, plugin-värd-stdlib, extra datamappar,
     pipreqs, extra paket, hidden imports, collect_all, ignore_unresolved).
  4. Välj exportformat "exe" och kör "Bygg paket".

VAD SOM HÄNDER:
  1. Förkontroll (autocancel): Python, entry point, ikon. Hittas
     problem avbryts allt med en förklaring i loggen, INNAN något
     dyrt startar.
  2. De ikryssade filerna (samt eventuella valda `extra_data_dirs`)
     kopieras till en tillfällig stagingmapp med mappstrukturen intakt
     (känsliga filer hoppas alltid över).
  3. Icke-Python-filer i staging läggs automatiskt till som
     PyInstaller-data med samma relativa sökväg i den byggda appen.
     Exempel: manual/manual.html -> manual/manual.html i EXE:n.
  4. Deterministisk beroendeordning:
       a) Beroenden hämtas från ikryssad requirements.txt, annars sparad
          <projekt>.requirements.txt i AIDE Box/exe/, annars pipreqs
          (om `use_pipreqs` är aktiverat).
       b) Eventuella `extra_packages` från Plugin-inställningar läggs
          till i den samlade listan (dedupliserat).
       c) Samtliga beroenden installeras i en isolerad venv FÖRE
          PyInstaller, och auto-collect (`customtkinter`, `tkinterweb`)
          kontrolleras mot hela den samlade paketmängden.
  5. PyInstaller körs med timeout per steg och resultatet kopieras till
     AIDE Box/exe/<namn>/.

KONFIGURATION & PRIORITET:
  Inställningar i AIDE:s "Plugin-inställningar" gäller globalt för
  byggen. Om en <projekt>.build_config.json finns i AIDE Box/exe/ och
  har ett explicit värde satt vinner den som per-projekt-override.

Följer AIDEPlugin-kontraktet (API v2): skriver aldrig utanför
export_dir, respekterar conflict_strategy, och returnerar None +
loggar vid fel.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from typing import Any

from core.classifier import match_sensitive
from core.plugin_base import AIDEPlugin, PluginFileInfo
from core.security import (
    ConflictStrategy,
    ExportBlocked,
    ensure_within_export_dir,
    resolve_target_path,
    sanitize_filename,
)

ENTRY_CANDIDATES = ["main.py", "app.py", "run.py", "__main__.py"]

DEFAULT_TIMEOUTS = {
    "venv": 180,
    "pip": 900,
    "pipreqs": 300,
    "pyinstaller": 1800,
}

AUTO_COLLECT_ALL = {
    "customtkinter": "customtkinter",
    "tkinterweb": "tkinterweb",
}

# Utökade standardbiblioteksmoduler som PyInstaller annars strippar bort,
# men som dynamiska .gbp-/plugin-värdar (AIDE, GameBridge, CACHE) ofta
# behöver när tredjepartspaket i plugins laddas vid körning.
PLUGIN_HOST_COLLECT_ALL = [
    "xml",
    "html",
    "email",
    "http",
    "urllib",
]

PLUGIN_HOST_HIDDEN_IMPORTS = [
    "secrets",
    "uuid",
    "hmac",
    "sqlite3",
    "csv",
    "ssl",
    "decimal",
    "fractions",
    "numbers",
    "logging.handlers",
    "logging.config",
    "glob",
]

IGNORED_TOP_DIRS = {
    ".git", "__pycache__", "venv", ".venv", "build", "dist",
    "node_modules", ".idea", ".vscode", "aide box",
}

PYPI_JSON_SERVER = "https://pypi.org/pypi/"

UNRESOLVED_RE = re.compile(
    r'Package "([^"]+)" does not exist or network problems'
)

LOG_EVERY_N_LINES = 25

INTERESTING = re.compile(
    r"(ERROR|WARNING|Building |completed successfully|"
    r"Successfully installed|Collecting )"
)


class BuildAborted(Exception):
    """Avbryter bygget med en läsbar orsak som loggas för användaren."""


# ----------------------------------------------------------------------
# Hjälpfunktioner
# ----------------------------------------------------------------------

def _creationflags() -> int:
    return (
        getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if os.name == "nt"
        else 0
    )


def _clean_env() -> dict:
    """Miljö utan AIDE:s egna Python-variabler."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("PYTHONHOME", "PYTHONPATH")
        and not k.startswith("_PYI")
    }

    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    return env


def _candidate_pythons() -> list[list[str]]:
    if not getattr(sys, "frozen", False):
        return [[sys.executable]]

    found = []

    for name in ("python", "python3"):
        path = shutil.which(name)

        if path:
            found.append([path])

    launcher = shutil.which("py")

    if launcher:
        found.append([launcher, "-3"])

    return found


def _find_python() -> tuple[list[str] | None, str]:
    """Returnerar (kommando, förklaring)."""
    reasons = []

    for cmd in _candidate_pythons():
        try:
            result = subprocess.run(
                cmd + [
                    "-c",
                    "import sys, venv, ensurepip; "
                    "print(sys.version_info[0], sys.version_info[1])"
                ],
                capture_output=True,
                text=True,
                timeout=20,
                env=_clean_env(),
                creationflags=_creationflags(),
            )

        except (OSError, subprocess.TimeoutExpired) as exc:
            reasons.append(f"{cmd[0]}: {exc}")
            continue

        if result.returncode != 0:
            reasons.append(
                f"{cmd[0]}: saknar venv/ensurepip eller är ingen riktig Python"
            )
            continue

        try:
            major, minor = (
                int(x)
                for x in result.stdout.split()[:2]
            )

        except ValueError:
            reasons.append(
                f"{cmd[0]}: oväntat svar vid versionskontroll"
            )
            continue

        if (major, minor) < (3, 8):
            reasons.append(
                f"{cmd[0]}: Python {major}.{minor} är för gammal (kräver 3.8+)"
            )
            continue

        return cmd, f"Python {major}.{minor} ({cmd[0]})"

    if not reasons:
        reasons.append("ingen python/py hittades i PATH")

    return None, "; ".join(reasons)


def _detect_entry(
    files: list[PluginFileInfo],
    configured: str | None,
):
    by_rel = {
        f.relative_path: f
        for f in files
    }

    if configured:
        return by_rel.get(
            configured.replace("\\", "/")
        )

    candidates = [
        f
        for f in files
        if f.filename in ENTRY_CANDIDATES
    ]

    if not candidates:
        return None

    candidates.sort(
        key=lambda f: (
            f.relative_path.count("/"),
            ENTRY_CANDIDATES.index(f.filename),
            f.relative_path,
        )
    )

    return candidates[0]


def _detect_requirements(
    files: list[PluginFileInfo],
    configured,
):
    """configured: sökväg, False eller None."""

    if configured is False:
        return None

    by_rel = {
        f.relative_path: f
        for f in files
    }

    if isinstance(configured, str) and configured:
        return by_rel.get(
            configured.replace("\\", "/")
        )

    candidates = [
        f
        for f in files
        if f.filename.lower() == "requirements.txt"
    ]

    if not candidates:
        return None

    candidates.sort(
        key=lambda f: (
            f.relative_path.count("/"),
            f.relative_path,
        )
    )

    return candidates[0]


def _normalize_name(
    name: str,
) -> str:
    return re.sub(
        r"[-_.]+",
        "_",
        name.strip().lower(),
    )


def _extract_pkg_key(spec: str) -> str:
    """Extraherar normaliserat paketnamn från t.ex. 'Pillow>=10.0' -> 'pillow'."""
    cleaned = spec.split("#", 1)[0].strip()
    match = re.match(r"[A-Za-z0-9_.\-]+", cleaned)
    if not match:
        return ""
    return _normalize_name(match.group(0))


def _merge_requirement_specs(*spec_lists: list[str]) -> list[str]:
    """
    Slår samman kravlistor i deterministisk ordning och tar bort
    dubbletter baserat på normaliserat paketnamn (första förekomsten vinner).
    """
    merged: list[str] = []
    seen: set[str] = set()

    for specs in spec_lists:
        for raw in specs:
            line = raw.split("#", 1)[0].strip()
            if not line or line.startswith("-"):
                continue
            key = _extract_pkg_key(line)
            if not key or key in seen:
                continue
            seen.add(key)
            merged.append(line)

    return merged


def _package_names(
    requirement_lines: list[str],
) -> set[str]:
    names = set()
    for line in requirement_lines:
        key = _extract_pkg_key(line)
        if key:
            names.add(key)
    return names


GUI_IMPORT_RE = re.compile(
    r"^\s*(?:import|from)\s+"
    r"(tkinter|customtkinter|PyQt5|PyQt6|PySide2|PySide6|wx|kivy|pygame)"
    r"\b",
    re.MULTILINE,
)


def _detect_gui(
    files: list[PluginFileInfo],
) -> str | None:

    for f in files:
        if f.extension != ".py":
            continue

        try:
            with open(
                f.absolute_path,
                "r",
                encoding="utf-8-sig",
                errors="replace",
            ) as fh:
                match = GUI_IMPORT_RE.search(
                    fh.read(300_000)
                )

        except OSError:
            continue

        if match:
            return match.group(1)

    return None


def _venv_python(
    venv_dir: Path,
) -> str:

    return str(
        venv_dir
        / (
            "Scripts/python.exe"
            if os.name == "nt"
            else "bin/python"
        )
    )


def _local_module_names(
    root: Path,
) -> set[str]:

    names = set()

    for path in root.rglob("*"):
        if path.is_dir():
            names.add(
                _normalize_name(path.name)
            )

        elif path.suffix == ".py":
            names.add(
                _normalize_name(path.stem)
            )

    return names


def _parse_requirement_lines(
    text: str,
) -> list[str]:

    lines = []

    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()

        if line and not line.startswith("-"):
            lines.append(line)

    return lines


def _filter_local_modules(
    lines: list[str],
    local_names: set[str],
    log,
) -> list[str]:

    kept = []

    for line in lines:
        key = _extract_pkg_key(line)
        if key and key in local_names:
            log(
                "   Hoppar över projektets egen modul "
                f"(inte ett PyPI-paket): {line}"
            )
            continue

        kept.append(line)

    return kept


def _kill_tree(
    proc: subprocess.Popen,
) -> None:

    if proc.poll() is not None:
        return

    try:
        if os.name == "nt":
            subprocess.run(
                [
                    "taskkill",
                    "/PID",
                    str(proc.pid),
                    "/T",
                    "/F",
                ],
                capture_output=True,
                creationflags=_creationflags(),
            )

        else:
            proc.terminate()

            try:
                proc.wait(timeout=3)

            except subprocess.TimeoutExpired:
                proc.kill()

    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _list_top_level_dirs(source_roots: list[str]) -> list[str]:
    """Returnerar sorterade toppnivåmappar i källrötterna (exkl. ignorerade)."""
    found: set[str] = set()
    for root in source_roots or []:
        if not root or not os.path.isdir(root):
            continue
        try:
            entries = os.listdir(root)
        except OSError:
            continue
        for entry in entries:
            if entry.startswith("."):
                continue
            if entry.lower() in IGNORED_TOP_DIRS:
                continue
            if os.path.isdir(os.path.join(root, entry)):
                found.add(entry)
    return sorted(found, key=str.lower)


def _unreported_top_dirs(
    source_root: str,
    staged_rel_paths: set[str],
) -> list[str]:
    used = {
        rel.split("/")[0]
        for rel in staged_rel_paths
        if "/" in rel
    }

    try:
        entries = sorted(
            os.listdir(source_root)
        )
    except OSError:
        return []

    return [
        e
        for e in entries
        if os.path.isdir(
            os.path.join(source_root, e)
        )
        and e not in used
        and e.lower() not in IGNORED_TOP_DIRS
        and not e.startswith(".")
    ]


def _pyinstaller_data_args_from_staging(
    staging: Path,
    log,
) -> list[str]:
    """
    Skapar PyInstaller --add-data-argument för alla icke-Python-filer
    som ligger i stagingmappen (både ikryssade filer och extra_data_dirs).

    Exempel:
        staging/manual/manual.html
    blir:
        --add-data
        staging/manual/manual.html;manual
    vilket ger:
        _MEIPASS/manual/manual.html
    """
    args: list[str] = []

    for source_path in sorted(staging.rglob("*")):
        if not source_path.is_file():
            continue
        if source_path.suffix.lower() == ".py":
            continue

        rel_path = source_path.relative_to(staging)
        parent = rel_path.parent.as_posix()
        destination = "." if parent == "." else parent

        data_spec = f"{source_path}{os.pathsep}{destination}"
        args += ["--add-data", data_spec]
        log(f"   Data: {rel_path.as_posix()} -> {destination}")

    return args


# ----------------------------------------------------------------------
# Byggaren
# ----------------------------------------------------------------------

class _ExeBuilder:

    def __init__(self):
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._plugin_settings: dict[str, Any] = {}

    def apply_settings(self, settings: dict[str, Any]) -> None:
        with self._lock:
            self._plugin_settings = dict(settings)

    def _get_settings_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._plugin_settings)

    def cancel(self) -> None:
        self._cancel.set()

        with self._lock:
            proc = self._proc

        if proc is not None:
            _kill_tree(proc)

    def _run(
        self,
        cmd,
        step,
        timeout,
        log,
        cwd=None,
        capture: list | None = None,
    ) -> None:

        if self._cancel.is_set():
            raise BuildAborted(
                "avbruten innan steget startade"
            )

        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=_clean_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=_creationflags(),
        )

        with self._lock:
            self._proc = proc

        timed_out = threading.Event()

        def _on_timeout():
            timed_out.set()
            _kill_tree(proc)

        timer = threading.Timer(
            timeout,
            _on_timeout,
        )
        timer.daemon = True
        timer.start()

        tail: list[str] = []

        try:
            count = 0

            for raw in proc.stdout:
                line = raw.rstrip()

                if not line:
                    continue

                if capture is not None:
                    capture.append(line)

                tail.append(line)
                tail = tail[-40:]

                count += 1

                if (
                    INTERESTING.search(line)
                    or count % LOG_EVERY_N_LINES == 0
                ):
                    log(
                        f"   {line[:300]}"
                    )

            proc.wait()

        finally:
            timer.cancel()
            _kill_tree(proc)

            with self._lock:
                self._proc = None

        if self._cancel.is_set():
            raise BuildAborted(
                "avbruten (AIDE stängdes eller stopp begärdes)"
            )

        if timed_out.is_set():
            raise BuildAborted(
                f"steget '{step}' tog längre tid än "
                f"{timeout} s och avbröts"
            )

        if proc.returncode != 0:
            last = "\n".join(
                tail[-8:]
            )

            raise BuildAborted(
                f"steget '{step}' misslyckades "
                f"(exitkod {proc.returncode}). "
                f"Sista raderna:\n{last}"
            )

    def _discover_requirements(
        self,
        python_cmd,
        tmp_dir: Path,
        staging: Path,
        saved_req: str,
        timeouts: dict,
        ignore_unresolved: set,
        log,
    ) -> list[str]:

        log(
            "   Ingen requirements.txt — upptäcker beroenden "
            "med pipreqs (isolerad venv) ..."
        )

        scan_venv = tmp_dir / "venv_pipreqs"
        out_file = tmp_dir / "pipreqs_out.txt"

        pipreqs_output: list[str] = []

        try:
            self._run(
                python_cmd
                + [
                    "-m",
                    "venv",
                    str(scan_venv),
                ],
                "venv (pipreqs)",
                timeouts["venv"],
                log,
            )

            scan_py = _venv_python(
                scan_venv
            )

            self._run(
                [
                    scan_py,
                    "-m",
                    "pip",
                    "install",
                    "pipreqs",
                ],
                "pip (pipreqs)",
                timeouts["pip"],
                log,
            )

            self._run(
                [
                    scan_py,
                    "-m",
                    "pipreqs.pipreqs",
                    str(staging),
                    "--savepath",
                    str(out_file),
                    "--encoding",
                    "utf-8-sig",
                    "--pypi-server",
                    PYPI_JSON_SERVER,
                ],
                "pipreqs",
                timeouts["pipreqs"],
                log,
                capture=pipreqs_output,
            )

        except BuildAborted as exc:
            if self._cancel.is_set():
                raise

            raise BuildAborted(
                "kunde inte upptäcka beroenden automatiskt "
                f"({exc}). Kryssa i en requirements.txt, "
                "eller stäng av 'use_pipreqs' i Plugin-inställningar "
                "om projektet inte har några externa beroenden."
            )

        local_names = _local_module_names(
            staging
        )

        unresolved = sorted({
            m
            for line in pipreqs_output
            for m in UNRESOLVED_RE.findall(line)
            if _normalize_name(m) not in local_names
            and _normalize_name(m) not in ignore_unresolved
        })

        if unresolved:
            raise BuildAborted(
                "pipreqs kunde inte slå upp: "
                + ", ".join(unresolved)
                + ". Orsak: nätverksproblem, eller så finns "
                "paketet inte på PyPI. Kryssa i en "
                "requirements.txt, eller lägg namnen i "
                "'ignore_unresolved' i Plugin-inställningar."
            )

        raw = (
            out_file.read_text(
                encoding="utf-8",
                errors="replace",
            )
            if out_file.is_file()
            else ""
        )

        lines = _filter_local_modules(
            _parse_requirement_lines(raw),
            local_names,
            log,
        )

        if not lines:
            log(
                "   pipreqs hittade inga externa beroenden — "
                "projektet verkar bara använda standardbiblioteket."
            )
            return []

        header = (
            "# Skapad av AIDE EXE Builder (pipreqs). "
            "Redigera fritt — filen används vid nästa bygge.\n"
            "# Radera den för att köra pipreqs igen.\n"
        )

        try:
            with open(
                saved_req,
                "w",
                encoding="utf-8",
            ) as fh:
                fh.write(
                    header
                    + "\n".join(lines)
                    + "\n"
                )

            log(
                f"   Sparade beroendelista "
                f"({len(lines)} paket): {saved_req}"
            )

        except OSError as exc:
            log(
                f"⚠ Kunde inte spara beroendelistan: {exc}"
            )

        return lines

    def export(
        self,
        project_name,
        source_roots,
        included_files,
        export_dir,
        conflict_strategy,
        log,
    ) -> str | None:

        self._cancel.clear()
        started = time.time()

        try:
            result = self._export(
                project_name,
                source_roots,
                included_files,
                export_dir,
                conflict_strategy,
                log,
            )

            if result:
                log(
                    f"EXE-bygge klart på "
                    f"{time.time() - started:.0f} s: {result}"
                )

            return result

        except BuildAborted as exc:
            log(
                "⚠ EXE-bygget avbröts, inget färdigt "
                f"paket skapades: {exc}"
            )
            return None

        except ExportBlocked as exc:
            log(
                "⚠ EXE-bygget avbröts "
                f"(osäker sökväg): {exc}"
            )
            return None

        except Exception as exc:
            log(
                "⚠ Oväntat fel i EXE-bygget: "
                f"{type(exc).__name__}: {exc}"
            )

            log("TRACEBACK:")
            for line in traceback.format_exc().splitlines():
                log(f"   {line}")

            return None

    def _export(
        self,
        project_name,
        source_roots,
        included_files,
        export_dir,
        conflict_strategy,
        log,
    ) -> str | None:

        os.makedirs(
            export_dir,
            exist_ok=True,
        )

        safe_name = sanitize_filename(
            project_name
        )
        ui_cfg = self._get_settings_snapshot()

        # ---- per-projekt override-config (om den finns) ---------------

        cfg_path = ensure_within_export_dir(
            export_dir,
            f"{safe_name}.build_config.json",
        )

        cfg: dict = {}
        cfg_existed = os.path.isfile(cfg_path)

        if cfg_existed:
            try:
                with open(
                    cfg_path,
                    "r",
                    encoding="utf-8",
                ) as fh:
                    cfg = json.load(fh)

                if not isinstance(cfg, dict):
                    raise ValueError(
                        "toppnivån måste vara ett JSON-objekt"
                    )

            except (OSError, ValueError) as exc:
                raise BuildAborted(
                    f"kunde inte läsa {cfg_path}: {exc}"
                )

            log(
                f"Läste projekt-override: {cfg_path}"
            )

        saved_req = ensure_within_export_dir(
            export_dir,
            f"{safe_name}.requirements.txt",
        )

        timeouts = dict(
            DEFAULT_TIMEOUTS
        )
        timeouts.update(
            cfg.get("timeouts") or {}
        )

        # ---- urval -----------------------------------------------------

        sensitive = [
            f
            for f in included_files
            if f.is_sensitive
        ]

        files = [
            f
            for f in included_files
            if not f.is_sensitive
        ]

        for f in sensitive:
            log(
                "⚠ Hoppar över känslig fil "
                "(kopieras aldrig in i bygget): "
                f"{f.relative_path}"
            )

        if len(source_roots) > 1:
            log(
                "Obs: flera källmappar är valda — "
                "fas 1 använder den första som projektrot."
            )

        # ---- FÖRKONTROLL -----------------------------------------------

        problems: list[str] = []

        entry = _detect_entry(
            files,
            cfg.get("entry"),
        )

        if entry is None:
            wanted = (
                cfg.get("entry")
                or "/".join(ENTRY_CANDIDATES)
            )

            problems.append(
                "Ingen entry point bland de ikryssade "
                f"filerna (letade efter: {wanted}). "
                "Kryssa i startfilen, eller sätt "
                "\"entry\" i build_config.json."
            )

        use_pipreqs = bool(ui_cfg.get("use_pipreqs", True))
        cfg_req = cfg.get("requirements")

        req_file = _detect_requirements(
            files,
            cfg_req,
        )

        if (
            isinstance(cfg_req, str)
            and cfg_req
            and req_file is None
        ):
            problems.append(
                "requirements i configen pekar på "
                f"'{cfg_req}', men den filen är inte ikryssad."
            )

        if req_file is not None:
            req_desc = req_file.relative_path
        elif cfg_req is False:
            req_desc = "ingen (config: false)"
        elif os.path.isfile(saved_req):
            req_desc = "sparad lista"
        elif use_pipreqs:
            req_desc = "pipreqs-upptäckt"
        else:
            req_desc = "ingen (pipreqs avstängt)"

        python_cmd, python_info = _find_python()

        if python_cmd is None:
            problems.append(
                f"Ingen användbar Python hittades "
                f"({python_info}). Installera Python 3.8+ "
                "från python.org (med venv) och se till "
                "att 'python' eller 'py' finns i PATH."
            )

        # Fönsterläge: build_config.json ("windowed": bool) vinner över
        # Plugin-inställningar ("windowed_mode": "auto" | "windowed" | "console").
        if cfg.get("windowed") is not None:
            windowed = bool(cfg.get("windowed"))
        else:
            w_mode = str(ui_cfg.get("windowed_mode", "auto")).strip().lower()
            if w_mode == "windowed":
                windowed = True
            elif w_mode == "console":
                windowed = False
            else:
                gui_lib = _detect_gui(files)
                windowed = gui_lib is not None
                if gui_lib:
                    log(
                        f"Upptäckte GUI-biblioteket '{gui_lib}' "
                        "— bygger utan konsolfönster "
                        "(ändra 'Fönsterläge' i Plugin-inställningar "
                        "för att behålla konsolen)."
                    )

        # Ikon: build_config.json vinner över Plugin-inställningar.
        icon_arg = None
        raw_icon = cfg.get("icon") if cfg.get("icon") else ui_cfg.get("icon", "")
        if raw_icon:
            icon_path = str(raw_icon).strip()
            if (
                not os.path.isabs(icon_path)
                and source_roots
            ):
                icon_path = os.path.join(
                    source_roots[0],
                    icon_path,
                )

            if os.path.isfile(icon_path):
                icon_arg = icon_path
            else:
                problems.append(
                    f"Ikonfilen finns inte: {icon_path}"
                )

        if problems:
            for p in problems:
                log(
                    f"⚠ Förkontroll: {p}"
                )

            raise BuildAborted(
                f"förkontrollen hittade "
                f"{len(problems)} problem — inget byggdes"
            )

        log(
            f"[förkontroll OK] {python_info}; "
            f"entry point: {entry.relative_path}; "
            f"beroenden: {req_desc}"
        )

        # ---- målmapp ---------------------------------------------------

        name = sanitize_filename(
            cfg.get("name") or safe_name
        )

        target = ensure_within_export_dir(
            export_dir,
            name,
        )

        if (
            os.path.normcase(target)
            == os.path.normcase(
                os.path.abspath(export_dir)
            )
        ):
            raise BuildAborted(
                "ogiltigt namn: målmappen skulle bli "
                "själva exportmappen"
            )

        resolved = resolve_target_path(
            target,
            conflict_strategy,
        )

        if resolved is None:
            log(
                f"Hoppade över befintlig mapp: {target}"
            )
            return None

        # ---- bygget ----------------------------------------------------

        with tempfile.TemporaryDirectory(
            prefix="aide_exe_build_",
            ignore_cleanup_errors=True,
        ) as tmp:

            tmp_dir = Path(tmp)
            staging = tmp_dir / "src"
            staging.mkdir()

            log(
                f"[1/5] Kopierar {len(files)} "
                "ikryssad(e) fil(er) till staging ..."
            )

            staging_root = os.path.realpath(
                staging
            )
            staged_rel_paths: set[str] = set()

            for f in files:
                dest = os.path.realpath(
                    staging / f.relative_path
                )

                if not (
                    dest == staging_root
                    or dest.startswith(
                        staging_root + os.sep
                    )
                ):
                    raise BuildAborted(
                        "osäker sökväg i urvalet: "
                        f"{f.relative_path}"
                    )

                os.makedirs(
                    os.path.dirname(dest),
                    exist_ok=True,
                )

                shutil.copy2(
                    f.absolute_path,
                    dest,
                )
                staged_rel_paths.add(f.relative_path.replace("\\", "/"))

            # Kopiera eventuella extra_data_dirs från Plugin-inställningar
            extra_data_dirs = [
                str(d).strip().strip("/\\")
                for d in (ui_cfg.get("extra_data_dirs") or [])
                if str(d).strip()
            ]
            if extra_data_dirs and source_roots:
                src_root_path = Path(source_roots[0]).resolve()
                for dir_name in extra_data_dirs:
                    candidate_dir = (src_root_path / dir_name).resolve()
                    try:
                        candidate_dir.relative_to(src_root_path)
                    except ValueError:
                        log(f"⚠ Hoppar över ogiltig extra datamapp: {dir_name}")
                        continue

                    if not candidate_dir.is_dir():
                        log(f"   Extra datamapp saknas i källan (hoppas över): {dir_name}/")
                        continue

                    copied_extra = 0
                    for item in candidate_dir.rglob("*"):
                        if not item.is_file():
                            continue
                        if match_sensitive(item.name):
                            log(
                                "⚠ Hoppar över känslig fil i extra datamapp: "
                                f"{item.relative_to(src_root_path).as_posix()}"
                            )
                            continue
                        rel_from_src = item.relative_to(src_root_path)
                        dest_file = Path(staging_root) / rel_from_src
                        os.makedirs(dest_file.parent, exist_ok=True)
                        if not dest_file.exists():
                            shutil.copy2(item, dest_file)
                            copied_extra += 1
                        staged_rel_paths.add(rel_from_src.as_posix())

                    log(f"   Extra datamapp inkluderas: {dir_name}/ ({copied_extra} nya fil(er))")

            # ----------------------------------------------------------
            # DATAFILER
            # Alla icke-Python-filer i staging läggs till som --add-data.
            # ----------------------------------------------------------

            data_args = _pyinstaller_data_args_from_staging(
                staging,
                log,
            )

            venv_dir = tmp_dir / "venv"

            log(
                "[2/5] Skapar tillfällig venv ..."
            )

            self._run(
                python_cmd
                + [
                    "-m",
                    "venv",
                    str(venv_dir),
                ],
                "venv",
                timeouts["venv"],
                log,
            )

            venv_py = _venv_python(
                venv_dir
            )

            log(
                "[3/5] Samlar och installerar beroenden i deterministisk ordning ..."
            )

            base_req_lines: list[str] = []

            if req_file is not None:
                req_src_path = staging / req_file.relative_path
                base_req_lines = _parse_requirement_lines(
                    req_src_path.read_text(
                        encoding="utf-8",
                        errors="replace",
                    )
                )

            elif cfg_req is False:
                log(
                    "   Bygger utan basberoendelista "
                    "(\"requirements\": false i configen)."
                )

            elif os.path.isfile(saved_req):
                base_req_lines = _parse_requirement_lines(
                    Path(saved_req).read_text(
                        encoding="utf-8",
                        errors="replace",
                    )
                )

                log(
                    "   Använder sparad "
                    f"beroendelista: {saved_req} "
                    "(radera den för att köra "
                    "pipreqs igen)"
                )

            elif use_pipreqs:
                ignore_unresolved = {
                    _normalize_name(str(n))
                    for n in (
                        list(ui_cfg.get("ignore_unresolved") or [])
                        + list(cfg.get("ignore_unresolved") or [])
                    )
                }

                base_req_lines = self._discover_requirements(
                    python_cmd,
                    tmp_dir,
                    staging,
                    saved_req,
                    timeouts,
                    ignore_unresolved,
                    log,
                )

            else:
                log("   pipreqs avstängt — använder endast explicit angivna paket.")

            extra_packages = [
                str(p).strip()
                for p in (ui_cfg.get("extra_packages") or [])
                if str(p).strip()
            ]
            if extra_packages:
                log(f"   Extra paket från inställningar: {', '.join(extra_packages)}")

            # Deterministisk ordning: baslista först, extra_packages efteråt, dedupliserat
            final_req_lines = _merge_requirement_specs(base_req_lines, extra_packages)
            req_names = _package_names(final_req_lines)

            if final_req_lines:
                merged_req_path = tmp_dir / "merged_requirements.txt"
                merged_req_path.write_text(
                    "\n".join(final_req_lines) + "\n",
                    encoding="utf-8",
                )
                self._run(
                    [
                        venv_py,
                        "-m",
                        "pip",
                        "install",
                        "-r",
                        str(merged_req_path),
                    ],
                    "pip (requirements)",
                    timeouts["pip"],
                    log,
                )

            self._run(
                [
                    venv_py,
                    "-m",
                    "pip",
                    "install",
                    "pyinstaller",
                ],
                "pip (pyinstaller)",
                timeouts["pip"],
                log,
            )

            log(
                "[4/5] Kör PyInstaller ..."
            )

            dist = tmp_dir / "dist"
            work = tmp_dir / "work"
            spec = tmp_dir / "spec"

            if "onefile" in cfg and cfg["onefile"] is not None:
                onefile = bool(cfg["onefile"])
            else:
                onefile = bool(ui_cfg.get("onefile", True))

            cmd = [
                venv_py,
                "-m",
                "PyInstaller",
                "--noconfirm",
                "--clean",
                "--name",
                name,
                "--distpath",
                str(dist),
                "--workpath",
                str(work),
                "--specpath",
                str(spec),
                "--paths",
                str(staging),
                "--onefile"
                if onefile
                else "--onedir",
                "--windowed"
                if windowed
                else "--console",
            ]

            if icon_arg:
                cmd += [
                    "--icon",
                    icon_arg,
                ]

            plugin_host_stdlib = bool(ui_cfg.get("plugin_host_stdlib", False))
            if plugin_host_stdlib:
                log(
                    "   Plugin-värd-stdlib aktivt: inkluderar utökat "
                    "standardbibliotek (xml, html, email, http, urllib, secrets, uuid, sqlite3, csv, ssl)"
                )

            # Slå ihop collect_all (plugin_host + UI + project config + auto-collect) deterministiskt
            collect: list[str] = []
            base_collect = list(PLUGIN_HOST_COLLECT_ALL) if plugin_host_stdlib else []
            for item in (
                base_collect
                + list(ui_cfg.get("collect_all") or [])
                + list(cfg.get("collect_all") or [])
            ):
                cleaned = str(item).strip()
                if cleaned and cleaned not in collect:
                    collect.append(cleaned)

            for pkg, collect_name in (
                AUTO_COLLECT_ALL.items()
            ):
                if (
                    pkg in req_names
                    and collect_name not in collect
                ):
                    collect.append(
                        collect_name
                    )

                    log(
                        f"   Auto: --collect-all "
                        f"{collect_name}"
                    )

            for c in collect:
                cmd += [
                    "--collect-all",
                    c,
                ]

            # Slå ihop hidden_imports (plugin_host + UI + project config) deterministiskt
            hidden_imports: list[str] = []
            base_hidden = list(PLUGIN_HOST_HIDDEN_IMPORTS) if plugin_host_stdlib else []
            for item in (
                base_hidden
                + list(ui_cfg.get("hidden_imports") or [])
                + list(cfg.get("hidden_imports") or [])
            ):
                cleaned = str(item).strip()
                if cleaned and cleaned not in hidden_imports:
                    hidden_imports.append(cleaned)

            for h in hidden_imports:
                cmd += [
                    "--hidden-import",
                    h,
                ]

            cmd += data_args

            cmd += [
                str(a)
                for a in (
                    cfg.get(
                        "extra_pyinstaller_args"
                    )
                    or []
                )
            ]

            cmd.append(
                str(
                    staging
                    / entry.relative_path
                )
            )

            self._run(
                cmd,
                "pyinstaller",
                timeouts["pyinstaller"],
                log,
                cwd=str(tmp_dir),
            )

            built = dist / name

            if not built.is_dir():
                single = (
                    list(dist.iterdir())
                    if dist.exists()
                    else []
                )

                if not single:
                    raise BuildAborted(
                        "PyInstaller rapporterade klart "
                        "men skapade ingen utdata"
                    )

                built = dist

            if self._cancel.is_set():
                raise BuildAborted(
                    "avbruten före slutkopiering"
                )

            log(
                "[5/5] Lägger byggmappen "
                "i exportmappen ..."
            )

            if os.path.exists(resolved):
                shutil.rmtree(
                    resolved
                )

            shutil.copytree(
                built,
                resolved,
            )

        # ---- påminnelse om utkryssade mappar ---------------------------

        if source_roots:
            left_out = _unreported_top_dirs(
                source_roots[0],
                staged_rel_paths,
            )

            if left_out:
                log(
                    "Påminnelse: dessa mappar i källan "
                    "ingick inte i bygget: "
                    + ", ".join(
                        f"{d}/"
                        for d in left_out
                    )
                    + ". Lägg dem bredvid .exe:n "
                    "om programmet behöver dem."
                )

        if onefile:
            log(
                "Klart: allt är inbakat i .exe-filen. "
                "Flytta den till rätt plats och lägg "
                "dina externa mappar bredvid den."
            )

        else:
            log(
                "Flytta HELA byggmappen "
                "(inte bara .exe-filen) till rätt plats — "
                "_internal hör ihop med .exe-filen."
            )

        return resolved


# ----------------------------------------------------------------------
# Plugin (API v2)
# ----------------------------------------------------------------------

class ExeBuilderPlugin(AIDEPlugin):

    def __init__(self):
        self._builder = _ExeBuilder()

    @property
    def plugin_name(self) -> str:
        return "AIDE EXE Builder"

    @property
    def plugin_version(self) -> str:
        return "1.1.0"

    def initialize(self) -> None:
        print(
            f"[{self.plugin_name}] Initialiserad."
        )

    def shutdown(self) -> None:
        try:
            self._builder.cancel()
        except Exception:
            pass

    def get_settings_schema(self) -> list[dict[str, Any]]:
        return [
            {
                "key": "info_override",
                "type": "info",
                "label": {
                    "sv": (
                        "Globala bygginställningar för AIDE EXE Builder. Om en "
                        "<projekt>.build_config.json finns i AIDE Box/exe/ med "
                        "explicit satta fält gäller de som per-projekt-override."
                    ),
                    "en": (
                        "Global build settings for AIDE EXE Builder. If a "
                        "<project>.build_config.json exists in AIDE Box/exe/ with "
                        "explicitly set fields, those act as per-project overrides."
                    ),
                },
            },
            {
                "key": "onefile",
                "type": "switch",
                "label": {
                    "sv": "Bygg som en enda fristående fil (--onefile)",
                    "en": "Build as a single standalone executable (--onefile)",
                },
                "default": True,
                "help": {
                    "sv": (
                        "På: allt packas i en enda .exe-fil. Av: skapar en "
                        "mapp med .exe + _internal (snabbare uppstart, färre AV-falsklarm)."
                    ),
                    "en": (
                        "On: bundles everything into one .exe file. Off: creates a "
                        "folder with .exe + _internal (faster startup, fewer AV false positives)."
                    ),
                },
            },
            {
                "key": "windowed_mode",
                "type": "choice",
                "label": {
                    "sv": "Fönsterläge (konsolfönster)",
                    "en": "Window mode (console window)",
                },
                "default": "auto",
                "options": [
                    {
                        "value": "auto",
                        "label": {
                            "sv": "Automatiskt (dölj konsol om GUI-bibliotek upptäcks)",
                            "en": "Automatic (hide console if GUI library is detected)",
                        },
                    },
                    {
                        "value": "windowed",
                        "label": {
                            "sv": "Alltid utan konsol (--windowed)",
                            "en": "Always windowed without console (--windowed)",
                        },
                    },
                    {
                        "value": "console",
                        "label": {
                            "sv": "Alltid med konsol (--console, bra vid felsökning)",
                            "en": "Always show console (--console, useful for debugging)",
                        },
                    },
                ],
            },
            {
                "key": "plugin_host_stdlib",
                "type": "switch",
                "label": {
                    "sv": "Inkludera utökat standardbibliotek för .gbp-/plugin-värdar (xml, html, sqlite3, csv)",
                    "en": "Include extended stdlib for .gbp/plugin hosts (xml, html, sqlite3, csv)",
                },
                "default": False,
                "help": {
                    "sv": (
                        "Rekommenderas när du bygger appar som laddar dynamiska "
                        ".gbp-plugins (t.ex. AIDE, GameBridge, CACHE) så att plugins "
                        "har tillgång till xml, html, email, http, urllib, secrets, uuid, sqlite3, csv och ssl."
                    ),
                    "en": (
                        "Recommended when building apps that load dynamic .gbp plugins "
                        "(e.g. AIDE, GameBridge, CACHE) so plugins can use xml, "
                        "html, email, http, urllib, secrets, uuid, sqlite3, csv, and ssl."
                    ),
                },
            },
            {
                "key": "icon",
                "type": "file",
                "label": {
                    "sv": "Applikationsikon (.ico)",
                    "en": "Application icon (.ico)",
                },
                "default": "",
                "help": {
                    "sv": "Valfri sökväg till en .ico-fil som bäddas in i .exe-filen.",
                    "en": "Optional path to an .ico file embedded into the executable.",
                },
            },
            {
                "key": "extra_data_dirs",
                "type": "multichoice",
                "label": {
                    "sv": "Extra datamappar att baka in i EXE:n (--add-data)",
                    "en": "Extra data folders to bundle into the EXE (--add-data)",
                },
                "default": [],
                "dynamic_source": "top_level_dirs",
                "help": {
                    "sv": (
                        "Välj toppnivåmappar (t.ex. assets, locales) som ska "
                        "följa med in i .exe-paketet även om de inte är ikryssade i trädet. "
                        "Känsliga filer (.env, *.key) hoppas alltid över."
                    ),
                    "en": (
                        "Select top-level folders (e.g. assets, locales) to bundle "
                        "inside the executable even if unchecked in the tree. "
                        "Sensitive files (.env, *.key) are always skipped."
                    ),
                },
            },
            {
                "key": "use_pipreqs",
                "type": "switch",
                "label": {
                    "sv": "Upptäck beroenden automatiskt med pipreqs om requirements.txt saknas",
                    "en": "Auto-discover dependencies with pipreqs if requirements.txt is missing",
                },
                "default": True,
                "help": {
                    "sv": "Stäng av om projektet bara använder standardbiblioteket eller om du anger paket manuellt nedan.",
                    "en": "Turn off if the project only uses the standard library or if you specify packages manually below.",
                },
            },
            {
                "key": "extra_packages",
                "type": "list",
                "label": {
                    "sv": "Extra PyPI-paket att installera före bygge (komma-separerat)",
                    "en": "Extra PyPI packages to install before build (comma-separated)",
                },
                "default": [],
                "help": {
                    "sv": "T.ex. pillow, reportlab, pywin32. Installeras deterministiskt före PyInstaller.",
                    "en": "E.g. pillow, reportlab, pywin32. Installed deterministically before PyInstaller.",
                },
            },
            {
                "key": "hidden_imports",
                "type": "list",
                "label": {
                    "sv": "Hidden imports för PyInstaller (komma-separerat)",
                    "en": "Hidden imports for PyInstaller (comma-separated)",
                },
                "default": [],
                "help": {
                    "sv": "Moduler som importeras dynamiskt (t.ex. importlib) och missas av statisk analys.",
                    "en": "Modules imported dynamically (e.g. importlib) missed by static analysis.",
                },
            },
            {
                "key": "collect_all",
                "type": "list",
                "label": {
                    "sv": "Collect-all paket för PyInstaller (komma-separerat)",
                    "en": "Collect-all packages for PyInstaller (comma-separated)",
                },
                "default": [],
                "help": {
                    "sv": "Paket vars datafiler/submoduler måste samlas in helt (customtkinter/tkinterweb hanteras automatiskt).",
                    "en": "Packages whose data/submodules must be collected completely (customtkinter/tkinterweb are automatic).",
                },
            },
            {
                "key": "ignore_unresolved",
                "type": "list",
                "label": {
                    "sv": "Ignorera olösta paketnamn i pipreqs (komma-separerat)",
                    "en": "Ignore unresolved package names in pipreqs (comma-separated)",
                },
                "default": [],
                "help": {
                    "sv": "Importnamn som pipreqs inte hittar på PyPI men som medvetet ska hoppas över.",
                    "en": "Import names not found on PyPI by pipreqs that should intentionally be skipped.",
                },
            },
        ]

    def get_dynamic_options(
        self, source_key: str, context: dict[str, Any]
    ) -> list[dict[str, Any]] | list[str]:
        if source_key == "top_level_dirs":
            source_roots = context.get("source_roots") or []
            return [
                {"value": d, "label": f"{d}/"}
                for d in _list_top_level_dirs(source_roots)
            ]
        return []

    def configure(self, values: dict[str, Any]) -> None:
        self._builder.apply_settings(values)

    def get_exporters(self):
        return {
            "exe": self._builder.export
        }
