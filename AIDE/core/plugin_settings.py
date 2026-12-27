"""
core/plugin_settings.py

Deklarativ schema-validering och säker JSON-persistens för AIDE-plugins.
Innehåller 0 GUI-beroenden så att all logik kan testas isolerat och
användas både vid uppstart (core/plugin_loader.py) och från UI:t
(ui/plugin_settings_window.py).

Säkerhet & Livscykel:
  - Eftersom .gbp-plugins extraheras till en tillfällig temp/-katalog
    som rensas vid varje uppstart (GbpRuntime.cleanup_all), lagras
    plugin-inställningar i användarens konfigurationskatalog:
    %APPDATA%/AIDE/plugins/<safe_plugin_id>.json (eller ~/.config/aide/plugins/).
  - Alla fält typsäkras och normaliseras mot pluginets schema. Okända
    nycklar filtreras bort och trasiga/ogiltiga värden faller tillbaka
    deterministiskt till respektive fälts `default`.
  - Skrivning sker atomiskt via temporärfil + os.replace() så att en
    krasch eller strömavbrott aldrig lämnar en halvskriven JSON-fil.
"""

from __future__ import annotations

import json
import os
import tempfile
from typing import Any

from core.security import sanitize_filename
from core.settings import CONFIG_DIR

PLUGIN_SETTINGS_DIR = os.path.join(CONFIG_DIR, "plugins")

VALID_FIELD_TYPES = {
    "switch",
    "text",
    "number",
    "choice",
    "multichoice",
    "file",
    "dir",
    "list",
    "info",
}


def get_plugin_settings_path(
    plugin_name: str, base_dir: str = PLUGIN_SETTINGS_DIR
) -> str:
    """Returnerar säker, sanerad JSON-sökväg för en given plugin."""
    safe_id = sanitize_filename(plugin_name, fallback="unnamed_plugin")
    return os.path.join(base_dir, f"{safe_id}.json")


def _extract_option_values(options: Any) -> list[Any]:
    """Extraherar tillåtna värden från en schema-fälts 'options'-lista."""
    if not isinstance(options, list):
        return []
    values = []
    for opt in options:
        if isinstance(opt, dict) and "value" in opt:
            values.append(opt["value"])
        else:
            values.append(opt)
    return values


def _coerce_field_value(field: dict[str, Any], raw_value: Any) -> Any:
    """
    Typsäkrar och validerar ett enskilt fältvärde mot dess schema-definition.
    Faller tillbaka på fältets default-värde om inkommande värde är ogiltigt.
    """
    ftype = field.get("type", "text")
    default = field.get("default")

    if ftype == "switch":
        default_bool = bool(default) if default is not None else False
        if isinstance(raw_value, bool):
            return raw_value
        if isinstance(raw_value, (int, float)) and raw_value in (0, 1):
            return bool(raw_value)
        if isinstance(raw_value, str):
            low = raw_value.strip().lower()
            if low in ("true", "1", "yes", "ja", "on"):
                return True
            if low in ("false", "0", "no", "nej", "off"):
                return False
        return default_bool

    if ftype in ("text", "file", "dir"):
        default_str = str(default) if default is not None else ""
        if raw_value is None:
            return default_str
        if isinstance(raw_value, (str, int, float)):
            return str(raw_value)
        return default_str

    if ftype == "number":
        use_float = isinstance(default, float) or field.get("number_type") == "float"
        min_val = field.get("min")
        max_val = field.get("max")

        def _clamp(num: int | float) -> int | float:
            if min_val is not None and num < min_val:
                num = min_val
            if max_val is not None and num > max_val:
                num = max_val
            return float(num) if use_float else int(round(num))

        fallback = default if isinstance(default, (int, float)) and not isinstance(default, bool) else (0.0 if use_float else 0)
        if raw_value is None or isinstance(raw_value, bool):
            return _clamp(fallback)
        try:
            parsed = float(raw_value) if use_float else int(float(str(raw_value).strip()))
            return _clamp(parsed)
        except (ValueError, TypeError):
            return _clamp(fallback)

    if ftype == "choice":
        allowed = _extract_option_values(field.get("options"))
        fallback = default if default is not None else (allowed[0] if allowed else "")
        if not allowed:
            return str(raw_value) if raw_value is not None else str(fallback)
        if raw_value in allowed:
            return raw_value
        # Tillåt strängmatchning om JSON serialiserat tal/bool som sträng eller vice versa
        for opt_val in allowed:
            if str(opt_val) == str(raw_value):
                return opt_val
        return fallback

    if ftype == "multichoice":
        allowed = _extract_option_values(field.get("options"))
        has_dynamic = bool(field.get("dynamic_source"))
        default_list = [str(x) for x in default] if isinstance(default, list) else []

        if not isinstance(raw_value, list):
            candidate = default_list
        else:
            candidate = [str(x) for x in raw_value if x is not None]

        # Filtrera mot fasta options om inga dynamiska källor styr fältet
        if allowed and not has_dynamic:
            allowed_str = {str(a) for a in allowed}
            candidate = [x for x in candidate if x in allowed_str]

        # Behåll ordning men ta bort dubbletter
        seen: set[str] = set()
        deduped: list[str] = []
        for item in candidate:
            if item not in seen:
                seen.add(item)
                deduped.append(item)
        return deduped

    if ftype == "list":
        default_list = [str(x).strip() for x in default if str(x).strip()] if isinstance(default, list) else []
        if isinstance(raw_value, str):
            items = [x.strip() for x in raw_value.split(",") if x.strip()]
        elif isinstance(raw_value, list):
            items = [str(x).strip() for x in raw_value if x is not None and str(x).strip()]
        else:
            items = default_list

        seen = set()
        deduped = []
        for item in items:
            if item not in seen:
                seen.add(item)
                deduped.append(item)
        return deduped

    return default


def validate_and_merge_settings(
    schema: list[dict[str, Any]],
    raw_values: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Validerar och slår samman sparade/inkommande värden mot pluginets schema.
    - Fyller i saknade nycklar med fältets `default`.
    - Ignorerar fält av typen 'info' (ren visuell hjälptext).
    - Ignorerar okända nycklar som inte finns i schemat.
    """
    if not isinstance(schema, list):
        return {}

    incoming = raw_values if isinstance(raw_values, dict) else {}
    validated: dict[str, Any] = {}

    for field in schema:
        if not isinstance(field, dict):
            continue
        key = field.get("key")
        ftype = field.get("type", "text")
        if not key or not isinstance(key, str):
            continue
        if ftype == "info":
            continue
        if ftype not in VALID_FIELD_TYPES:
            continue

        if key in incoming:
            validated[key] = _coerce_field_value(field, incoming[key])
        else:
            validated[key] = _coerce_field_value(field, field.get("default"))

    return validated


def has_saved_plugin_settings(
    plugin_name: str, base_dir: str = PLUGIN_SETTINGS_DIR
) -> bool:
    """Returnerar True om det redan finns en sparad inställningsfil på disk."""
    return os.path.isfile(get_plugin_settings_path(plugin_name, base_dir=base_dir))


def load_plugin_settings(
    plugin_name: str,
    schema: list[dict[str, Any]],
    base_dir: str = PLUGIN_SETTINGS_DIR,
) -> dict[str, Any]:
    """
    Läser sparade inställningar för pluginet och returnerar en validerad
    dict komplett med defaults. Trasig JSON kraschar aldrig — faller
    tillbaka på schema-defaults.
    """
    if not schema:
        return {}

    path = get_plugin_settings_path(plugin_name, base_dir=base_dir)
    raw_data: dict[str, Any] = {}

    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                raw_data = loaded
        except (OSError, json.JSONDecodeError):
            raw_data = {}

    return validate_and_merge_settings(schema, raw_data)


def save_plugin_settings(
    plugin_name: str,
    schema: list[dict[str, Any]],
    values: dict[str, Any],
    base_dir: str = PLUGIN_SETTINGS_DIR,
) -> str:
    """
    Validerar `values` mot `schema` och skriver resultatet atomiskt till
    disk. Returnerar den skrivna filsökvägen.
    """
    validated = validate_and_merge_settings(schema, values)
    target = get_plugin_settings_path(plugin_name, base_dir=base_dir)
    os.makedirs(os.path.dirname(target), exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(
        prefix=".tmp_plugin_cfg_",
        suffix=".json",
        dir=os.path.dirname(target),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(validated, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_path, target)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise

    return target
