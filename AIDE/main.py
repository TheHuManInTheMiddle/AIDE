#!/usr/bin/env python3
"""
AIDE – AI Development Export tool (Windows & Linux Desktop + CLI)

Tre körlägen:

1. GUI (normalfallet, single-instance):

       python main.py

   eller som kompilerad binär (AIDE.exe / aide). Endast en GUI-instans
   tillåts åt gången så samtidiga fönster inte krockar i AIDE Box/,
   plugins/*/temp/ eller settings.json. På Windows lyfts ett redan
   öppet fönster fram automatiskt.

2. Headless rapportskrivning (för GameBridge-pluginet):

       python main.py --create-report --input rapport.md --export-dir "AIDE Box/report"

3. Headless CLI-export (snabb export i terminalen på Windows & Linux):

       python main.py -s /sökväg/till/projekt -f markdown
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import sys
import tempfile
from typing import Callable


class _SingleInstanceGuard:
    """
    Säkerställer att endast en GUI-instans av AIDE körs åt gången.
    Använder en namngiven Win32-mutex på Windows och fcntl.flock på
    POSIX — båda frigörs automatiskt av operativsystemet även om
    processen kraschar eller tvångsavslutas.
    """

    def __init__(self, name: str = "AIDE_SingleInstance_Mutex") -> None:
        self._name = name
        self._handle = None
        self._lock_file = None

    def acquire(self) -> bool:
        """Returnerar True om den här processen fick låset, False om en instans redan körs."""
        if sys.platform == "win32":
            import ctypes

            kernel32 = ctypes.windll.kernel32
            kernel32.SetLastError(0)
            handle = kernel32.CreateMutexW(None, False, f"Local\\{self._name}")
            last_error = kernel32.GetLastError()
            if not handle:
                return True
            self._handle = handle
            if last_error == 183:  # ERROR_ALREADY_EXISTS
                return False
            return True

        # Linux / macOS
        try:
            import fcntl

            lock_path = os.path.join(tempfile.gettempdir(), f"{self._name}.lock")
            fh = open(lock_path, "w", encoding="utf-8")
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._lock_file = fh
            return True
        except OSError:
            return False

    def release(self) -> None:
        if sys.platform == "win32" and self._handle:
            try:
                import ctypes

                ctypes.windll.kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None
        elif self._lock_file is not None:
            try:
                import fcntl

                fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
                self._lock_file.close()
            except Exception:
                pass
            self._lock_file = None


def _focus_existing_window_win32() -> None:
    """Letar upp ett redan öppet A.I.D.E.-fönster på Windows och lyfter fram det."""
    if sys.platform != "win32":
        return

    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        sw_restore = 9

        enum_windows_proc = ctypes.WINFUNCTYPE(
            wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
        )

        def _callback(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            if buf.value.startswith("A.I.D.E."):
                if user32.IsIconic(hwnd):
                    user32.ShowWindow(hwnd, sw_restore)
                user32.SetForegroundWindow(hwnd)
                return False
            return True

        user32.EnumWindows(enum_windows_proc(_callback), 0)
    except Exception:
        pass


def _run_headless_create_report(args: argparse.Namespace) -> int:
    """
    Kör create_report() utan GUI (för GameBridge-pluginet).
    Skriver exakt målsökväg till stdout och avslutar med 0 eller 1.
    """
    from core.report_writer import create_report
    from core.security import ConflictStrategy

    if args.input:
        try:
            with open(args.input, "r", encoding="utf-8") as fh:
                report_markdown = fh.read()
        except OSError as exc:
            print(f"[AIDE] Kunde inte läsa --input: {exc}", file=sys.stderr)
            return 1
    else:
        report_markdown = sys.stdin.read()

    strategy_map = {
        "overwrite": ConflictStrategy.OVERWRITE,
        "new_version": ConflictStrategy.NEW_VERSION,
        "skip": ConflictStrategy.SKIP,
    }
    strategy = strategy_map[args.conflict]

    written_path = create_report(
        export_dir=args.export_dir,
        report_markdown=report_markdown,
        project_name=args.project_name,
        conflict_strategy=strategy,
        log_callback=lambda msg: print(f"[AIDE] {msg}", file=sys.stderr),
    )

    if written_path is None:
        return 1

    print(written_path)
    return 0


def _run_cli_export(args: argparse.Namespace) -> int:
    """Kör full skanning och export utan GUI via -s/--source."""
    from core.classifier import CATEGORY_UNKNOWN
    from core.path_core import PathCore
    from core.plugin_base import PluginFileInfo
    from core.plugin_loader import discover_plugins
    from core.scanner import ScannedFile, scan_sources
    from core.security import ConflictStrategy, sanitize_filename
    from core.settings import load_settings
    from exporters.json_exporter import export_json_manifest
    from exporters.markdown_exporter import export_markdown
    from exporters.text_exporter import export_text
    from exporters.tree_exporter import export_tree

    def _to_info(f: ScannedFile) -> PluginFileInfo:
        return PluginFileInfo(
            relative_path=f.relative_path,
            absolute_path=f.absolute_path,
            filename=f.filename,
            extension=f.extension,
            category=f.category,
            size_bytes=f.size_bytes,
            is_sensitive=f.is_sensitive,
            is_binary=f.is_binary,
        )

    settings = load_settings()
    fmt = (args.format or settings.default_export_format or "markdown").strip().lower()
    source_roots = [os.path.abspath(s) for s in args.source]

    for root in source_roots:
        if not os.path.isdir(root):
            print(f"[AIDE-FEL] Källmappen finns inte: {root}", file=sys.stderr)
            return 1

    project_name = (
        args.project_name
        or os.path.basename(source_roots[0].rstrip("/\\"))
        or "AIDE_Project"
    )
    safe_name = sanitize_filename(project_name)

    if args.export_dir:
        export_dir = os.path.abspath(args.export_dir)
    else:
        sub = {"markdown": "md", "text": "text", "tree": "tree", "json": "scan"}.get(fmt, fmt)
        export_dir = PathCore.get_absolute_path("AIDE Box", sub)
        os.makedirs(export_dir, exist_ok=True)

    strategy = {
        "overwrite": ConflictStrategy.OVERWRITE,
        "new_version": ConflictStrategy.NEW_VERSION,
        "skip": ConflictStrategy.SKIP,
    }[args.conflict]

    log = lambda msg: print(f"[AIDE] {msg}", file=sys.stderr)

    plugins = {}
    plugin_exporters: dict[str, Callable] = {}
    if not args.no_plugins:
        plugins = discover_plugins(PathCore.get_plugins_root(), log_callback=log)
        for plugin in plugins.values():
            try:
                for p_fmt, fn in (plugin.get_exporters() or {}).items():
                    if p_fmt not in ("markdown", "text", "tree", "json"):
                        plugin_exporters[p_fmt.lower()] = fn
            except Exception as exc:
                log(f"⚠ Plugin '{plugin.plugin_name}' fel i get_exporters(): {exc}")

    scan_res = scan_sources(
        source_roots=source_roots,
        ignore_dirs=set(settings.ignore_dirs),
        ignore_files=set(settings.ignore_files),
        sensitive_patterns=settings.sensitive_patterns,
        show_hidden=args.include_hidden or settings.show_hidden_files,
        show_binary=True,
    )

    for f in scan_res.files:
        if f.category == CATEGORY_UNKNOWN and plugins:
            info = _to_info(f)
            for plugin in plugins.values():
                try:
                    res = plugin.on_classify(info)
                    if res:
                        f.category = res.get("category", f.category)
                        f.language = res.get("language", f.language)
                        f.is_sensitive = res.get("is_sensitive", f.is_sensitive)
                        break
                except Exception:
                    continue

    included: list[ScannedFile] = []
    for f in scan_res.files:
        if f.is_sensitive and not args.include_sensitive:
            log(f"⚠ Hoppar över känslig fil: {f.relative_path}")
            continue
        if f.is_binary and not args.include_binary:
            continue
        if args.filter and not fnmatch.fnmatch(f.relative_path, args.filter):
            continue
        f.included = True
        included.append(f)

    if not included:
        log("⚠ Inga filer matchade urvalet.")
        return 1

    written_path: str | None = None
    if fmt == "markdown":
        written_path = export_markdown(
            project_name, source_roots, included, export_dir,
            filename=f"{safe_name}.md", conflict_strategy=strategy, log_callback=log,
        )
    elif fmt == "text":
        written_path = export_text(
            project_name, source_roots, included, export_dir,
            filename=f"{safe_name}.txt", conflict_strategy=strategy, log_callback=log,
        )
    elif fmt == "tree":
        written_path = export_tree(
            project_name, source_roots, included, export_dir,
            filename=f"{safe_name}_tree.md", conflict_strategy=strategy, log_callback=log,
        )
    elif fmt == "json":
        written_path = export_json_manifest(
            project_name, source_roots, included, export_dir,
            filename=f"{safe_name}_manifest.json", conflict_strategy=strategy, log_callback=log,
        )
    elif fmt in plugin_exporters:
        written_path = plugin_exporters[fmt](
            project_name, source_roots, [_to_info(f) for f in included],
            export_dir, strategy, log,
        )
    else:
        log(f"⚠ Okänt format '{fmt}'.")
        return 1

    for plugin in plugins.values():
        try:
            plugin.shutdown()
        except Exception:
            pass

    if written_path is None:
        return 1
    print(written_path)
    return 0


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="AIDE",
        description="AIDE – AI Development Export tool",
    )
    # Headless rapportläge (GameBridge)
    parser.add_argument(
        "--create-report", action="store_true",
        help="Headless-läge: skriv en AI-genererad rapport och avsluta (ingen GUI).",
    )
    parser.add_argument(
        "--input", default=None,
        help="Sökväg till en fil med rapportinnehållet (Markdown). Utelämnas för stdin.",
    )
    # CLI-exportläge
    parser.add_argument(
        "-s", "--source", action="append", default=None,
        help="Källmapp för CLI-export (kan anges flera gånger).",
    )
    parser.add_argument(
        "-f", "--format", default=None,
        help="Exportformat (markdown, text, tree, json, zip, gbp, md2pdf).",
    )
    parser.add_argument(
        "-o", "--export-dir", default=None,
        help='Målmapp för exporten (t.ex. "AIDE Box/report").',
    )
    parser.add_argument(
        "-n", "--project-name", default=None,
        help="Valfritt projektnamn.",
    )
    parser.add_argument(
        "--conflict", choices=["overwrite", "new_version", "skip"], default="new_version",
        help="Konfliktstrategi om målfilen redan finns (standard: new_version).",
    )
    parser.add_argument("--include-hidden", action="store_true")
    parser.add_argument("--include-binary", action="store_true")
    parser.add_argument("--include-sensitive", action="store_true")
    parser.add_argument("--filter", default=None)
    parser.add_argument("--no-plugins", action="store_true")
    return parser


def main() -> int:
    parser = _build_arg_parser()
    args = parser.parse_args()

    if args.create_report:
        if not args.export_dir:
            print("[AIDE] --create-report kräver --export-dir.", file=sys.stderr)
            return 1
        return _run_headless_create_report(args)

    if args.source:
        return _run_cli_export(args)

    # Single-instance-spärr enbart för GUI-läget.
    guard = _SingleInstanceGuard()
    if not guard.acquire():
        _focus_existing_window_win32()
        print("[AIDE] En GUI-instans av A.I.D.E. körs redan.", file=sys.stderr)
        return 0

    try:
        from ui.main_window import MainWindow

        app = MainWindow()
        app.protocol("WM_DELETE_WINDOW", app.on_close)
        app.mainloop()
        return 0
    finally:
        guard.release()


if __name__ == "__main__":
    sys.exit(main())
