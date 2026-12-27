#!/usr/bin/env python3
"""
AIDE – AI Development Export tool
Startpunkt för applikationen.

Två körlägen:

1. GUI (normalfallet, single-instance):

       python main.py

   eller, som kompilerad .exe:

       AIDE.exe

   Endast en GUI-instans tillåts åt gången så att samtidiga fönster
   inte krockar i AIDE Box/, plugins/*/temp/ eller settings.json.
   Om en instans redan körs lyfts det befintliga fönstret fram och
   den nya processen avslutas.

2. Headless (för anrop utifrån, t.ex. GameBridge-pluginet):

       python main.py --create-report --input rapport.md --export-dir "AIDE Box/report"

   eller, som kompilerad .exe:

       AIDE.exe --create-report --input rapport.md --export-dir "AIDE Box/report"

   Ingen GUI startas i headless-läge — funktionen körs, den skrivna
   sökvägen skrivs ut på stdout, och processen avslutas med
   exitkod 0 (lyckades) eller 1 (misslyckades). Headless-läget
   omfattas INTE av single-instance-spärren så GameBridge kan skapa
   rapporter även när GUI:t är öppet.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile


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
                # Om OS av någon anledning nekar mutex-skapande, blockera inte start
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
                return False  # hittat, avbryt uppräkningen
            return True

        user32.EnumWindows(enum_windows_proc(_callback), 0)
    except Exception:
        pass


def _run_headless_create_report(args: argparse.Namespace) -> int:
    """
    Kör create_report() utan GUI.

    Returnerar en processavslutningskod (0 = lyckades, 1 =
    misslyckades) så en anropande process — t.ex. en GameBridge-
    adapter via subprocess.run(...) — kan avgöra om det gick bra
    utan att behöva tolka loggtext.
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

    # Skrivs till stdout (inte stderr) med avsikt: den anropande
    # processen kan läsa av EXAKT skriven sökväg utan att behöva
    # parsa loggrader, bara läsa stdout rakt av.
    print(written_path)
    return 0


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="AIDE",
        description="AIDE – AI Development Export tool",
    )
    parser.add_argument(
        "--create-report", action="store_true",
        help="Headless-läge: skriv en AI-genererad rapport och avsluta (ingen GUI).",
    )
    parser.add_argument(
        "--input", default=None,
        help="Sökväg till en fil med rapportinnehållet (Markdown). "
             "Utelämnas för att läsa innehållet från stdin istället.",
    )
    parser.add_argument(
        "--export-dir", default=None,
        help='Exportmapp rapporten ska skrivas till (t.ex. "AIDE Box/report").',
    )
    parser.add_argument(
        "--project-name", default=None,
        help="Valfritt projektnamn för rapportens rubrikrad.",
    )
    parser.add_argument(
        "--conflict", choices=["overwrite", "new_version", "skip"], default="new_version",
        help="Konfliktstrategi om rapporten redan finns (standard: new_version).",
    )
    return parser


def main() -> int:
    parser = _build_arg_parser()
    args = parser.parse_args()

    if args.create_report:
        if not args.export_dir:
            print("[AIDE] --create-report kräver --export-dir.", file=sys.stderr)
            return 1
        return _run_headless_create_report(args)

    # Single-instance-spärr enbart för GUI-läget.
    guard = _SingleInstanceGuard()
    if not guard.acquire():
        _focus_existing_window_win32()
        print("[AIDE] En GUI-instans av A.I.D.E. körs redan.", file=sys.stderr)
        return 0

    try:
        # Normalfallet: starta GUI. Importeras här inne, inte på
        # modulnivå — headless-läget ska aldrig behöva initiera
        # tkinter/customtkinter bara för att skriva en rapportfil.
        from ui.main_window import MainWindow

        app = MainWindow()
        app.protocol("WM_DELETE_WINDOW", app.on_close)
        app.mainloop()
        return 0
    finally:
        guard.release()


if __name__ == "__main__":
    sys.exit(main())
