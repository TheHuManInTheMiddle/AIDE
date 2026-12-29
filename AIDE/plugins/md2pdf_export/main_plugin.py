# -*- coding: utf-8 -*-
"""
plugins/md2pdf_export/main_plugin.py

Markdown-till-PDF-export för AIDE (API v2), byggd på den verifierade
md2pdf_core-motorn (Python-Markdown AST + xhtml2pdf + systemfonter).

FUNKTION:
  - Exporterar markerade Markdown-filer (`.md` / `.markdown`) till
    snyggt formaterade A4-PDF:er med Unicode-fonter, semantiska
    bild-wrappers, sidbrytningssäkra tabeller och valbar automatisk
    kapitelbrytning.
  - Exponerar exportformatet `"md2pdf"` -> `AIDE Box/md2pdf/`.
  - Exponerar deklarativa inställningar i AIDE:s dynamiska
    Plugin-inställningar (`chapter_break_level` och `margin_mm`).

Kräver:
  pip install markdown xhtml2pdf
"""

from __future__ import annotations

import base64
import copy
import io
import os
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import markdown as md
from markdown.extensions import Extension
from markdown.treeprocessors import Treeprocessor
from xhtml2pdf import pisa

from core.plugin_base import AIDEPlugin, PluginFileInfo
from core.security import (
    ExportBlocked,
    ensure_within_export_dir,
    resolve_target_path,
)

# ---------------------------------------------------------------------------
# Deterministisk layoutkonfiguration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RenderConfig:
    """Layoutinställningar för A4-rendering och automatisk kapitelbrytning."""

    page_width_mm: float = 210.0
    page_height_mm: float = 297.0
    margin_mm: float = 20.0
    chapter_break_level: int | None = 1

    def __post_init__(self) -> None:
        if self.chapter_break_level is not None and not (
            1 <= self.chapter_break_level <= 6
        ):
            raise ValueError(
                "chapter_break_level måste vara None eller ett heltal mellan 1 och 6."
            )
        if self.margin_mm <= 0 or self.page_width_mm <= 0 or self.page_height_mm <= 0:
            raise ValueError("Marginaler och sidmått måste vara positiva värden.")


# ---------------------------------------------------------------------------
# Semantisk Markdown -> HTML5-parser
# ---------------------------------------------------------------------------

_EXTENSIONS = ["tables", "fenced_code", "attr_list", "sane_lists"]
SHORT_TABLE_MAX_ROWS = 8


def _is_safe_local_file(src: str, base_dir: Path | None) -> bool:
    """
    Kontrollerar att en bildkälla är antingen en inbäddad data-URI eller
    en verifierad lokal fil strikt innanför base_dir. Externa HTTP/HTTPS-
    resurser blockeras alltid och ersätts med lokal SVG-platshållare.
    """
    if not src:
        return False
    if src.startswith("data:"):
        return True
    if src.startswith(("http://", "https://")):
        return False
    if base_dir is None:
        return False

    base_resolved = base_dir.resolve()
    candidate = (base_resolved / src).resolve()
    try:
        candidate.relative_to(base_resolved)
    except ValueError:
        return False
    return candidate.is_file()


def _build_placeholder_svg_data_uri(alt_text: str) -> str:
    """Skapar en tydlig platshållarruta med bevarad alt-text som SVG data-URI."""
    safe_label = (
        alt_text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .strip()
        or "Bild saknas"
    )
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="600" height="260">'
        '<rect width="100%" height="100%" fill="#f1f5f9" stroke="#94a3b8" stroke-width="2" stroke-dasharray="8 6"/>'
        '<text x="50%" y="50%" text-anchor="middle" dominant-baseline="middle" '
        'font-family="sans-serif" font-size="18" fill="#475569">'
        f"Bild saknas: {safe_label}</text></svg>"
    )
    encoded = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


def _extract_standalone_caption_paragraph(elem: ET.Element) -> str | None:
    """
    Avgör om ett <p>-element direkt efter en bild är en fristående bildtext,
    t.ex. '*Figur 1: Beskrivning*' (<p><em>...</em></p> eller <p><strong>...</strong></p>).
    """
    if elem.tag != "p":
        return None
    if (elem.text or "").strip():
        return None
    children = list(elem)
    if len(children) != 1:
        return None
    child = children[0]
    if child.tag not in ("em", "strong"):
        return None
    if (child.tail or "").strip():
        return None
    caption_text = "".join(child.itertext()).strip()
    return caption_text or None


class _SemanticPdfTreeprocessor(Treeprocessor):
    """Manipulerar Python-Markdowns ElementTree-AST före HTML-serialisering."""

    def __init__(self, md_instance: md.Markdown, base_dir: Path | None) -> None:
        super().__init__(md_instance)
        self._base_dir = base_dir

    def run(self, root: ET.Element) -> ET.Element:
        self._process_container(root)
        return root

    def _process_container(self, container: ET.Element) -> None:
        children = list(container)
        idx = 0

        while idx < len(children):
            elem = children[idx]

            # 1. Hantera tabeller: klassa korta tabeller så CSS kan hålla ihop dem
            if elem.tag == "table":
                rows = elem.findall(".//tr")
                if len(rows) <= SHORT_TABLE_MAX_ROWS:
                    existing_cls = elem.get("class", "").strip()
                    elem.set("class", f"{existing_cls} short-table".strip())

            # 2. Hantera stycke med ensam <img> (+ eventuell efterföljande bildtext-<p>)
            elif elem.tag == "p" and not (elem.text or "").strip():
                p_children = list(elem)
                if (
                    len(p_children) == 1
                    and p_children[0].tag == "img"
                    and not (p_children[0].tail or "").strip()
                ):
                    img = copy.deepcopy(p_children[0])
                    src = img.get("src", "")
                    alt = img.get("alt", "")

                    if not _is_safe_local_file(src, self._base_dir):
                        img.set("src", _build_placeholder_svg_data_uri(alt))

                    caption_text = alt.strip()
                    consumed_next = False
                    if idx + 1 < len(children):
                        next_caption = _extract_standalone_caption_paragraph(children[idx + 1])
                        if next_caption:
                            caption_text = next_caption
                            consumed_next = True

                    figure = ET.Element("figure", {"class": "img-block"})
                    figure.append(img)
                    if caption_text:
                        figcaption = ET.SubElement(figure, "figcaption")
                        figcaption.text = caption_text

                    insert_pos = list(container).index(elem)
                    container.remove(elem)
                    if consumed_next:
                        container.remove(children[idx + 1])
                    container.insert(insert_pos, figure)

                    idx += 2 if consumed_next else 1
                    continue

            # 3. Hantera eventuella inline-bilder inuti andra element
            for img in elem.findall(".//img"):
                src = img.get("src", "")
                alt = img.get("alt", "")
                if not _is_safe_local_file(src, self._base_dir):
                    img.set("src", _build_placeholder_svg_data_uri(alt))

            self._process_container(elem)
            idx += 1


class _SemanticPdfExtension(Extension):
    def __init__(self, base_dir: Path | None = None) -> None:
        super().__init__()
        self._base_dir = base_dir

    def extendMarkdown(self, md_instance: md.Markdown) -> None:  # noqa: N802
        md_instance.treeprocessors.register(
            _SemanticPdfTreeprocessor(md_instance, self._base_dir),
            "semantic_pdf_ast",
            priority=5,
        )


def markdown_to_semantic_html(markdown_text: str, base_dir: Path | None = None) -> str:
    """Konverterar Markdown till semantisk HTML5 redo för CSS Paged Media."""
    return md.markdown(
        markdown_text,
        extensions=[*_EXTENSIONS, _SemanticPdfExtension(base_dir=base_dir)],
        output_format="html5",
    )


# ---------------------------------------------------------------------------
# CSS Paged Media-motor & systemfonter
# ---------------------------------------------------------------------------

SANS_FONT_CANDIDATES: tuple[Path, ...] = (
    Path("C:/Windows/Fonts/segoeui.ttf"),
    Path("C:/Windows/Fonts/arial.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    Path("/usr/share/fonts/dejavu/DejaVuSans.ttf"),
    Path("/Library/Fonts/Arial Unicode.ttf"),
)
MONO_FONT_CANDIDATES: tuple[Path, ...] = (
    Path("C:/Windows/Fonts/consola.ttf"),
    Path("C:/Windows/Fonts/lucon.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"),
    Path("/usr/share/fonts/dejavu/DejaVuSansMono.ttf"),
)
ALLOWED_SYSTEM_FONTS: tuple[Path, ...] = SANS_FONT_CANDIDATES + MONO_FONT_CANDIDATES


def _find_unicode_fonts() -> tuple[str | None, str | None]:
    """Letar upp befintliga TTF-typsnitt med Unicode-stöd på Windows/Linux/macOS."""
    sans_path = next((p.resolve().as_posix() for p in SANS_FONT_CANDIDATES if p.is_file()), None)
    mono_path = next((p.resolve().as_posix() for p in MONO_FONT_CANDIDATES if p.is_file()), None)
    return sans_path, mono_path


def build_css(config: RenderConfig) -> str:
    """Bygger komplett @page- och dokument-CSS utifrån RenderConfig."""
    sans_path, mono_path = _find_unicode_fonts()

    font_faces = ""
    sans_family = "Helvetica, sans-serif"
    mono_family = "Courier, monospace"

    if sans_path:
        font_faces += f"""
@font-face {{
    font-family: "DocSans";
    src: url("{sans_path}");
}}
"""
        sans_family = '"DocSans", Helvetica, sans-serif'

    if mono_path:
        font_faces += f"""
@font-face {{
    font-family: "DocMono";
    src: url("{mono_path}");
}}
"""
        mono_family = '"DocMono", Courier, monospace'

    break_before = ""
    if config.chapter_break_level is not None:
        levels = ", ".join(f"h{i}" for i in range(1, config.chapter_break_level + 1))
        first_child_levels = ", ".join(
            f"body > h{i}:first-child" for i in range(1, config.chapter_break_level + 1)
        )
        break_before = f"""
{levels} {{
    page-break-before: always;
}}
{first_child_levels} {{
    page-break-before: avoid;
}}
"""

    return f"""
{font_faces}

@page {{
    size: {config.page_width_mm}mm {config.page_height_mm}mm;
    margin: {config.margin_mm}mm {config.margin_mm}mm {config.margin_mm + 4}mm {config.margin_mm}mm;
    @frame footer_frame {{
        -pdf-frame-content: footerContent;
        bottom: {max(6.0, config.margin_mm - 10.0)}mm;
        margin-left: {config.margin_mm}mm;
        margin-right: {config.margin_mm}mm;
        height: 10mm;
    }}
}}

#footerContent {{
    text-align: right;
    font-family: {sans_family};
    font-size: 9pt;
    color: #475569;
}}

body {{
    font-family: {sans_family};
    font-size: 10pt;
    line-height: 1.45;
    color: #0f172a;
}}

/* Keep with next – rubriker hålls ihop med efterföljande stycke */
h1, h2, h3, h4, h5, h6 {{
    page-break-after: avoid;
    -pdf-keep-with-next: true;
    line-height: 1.25;
    color: #0f172a;
}}
h1 {{ font-size: 18pt; margin: 0 0 8pt 0; }}
h2 {{ font-size: 14pt; margin: 14pt 0 5pt 0; }}
h3 {{ font-size: 11.5pt; margin: 11pt 0 4pt 0; }}
h4, h5, h6 {{ font-size: 10.5pt; margin: 9pt 0 3pt 0; }}
{break_before}
p, ul, ol {{
    word-wrap: break-word;
}}
li {{
    margin-bottom: 2pt;
}}

/* Tabeller – korta hålls ihop, långa bryts snyggt över flera sidor med upprepad thead */
table {{
    width: 100%;
    table-layout: fixed;
    margin: 9pt 0;
    font-size: 7.8pt;
    line-height: 1.3;
}}
table.short-table {{
    page-break-inside: avoid;
}}
thead {{
    display: table-header-group;
}}
tr {{
    page-break-inside: avoid;
}}
th, td {{
    border: 0.5pt solid #94a3b8;
    padding: 3.5pt 4.5pt;
    text-align: left;
    vertical-align: top;
    word-wrap: break-word;
    overflow-wrap: break-word;
}}
td code, th code {{
    font-size: 7.2pt;
    word-break: break-all;
}}
th {{
    background-color: #f1f5f9;
    font-weight: bold;
}}

/* Kodblock & ASCII-diagram */
pre {{
    white-space: pre-wrap;
    word-wrap: break-word;
    background-color: #f8fafc;
    border: 0.5pt solid #cbd5e1;
    padding: 6pt 8pt;
    margin: 6pt 0;
    font-size: 7.8pt;
    line-height: 1.3;
    font-family: {mono_family};
}}
code {{
    font-family: {mono_family};
    font-size: 8.2pt;
}}

/* Bilder & bildtexter */
img {{
    max-width: 100%;
    height: auto;
}}
figure.img-block {{
    margin: 10pt 0;
    text-align: center;
}}
figcaption {{
    font-size: 9pt;
    color: #475569;
    font-style: italic;
    margin-top: 4pt;
}}

blockquote {{
    border-left: 3pt solid #94a3b8;
    margin: 8pt 0;
    padding: 2pt 0 2pt 9pt;
    color: #334155;
}}
hr {{
    border: none;
    border-top: 0.5pt solid #cbd5e1;
    margin: 10pt 0;
}}
"""


# ---------------------------------------------------------------------------
# PDF-renderer
# ---------------------------------------------------------------------------


def _build_resource_policy(base_dir: Path | None):
    """Skapar en ResourceAccessPolicy som tillåter base_dir samt vitlistade systemfonter."""
    try:
        from xhtml2pdf.config.resources import ResourceAccessPolicy
    except ImportError:
        return None

    extra_roots = tuple(
        dict.fromkeys(
            font_path.resolve().parent
            for font_path in ALLOWED_SYSTEM_FONTS
            if font_path.is_file()
        )
    )
    return ResourceAccessPolicy(
        allow_remote=False,
        base_dir=base_dir.resolve() if base_dir is not None else Path.cwd().resolve(),
        extra_roots=extra_roots,
    )


def _build_link_callback(base_dir: Path | None):
    """
    Löser relativa lokala bildsökvägar säkert innanför base_dir samt
    tillåtna systemfonter. Externa HTTP/HTTPS-resurser blockeras alltid.
    """
    allowed_fonts = {p.resolve() for p in ALLOWED_SYSTEM_FONTS if p.is_file()}

    def link_callback(uri: str, rel: str) -> str:
        if uri.startswith("data:"):
            return uri
        if uri.startswith(("http://", "https://")):
            return _build_placeholder_svg_data_uri(uri)

        raw_path = uri[8:] if uri.startswith("file:///") else uri
        try:
            resolved_uri = Path(raw_path).resolve()
            if resolved_uri in allowed_fonts:
                return str(resolved_uri)
        except OSError:
            pass

        if base_dir is None:
            return _build_placeholder_svg_data_uri(uri)
        base_resolved = base_dir.resolve()
        candidate = (base_resolved / uri).resolve()
        try:
            candidate.relative_to(base_resolved)
        except ValueError:
            return _build_placeholder_svg_data_uri(uri)
        return str(candidate) if candidate.is_file() else _build_placeholder_svg_data_uri(uri)

    return link_callback


def render_markdown_to_pdf_bytes(
    markdown_text: str,
    config: RenderConfig | None = None,
    base_dir: Path | None = None,
) -> bytes:
    """Konverterar Markdown-text till PDF-bytes helt headless."""
    active_config = config or RenderConfig()
    body_html = markdown_to_semantic_html(markdown_text, base_dir=base_dir)
    document_html = (
        "<!DOCTYPE html>"
        "<html lang='sv'><head><meta charset='utf-8'>"
        f"<style>{build_css(active_config)}</style>"
        "</head><body>"
        f"{body_html}"
        "<div id='footerContent'>Sida <pdf:pagenumber/> av <pdf:pagecount/></div>"
        "</body></html>"
    )

    out_buffer = io.BytesIO()
    kwargs: dict[str, Any] = {
        "src": document_html,
        "dest": out_buffer,
        "encoding": "utf-8",
        "link_callback": _build_link_callback(base_dir),
    }
    policy = _build_resource_policy(base_dir)
    if policy is not None and "resource_policy" in pisa.CreatePDF.__code__.co_varnames:
        kwargs["resource_policy"] = policy

    status = pisa.CreatePDF(**kwargs)
    if status.err:
        raise RuntimeError(f"PDF-rendering misslyckades med {status.err} fel.")
    return out_buffer.getvalue()


# ---------------------------------------------------------------------------
# AIDE Plugin (API v2)
# ---------------------------------------------------------------------------

MARKDOWN_EXTENSIONS = {".md", ".markdown"}


class Md2PdfExportPlugin(AIDEPlugin):

    def __init__(self) -> None:
        self._chapter_break_level: int | None = 1
        self._margin_mm: float = 20.0

    @property
    def plugin_name(self) -> str:
        return "AIDE MD2PDF Export"

    @property
    def plugin_version(self) -> str:
        return "1.0.0"

    def initialize(self) -> None:
        print(f"[{self.plugin_name}] Initialiserad.")

    # ------------------------------------------------------------------
    # Deklarativa inställningar (API v2)
    # ------------------------------------------------------------------

    def get_settings_schema(self) -> list[dict]:
        return [
            {
                "key": "chapter_break_level",
                "type": "choice",
                "label": {
                    "sv": "Automatisk kapitelbrytning (sidbrytning före rubriker)",
                    "en": "Automatic chapter break (page break before headings)",
                },
                "default": "1",
                "options": [
                    {
                        "value": "1",
                        "label": {
                            "sv": "H1 — Ny sida vid varje huvudrubrik (#)",
                            "en": "H1 — New page before each main heading (#)",
                        },
                    },
                    {
                        "value": "2",
                        "label": {
                            "sv": "H1 + H2 — Ny sida vid huvud- (#) och underrubriker (##)",
                            "en": "H1 + H2 — New page before main (#) and subheadings (##)",
                        },
                    },
                    {
                        "value": "none",
                        "label": {
                            "sv": "Ingen — Flöda texten sammanhängande utan tvångsbrytning",
                            "en": "None — Flow text continuously without forced page breaks",
                        },
                    },
                ],
                "help": {
                    "sv": (
                        "Styr var PDF-motorn infogar automatiska sidbrytningar. "
                        "Välj 'H1' för klassisk bok-/kapitelindelning, 'H1 + H2' när varje "
                        "delavsnitt ska börja på en egen sida, eller 'Ingen' för korta "
                        "anteckningar där allt ska hänga ihop."
                    ),
                    "en": (
                        "Controls where automatic page breaks are inserted. "
                        "Choose 'H1' for classic chapter breaks, 'H1 + H2' to start each "
                        "subsection on a new page, or 'None' to flow short documents continuously."
                    ),
                },
            },
            {
                "key": "margin_mm",
                "type": "number",
                "label": {
                    "sv": "Sidmarginaler på A4 (mm)",
                    "en": "A4 page margins (mm)",
                },
                "default": 20,
                "min": 5,
                "max": 50,
                "help": {
                    "sv": "Likformig marginal runt hela A4-sidan i millimeter (standard: 20 mm, tillåtet: 5–50 mm).",
                    "en": "Uniform margin around the A4 page in millimeters (default: 20 mm, allowed: 5–50 mm).",
                },
            },
        ]

    def configure(self, values: dict) -> None:
        raw_break = str(values.get("chapter_break_level", "1")).strip().lower()
        if raw_break == "none":
            self._chapter_break_level = None
        elif raw_break in ("1", "2"):
            self._chapter_break_level = int(raw_break)
        else:
            self._chapter_break_level = 1

        try:
            margin = float(values.get("margin_mm", 20))
            if 5.0 <= margin <= 50.0:
                self._margin_mm = margin
        except (TypeError, ValueError):
            self._margin_mm = 20.0

    # ------------------------------------------------------------------
    # Exportör
    # ------------------------------------------------------------------

    def get_exporters(self):
        return {"md2pdf": self._export_md2pdf}

    def _export_md2pdf(
        self,
        project_name: str,
        source_roots: list[str],
        included_files: list[PluginFileInfo],
        export_dir: str,
        conflict_strategy,
        log_callback,
    ) -> str | None:
        md_files = [
            f for f in included_files
            if not f.is_binary and f.extension.lower() in MARKDOWN_EXTENSIONS
        ]

        if not md_files:
            log_callback(
                "⚠ Inga Markdown-filer (.md / .markdown) är markerade — "
                "markera minst en .md-fil (eller exportera som 'markdown' först)."
            )
            return None

        skipped_other = len(included_files) - len(md_files)
        if skipped_other > 0:
            log_callback(
                f"Obs: {skipped_other} icke-Markdown-fil(er) i urvalet hoppas över av md2pdf."
            )

        os.makedirs(export_dir, exist_ok=True)

        already_in_subfolder = (
            os.path.basename(os.path.normpath(str(export_dir))).lower() == "md2pdf"
        )
        subfolder_prefix = "" if already_in_subfolder else "md2pdf"

        config = RenderConfig(
            margin_mm=self._margin_mm,
            chapter_break_level=self._chapter_break_level,
        )

        written_count = 0
        for f in md_files:
            stem_rel, _ = os.path.splitext(f.relative_path)
            rel_target = f"{stem_rel}.pdf"
            if subfolder_prefix:
                rel_target = os.path.join(subfolder_prefix, rel_target)

            try:
                target = ensure_within_export_dir(export_dir, rel_target)
            except ExportBlocked as exc:
                log_callback(f"⚠ Hoppade över (osäker sökväg): {f.relative_path} ({exc})")
                continue

            resolved = resolve_target_path(target, conflict_strategy)
            if resolved is None:
                log_callback(f"Hoppade över befintlig fil: {target}")
                continue

            os.makedirs(os.path.dirname(resolved), exist_ok=True)

            try:
                src_path = Path(f.absolute_path)
                markdown_text = src_path.read_text(encoding="utf-8", errors="replace")
                pdf_bytes = render_markdown_to_pdf_bytes(
                    markdown_text=markdown_text,
                    config=config,
                    base_dir=src_path.parent,
                )
                with open(resolved, "wb") as out_fh:
                    out_fh.write(pdf_bytes)
                written_count += 1
                log_callback(f"MD2PDF skapad: {resolved}")
            except Exception as exc:
                log_callback(
                    f"⚠ Kunde inte skapa PDF för {f.relative_path} "
                    f"({type(exc).__name__}): {exc}"
                )

        if written_count == 0:
            return None

        out_dir = (
            os.path.abspath(export_dir)
            if already_in_subfolder
            else ensure_within_export_dir(export_dir, "md2pdf")
        )
        log_callback(
            f"MD2PDF-export klar: {written_count}/{len(md_files)} fil(er) i {out_dir}"
        )
        return out_dir
