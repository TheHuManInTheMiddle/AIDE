# -*- coding: utf-8 -*-
"""
plugins/gbp_packager/main_plugin.py

.gbp-paketering som ett vanligt AIDE-exportformat ("gbp" i export-
format-väljaren) — samma arbetsflöde som tools/build_plugin_package.py
automatiserar fristående, fast nu inbakat i AIDE:s vanliga
skanna-markera-exportera-flöde istället för en separat kommandorad.

ANVÄNDNING:
  1. Skanna pluginets källmapp i AIDE (t.ex. plugins/md2pdf_export/ eller
     en GameBridge-adapters mapp).
  2. Markera entry point-filen (main_plugin.py för en AIDE-plugin,
     main_adapter.py för en GameBridge-adapter) plus eventuella extra
     filer som ska buntas med (plugin_config.json, plugin_prompt.txt).
  3. Justera eventuella inställningar i AIDE:s "Plugin-inställningar"
     (`extra_packages`, `exclude_modules`, `include_dirs`).
  4. Välj exportformat "gbp" och kör "Bygg paket".

Vad som händer internt:
  1. pipreqs analyserar KÄLLMAPPEN och listar externa beroenden.
  2. Interna modulnamn (core, ui, adapters, osv — AIDE:s/GameBridges
     egna paket) samt eventuella `exclude_modules` filtreras bort.
  3. Eventuella `extra_packages` från Plugin-inställningar slås samman
     deterministiskt och installeras isolerat med `pip install --target`.
  4. Entry point + markerade rotfiler + valda `include_dirs` (känsliga
     filer hoppas alltid över) + dependencies/ zippas ihop till en .gbp-fil.

Följer AIDEPlugin-kontraktet (API v2):
- Skriver aldrig utanför export_dir (ensure_within_export_dir).
- Respekterar conflict_strategy (resolve_target_path).
- Kraschar aldrig tyst — varje steg loggas via log_callback, och
  funktionen returnerar None vid fel.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import zipfile
from pathlib import Path
from typing import Any

from core.classifier import match_sensitive
from core.plugin_base import AIDEPlugin, PluginFileInfo
from core.security import (
    ExportBlocked,
    ensure_within_export_dir,
    resolve_target_path,
    sanitize_filename,
)

ENTRY_POINT_CANDIDATES = ["main_plugin.py", "main_adapter.py"]

DEFAULT_INTERNAL_MODULES = {
    "adapters", "ai", "core", "functions", "interface", "providers",
    "ui", "exporters", "plugins",
    "main",
}

IGNORED_TOP_DIRS = {
    ".git", "__pycache__", "venv", ".venv", "build", "dist",
    "node_modules", ".idea", ".vscode", "temp", "aide box",
}


def _normalize_pkg_name(name: str) -> str:
    return re.sub(r"[-_.]+", "_", name.strip().lower())


def _extract_pkg_key(spec: str) -> str:
    cleaned = spec.split("#", 1)[0].strip()
    match = re.match(r"[A-Za-z0-9_.\-]+", cleaned)
    if not match:
        return ""
    return _normalize_pkg_name(match.group(0))


def _merge_requirement_specs(*spec_lists: list[str]) -> list[str]:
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


def _list_top_level_dirs(source_roots: list[str]) -> list[str]:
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


def _find_entry_point(included_files: list[PluginFileInfo]) -> PluginFileInfo | None:
    by_filename = {f.filename: f for f in included_files}
    for candidate in ENTRY_POINT_CANDIDATES:
        if candidate in by_filename:
            return by_filename[candidate]
    return None


def _run_pipreqs(source_dir: str, log_callback) -> list[str] | None:
    """Kör pipreqs mot källmappen. Returnerar None om pipreqs saknas."""
    result = None
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pipreqs.pipreqs", source_dir, "--print"],
            capture_output=True, text=True, check=False,
        )
    except FileNotFoundError:
        pass

    if result is None or result.returncode != 0:
        try:
            result = subprocess.run(
                ["pipreqs", source_dir, "--print"],
                capture_output=True, text=True, check=False,
            )
        except FileNotFoundError:
            log_callback("⚠ pipreqs hittades inte. Installera med: pip install pipreqs")
            return None

    lines = []
    for raw_line in result.stdout.splitlines():
        line = raw_line.strip()
        if not line or line.upper().startswith("WARNING"):
            continue
        lines.append(line)
    return lines


def _filter_excluded_modules(
    requirements: list[str],
    extra_excludes: set[str],
    log_callback,
) -> list[str]:
    kept = []
    for req in requirements:
        key = _extract_pkg_key(req)
        if not key:
            continue
        if key in DEFAULT_INTERNAL_MODULES or key in extra_excludes:
            log_callback(f"Hoppar över exkluderad/intern modul: {req}")
            continue
        kept.append(req)
    return kept


def _get_pip_python() -> list[str]:
    if not getattr(sys, "frozen", False):
        return [sys.executable]

    python_path = shutil.which("python")
    if python_path:
        return [python_path]

    py_launcher = shutil.which("py")
    if py_launcher:
        return [py_launcher, "-3"]

    raise RuntimeError(
        "Ingen vanlig Python-installation hittades för pip-installation. "
        "Installera Python och kontrollera att python/py finns i PATH."
    )


def _install_dependencies(requirements: list[str], target_dir: Path, log_callback) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)

    if not requirements:
        log_callback("Inga externa beroenden att installera.")
        return

    req_file = target_dir.parent / "requirements.txt"
    req_file.write_text("\n".join(requirements) + "\n", encoding="utf-8")

    log_callback(f"Installerar {len(requirements)} beroende(n) isolerat ...")

    pip_python = _get_pip_python()

    result = subprocess.run(
        pip_python + [
            "-m", "pip", "install",
            "-r", str(req_file),
            "--target", str(target_dir),
        ],
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        raise RuntimeError(f"pip install misslyckades: {result.stderr.strip()[-500:]}")


class GbpPackagerPlugin(AIDEPlugin):

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._settings: dict[str, Any] = {}

    @property
    def plugin_name(self) -> str:
        return "AIDE GBP Packager"

    @property
    def plugin_version(self) -> str:
        return "1.1.0"

    def initialize(self) -> None:
        print(f"[{self.plugin_name}] Initialiserad.")

    # ------------------------------------------------------------------
    # Deklarativa inställningar (API v2)
    # ------------------------------------------------------------------

    def get_settings_schema(self) -> list[dict[str, Any]]:
        return [
            {
                "key": "info_network",
                "type": "info",
                "label": {
                    "sv": (
                        "Obs: Vid paketering körs pipreqs och pip install som kan "
                        "kontakta PyPI (pypi.org) över nätverket för att slå upp och "
                        "ladda ner externa beroenden."
                    ),
                    "en": (
                        "Note: Packaging runs pipreqs and pip install, which may "
                        "contact PyPI (pypi.org) over the network to resolve and "
                        "download external dependencies."
                    ),
                },
            },
            {
                "key": "extra_packages",
                "type": "list",
                "label": {
                    "sv": "Extra PyPI-paket att inkludera i .gbp (komma-separerat)",
                    "en": "Extra PyPI packages to bundle in .gbp (comma-separated)",
                },
                "default": [],
                "help": {
                    "sv": "Paket som pipreqs missar (t.ex. dynamiska importer) och som ska installeras i dependencies/.",
                    "en": "Packages missed by pipreqs (e.g. dynamic imports) to install into dependencies/.",
                },
            },
            {
                "key": "exclude_modules",
                "type": "list",
                "label": {
                    "sv": "Exkludera moduler från beroendelistan (komma-separerat)",
                    "en": "Exclude modules from dependency list (comma-separated)",
                },
                "default": [],
                "help": {
                    "sv": "Modulnamn som pipreqs felaktigt tolkar som externa PyPI-paket (utöver core/ui/adapters m.fl.).",
                    "en": "Module names misidentified by pipreqs as external PyPI packages (in addition to core/ui/adapters etc.).",
                },
            },
            {
                "key": "include_dirs",
                "type": "multichoice",
                "label": {
                    "sv": "Inkludera undermappar i .gbp-paketet",
                    "en": "Include subdirectories in the .gbp package",
                },
                "default": [],
                "dynamic_source": "top_level_dirs",
                "help": {
                    "sv": "Toppnivåmappar (t.ex. assets, prompts, templates) som packas med i arkivet. Känsliga filer hoppas alltid över.",
                    "en": "Top-level directories (e.g. assets, prompts, templates) bundled into the archive. Sensitive files are always skipped.",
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
        with self._lock:
            self._settings = dict(values)

    def _get_settings_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._settings)

    # ------------------------------------------------------------------
    # Exportör
    # ------------------------------------------------------------------

    def get_exporters(self):
        return {"gbp": self._export_gbp}

    def _export_gbp(
        self,
        project_name: str,
        source_roots: list[str],
        included_files: list[PluginFileInfo],
        export_dir: str,
        conflict_strategy,
        log_callback,
    ) -> str | None:
        ui_cfg = self._get_settings_snapshot()

        entry_file = _find_entry_point(included_files)
        if entry_file is None:
            log_callback(
                "⚠ Hittar ingen main_plugin.py eller main_adapter.py bland "
                "markerade filer — markera entry point-filen och försök igen."
            )
            return None

        if not source_roots:
            log_callback("⚠ Ingen källmapp känd — kan inte köra pipreqs.")
            return None
        source_dir = source_roots[0]

        os.makedirs(export_dir, exist_ok=True)

        already_in_subfolder = (
            os.path.basename(os.path.normpath(str(export_dir))).lower() == "gbp"
        )
        safe_name = sanitize_filename(project_name)
        rel_target = f"{safe_name}.gbp"
        if not already_in_subfolder:
            rel_target = os.path.join("gbp", rel_target)

        try:
            target = ensure_within_export_dir(export_dir, rel_target)
        except ExportBlocked as exc:
            log_callback(f"⚠ Hoppade över (osäker sökväg): {exc}")
            return None

        resolved = resolve_target_path(target, conflict_strategy)
        if resolved is None:
            log_callback(f"Hoppade över befintlig fil: {target}")
            return None

        os.makedirs(os.path.dirname(resolved), exist_ok=True)

        extra_excludes = {
            _normalize_pkg_name(str(m))
            for m in (ui_cfg.get("exclude_modules") or [])
            if str(m).strip()
        }
        extra_packages = [
            str(p).strip()
            for p in (ui_cfg.get("extra_packages") or [])
            if str(p).strip()
        ]
        include_dirs = [
            str(d).strip().strip("/\\")
            for d in (ui_cfg.get("include_dirs") or [])
            if str(d).strip()
        ]

        with tempfile.TemporaryDirectory(prefix="aide_gbp_build_") as tmp:
            staging_dir = Path(tmp)
            dependencies_dir = staging_dir / "dependencies"

            log_callback("Obs: pipreqs och pip install kan kontakta PyPI över nätverket.")
            log_callback(f"[1/4] Upptäcker beroenden med pipreqs i {source_dir} ...")
            raw_requirements = _run_pipreqs(source_dir, log_callback)
            if raw_requirements is None:
                return None

            log_callback("[2/4] Filtrerar och slår samman beroenden ...")
            discovered = _filter_excluded_modules(
                raw_requirements, extra_excludes, log_callback
            )
            requirements = _merge_requirement_specs(discovered, extra_packages)
            log_callback(f"       Externa beroenden: {requirements or '(inga)'}")

            log_callback("[3/4] Installerar beroenden isolerat (pip install --target) ...")
            try:
                _install_dependencies(requirements, dependencies_dir, log_callback)
            except RuntimeError as exc:
                log_callback(f"⚠ {exc}")
                return None

            log_callback("[4/4] Bygger .gbp-arkiv ...")

            extra_files = [
                f for f in included_files
                if f is not entry_file
                and "/" not in f.relative_path
                and not f.is_sensitive
            ]

            bundled_dir_files = 0
            try:
                with zipfile.ZipFile(resolved, "w", zipfile.ZIP_DEFLATED) as zf:
                    added_arcs: set[str] = set()

                    zf.write(entry_file.absolute_path, arcname=entry_file.filename)
                    added_arcs.add(entry_file.filename)

                    for f in extra_files:
                        if f.filename not in added_arcs:
                            zf.write(f.absolute_path, arcname=f.filename)
                            added_arcs.add(f.filename)

                    # Inkludera valda undermappar (t.ex. assets/, prompts/)
                    if include_dirs:
                        src_root_path = Path(source_dir).resolve()
                        for dir_name in include_dirs:
                            candidate_dir = (src_root_path / dir_name).resolve()
                            try:
                                candidate_dir.relative_to(src_root_path)
                            except ValueError:
                                log_callback(f"⚠ Hoppar över ogiltig mapp: {dir_name}")
                                continue
                            if not candidate_dir.is_dir():
                                log_callback(f"   Undermapp saknas (hoppas över): {dir_name}/")
                                continue
                            for item in sorted(candidate_dir.rglob("*")):
                                if not item.is_file():
                                    continue
                                if match_sensitive(item.name):
                                    log_callback(
                                        f"⚠ Hoppar över känslig fil: "
                                        f"{item.relative_to(src_root_path).as_posix()}"
                                    )
                                    continue
                                arc = item.relative_to(src_root_path).as_posix()
                                if arc not in added_arcs:
                                    zf.write(item, arcname=arc)
                                    added_arcs.add(arc)
                                    bundled_dir_files += 1

                    if dependencies_dir.exists():
                        for file_path in dependencies_dir.rglob("*"):
                            if file_path.is_file():
                                arcname = file_path.relative_to(staging_dir).as_posix()
                                if arcname not in added_arcs:
                                    zf.write(file_path, arcname=arcname)
                                    added_arcs.add(arcname)
            except OSError as exc:
                log_callback(f"⚠ Kunde inte skapa .gbp-arkivet: {exc}")
                return None

        size_kb = os.path.getsize(resolved) / 1024
        log_callback(
            f".gbp-paket skapat: {resolved} "
            f"(entry point: {entry_file.filename}, {len(extra_files)} rotfil(er), "
            f"{bundled_dir_files} undermappsfil(er), {size_kb:.1f} KB)"
        )
        return resolved
