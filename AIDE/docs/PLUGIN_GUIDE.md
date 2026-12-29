# Building a Plugin for A.I.D.E. (Plugin API v2)

**This guide is completely self-contained.** You do not need access to AIDE's
full source code to build a working plugin—only this document and the
two small interface definitions quoted below (`AIDEPlugin` and
`PluginFileInfo`). If you implement against the contract described here,
your plugin will work automatically when dropped into any AIDE installation.

---

## 1. What is AIDE?

AIDE (**A**rchive · **I**dentify · **D**etermine · **E**xport) is a local,
standalone desktop tool that:

1. **Archive** — collects files from one or more selected source folders
   (recursive directory scanning).
2. **Identify** — classifies each file (Code, Text, Configuration/Data, Web,
   Document, Image, Binary, Unknown) and flags potentially sensitive files.
3. **Determine** — lets the user decide, via tree checkboxes, the exact
   files (and directory structures) to include in the output.
4. **Export** — builds a finished package (Markdown/Text/Tree/JSON, or any
   custom format added by a plugin) into an output folder.

Plugins hook into these four phases—and in **Plugin API v2**, can also
declare rich settings schemas that AIDE automatically renders in its unified
**Plugin Settings** dialog.

---

## 2. Where a Plugin Lives

```text
AIDE/
└── plugins/
    └── my_plugin_name/         ← any folder name; no registration file required
        └── main_plugin.py      ← MUST be named exactly main_plugin.py
```

AIDE also supports packaged `.gbp` plugins (ZIP archives containing
`main_plugin.py` and an optional `dependencies/` folder, built using AIDE's
built-in `gbp` exporter).

At startup, AIDE scans `plugins/`. Every subdirectory containing
`main_plugin.py` (or a `.gbp` archive) with at least one subclass of
`AIDEPlugin` is discovered, instantiated, initialized, and configured
automatically.

A broken plugin (e.g., an import error or crash in `initialize()`) is caught,
logged, and skipped—it will never crash AIDE or block other plugins from
loading.

---

## 3. The Contract: `AIDEPlugin` (API v2)

This is the entire public surface area. Your plugin class inherits from
`AIDEPlugin` and only *must* implement `plugin_name`. Every other method has
a safe no-op default and can be overridden selectively.

```python
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Callable, Optional

PLUGIN_API_VERSION = 2


@dataclass(frozen=True)
class PluginFileInfo:
    """Read-only, stable view of a scanned file passed by AIDE to plugins."""
    relative_path: str      # e.g. "src/core/router.py"
    absolute_path: str      # full path on disk
    filename: str           # e.g. "router.py"
    extension: str          # e.g. ".py" (lowercase, includes leading dot)
    category: str           # AIDE category, e.g. "Kod", "Text", "Okänd"
    size_bytes: int
    is_sensitive: bool      # flagged by AIDE's built-in sensitivity detector
    is_binary: bool


class AIDEPlugin(ABC):

    @property
    @abstractmethod
    def plugin_name(self) -> str:
        """Short, unique display name, e.g. 'My Export Plugin'."""
        raise NotImplementedError

    @property
    def plugin_version(self) -> str:
        return "0.1.0"

    # --- Lifecycle ---

    def initialize(self) -> None:
        """Called once immediately after AIDE loads the plugin."""
        pass

    def shutdown(self) -> None:
        """Called on application exit. Must never raise an exception."""
        pass

    # --- Declarative Settings (API v2 — optional) ---

    def get_settings_schema(self) -> list[dict[str, Any]]:
        """
        Return a list of field definitions rendered in AIDE's unified
        Plugin Settings window. Return [] if your plugin has no settings.
        """
        return []

    def get_dynamic_options(
        self, source_key: str, context: dict[str, Any]
    ) -> list[dict[str, Any]] | list[str]:
        """
        Called when a schema field defines 'dynamic_source'.
        `context` contains current scan state:
          - "source_roots": list[str]
          - "scanned_files": list[PluginFileInfo]
          - "included_files": list[PluginFileInfo]
        """
        return []

    def configure(self, values: dict[str, Any]) -> None:
        """
        Called by AIDE on startup (with saved + schema-validated values)
        and immediately whenever the user clicks Save in Plugin Settings.
        """
        pass

    # --- Identify Phase ---

    def on_classify(self, file_info: PluginFileInfo) -> Optional[dict]:
        """
        Called for each file classified as "Okänd" (Unknown) by AIDE's core
        classifier. Return None to leave unchanged, or a dict:
            {"category": "...", "language": "...", "is_sensitive": bool}
        """
        return None

    # --- Determine Phase ---

    def on_scan_complete(self, files: list[PluginFileInfo]) -> None:
        """Informational hook after a scan finishes. Return value is ignored."""
        pass

    def on_before_export(
        self, files: list[PluginFileInfo]
    ) -> Optional[list[PluginFileInfo]]:
        """
        Called with the user's checked files right before export.
        Return None to keep selection as-is, or return a new filtered/reordered
        list. Must NOT write or delete files on disk here.
        """
        return None

    # --- Export Phase ---

    def get_exporters(self) -> dict[str, Callable]:
        """
        Register custom export formats: {"format_name": exporter_callable}.
        "format_name" appears in AIDE's export format dropdown.
        """
        return {}
```

**Reserved format names:** `markdown`, `text`, `tree`, and `json` are
built into AIDE. If a plugin attempts to register any of those names, AIDE
logs a warning and skips it.

---

## 4. Minimal Example

```python
# plugins/hello_plugin/main_plugin.py

from core.plugin_base import AIDEPlugin, PluginFileInfo


class HelloPlugin(AIDEPlugin):

    @property
    def plugin_name(self) -> str:
        return "Hello Plugin"

    def on_scan_complete(self, files: list[PluginFileInfo]) -> None:
        print(f"[Hello Plugin] Scan discovered {len(files)} files.")
```

Drop `hello_plugin/` into `plugins/` and start AIDE. No extra setup is
needed.

> **Import path:** `from core.plugin_base import ...` works out of the box
> because AIDE runs plugins with the application root on `sys.path`.

---

## 5. Declarative Plugin Settings (API v2)

Instead of building custom Tkinter windows per plugin, API v2 lets your
plugin return a declarative schema from `get_settings_schema()`. AIDE
automatically:

- Renders native, themed controls in **Plugin Settings** (and auto-selects
  your plugin when its export format is active).
- Validates and type-coerces all values against your schema.
- Persists settings atomically in the user's config directory
  (`%APPDATA%/AIDE/plugins/<plugin_id>.json` on Windows,
  `~/.config/aide/plugins/<plugin_id>.json` on Linux/macOS)—so settings
  survive `.gbp` runtime cleanups and AIDE upgrades.
- Passes the merged, validated dictionary into `configure(values)` on
  startup and immediately when the user saves changes.

### Supported Field Types (`"type"`)

| Type | Python Value | UI Control | Extra Schema Keys |
| :--- | :--- | :--- | :--- |
| `"switch"` | `bool` | Toggle switch | `default` (`bool`) |
| `"text"` | `str` | Single-line text entry | `default` (`str`) |
| `"number"` | `int` or `float` | Numeric entry (clamped) | `default`, `min`, `max`, `number_type` (`"int"` / `"float"`) |
| `"choice"` | `str` | Dropdown menu | `default`, `options`, optional `dynamic_source` |
| `"multichoice"` | `list[str]` | Checkbox group | `default`, `options`, optional `dynamic_source` |
| `"file"` | `str` | Path entry + file dialog | `default` |
| `"dir"` | `str` | Path entry + folder dialog | `default` |
| `"list"` | `list[str]` | Comma-separated entry | `default` (`list[str]`) |
| `"info"` | *(not saved)* | Read-only info banner | `label` or `help` |

Both `label` and `help` accept either a plain string or a localized
dictionary (`{"en": "...", "sv": "..."}`).

### Complete Settings Example (Including `dynamic_source`)

```python
from typing import Any
from core.plugin_base import AIDEPlugin


class ConfigurableExporterPlugin(AIDEPlugin):

    def __init__(self) -> None:
        self._include_assets = True
        self._margin_mm = 20
        self._selected_dirs: list[str] = []

    @property
    def plugin_name(self) -> str:
        return "Configurable Exporter"

    def get_settings_schema(self) -> list[dict[str, Any]]:
        return [
            {
                "key": "info_banner",
                "type": "info",
                "label": {
                    "en": "Configure export behavior below. Settings are saved automatically.",
                    "sv": "Konfigurera exportbeteende nedan. Inställningar sparas automatiskt.",
                },
            },
            {
                "key": "include_assets",
                "type": "switch",
                "label": {"en": "Bundle static assets", "sv": "Baka in statiska resurser"},
                "default": True,
            },
            {
                "key": "margin_mm",
                "type": "number",
                "label": {"en": "Page margin (mm)", "sv": "Sidmarginal (mm)"},
                "default": 20,
                "min": 5,
                "max": 50,
            },
            {
                "key": "extra_dirs",
                "type": "multichoice",
                "label": {"en": "Extra source folders", "sv": "Extra källmappar"},
                "default": [],
                "dynamic_source": "top_level_dirs",
                "help": {
                    "en": "Populated dynamically from the currently scanned source roots.",
                    "sv": "Fylls i dynamiskt från aktuella skannade källmappar.",
                },
            },
        ]

    def get_dynamic_options(
        self, source_key: str, context: dict[str, Any]
    ) -> list[dict[str, Any]]:
        if source_key == "top_level_dirs":
            import os
            roots = context.get("source_roots") or []
            dirs = sorted({
                entry
                for root in roots if os.path.isdir(root)
                for entry in os.listdir(root)
                if not entry.startswith(".") and os.path.isdir(os.path.join(root, entry))
            })
            return [{"value": d, "label": f"{d}/"} for d in dirs]
        return []

    def configure(self, values: dict[str, Any]) -> None:
        self._include_assets = bool(values.get("include_assets", True))
        self._margin_mm = int(values.get("margin_mm", 20))
        self._selected_dirs = list(values.get("extra_dirs") or [])
```

---

## 6. Building a Custom Exporter

The most common plugin type registers a new export format via
`get_exporters()`:

```python
from core.security import ConflictStrategy, ensure_within_export_dir, resolve_target_path


def my_exporter(
    project_name: str,
    source_roots: list[str],
    included_files: list[PluginFileInfo],
    export_dir: str,
    conflict_strategy: ConflictStrategy,
    log_callback,        # Callable[[str], None] — writes to AIDE's UI log
) -> str | None:
    """
    Build and write your package inside `export_dir`.
    Return the written file/directory path, or None if skipped or failed.
    """
    target = ensure_within_export_dir(export_dir, f"{project_name}.custom")
    resolved = resolve_target_path(target, conflict_strategy)
    if resolved is None:
        log_callback(f"Skipped existing file: {target}")
        return None

    # Write output to `resolved` ...
    log_callback(f"Custom export created: {resolved}")
    return resolved
```

Register it in your plugin class:

```python
class MyPlugin(AIDEPlugin):
    @property
    def plugin_name(self) -> str:
        return "My Plugin"

    def get_exporters(self):
        return {"custom": my_exporter}
```

### Included Reference Implementations

AIDE ships with several real plugins you can inspect and copy from:
- `plugins/example_plugin/main_plugin.py` — demonstrates all four lifecycle/phase hooks.
- `plugins/md2pdf_export/main_plugin.py` — Markdown-to-PDF exporter using API v2 settings (`choice` and `number`).
- `plugins/exe_builder/main_plugin.py` & `plugins/gbp_packager/main_plugin.py` — advanced builders using `dynamic_source="top_level_dirs"`, `list`, `file`, and `switch` fields.

---

## 7. Security Model & Rules for Plugins

### Execution & Trust Model
AIDE plugins are loaded and executed as **trusted Python code inside the
same process and with the exact same OS user permissions as AIDE itself**.
AIDE does **not** run plugins inside an OS-level sandbox or container. Only
install `.gbp` archives or `main_plugin.py` plugins from authors and sources
you trust.

### Security Rules for Plugin Authors
AIDE's core principle is that it **never deletes or overwrites user files
automatically**. Your plugin must uphold the same guarantees:

1. **Never write outside `export_dir`.** Always validate target paths with
   `core.security.ensure_within_export_dir(export_dir, relative_target)`.
2. **Respect `conflict_strategy`.** Use
   `core.security.resolve_target_path(target, conflict_strategy)` so user
   choices (`OVERWRITE`, `NEW_VERSION`, `SKIP`) are honored consistently.
3. **Never modify or delete source files (`file_info.absolute_path`).**
   Source files are strictly read-only.
4. **Never leak sensitive files into bundles.** Respect `file_info.is_sensitive`
   (and `core.classifier.match_sensitive()` if scanning extra directories).
5. **Log errors instead of crashing silently.** Report problems via
   `log_callback(...)` and return `None` when an export cannot complete.
6. **Never assume you are the only active plugin.** Multiple plugins may be
   loaded simultaneously.

---

## 8. Standalone Testing

You can test your plugin's loading, settings validation, and hooks without
launching the GUI:

```python
from core.plugin_base import PluginFileInfo
from core.plugin_loader import discover_plugins
from core.plugin_settings import validate_and_merge_settings

plugins = discover_plugins("./plugins")
assert "My Plugin" in plugins

plugin = plugins["My Plugin"]
merged = validate_and_merge_settings(plugin.get_settings_schema(), {"margin_mm": 15})
plugin.configure(merged)
```

See `tests/test_plugin_loader.py` and `tests/test_plugin_settings.py` for
complete unit test examples.

---

## 9. Pre-Release Checklist

- [ ] `plugin_name` is unique and descriptive.
- [ ] All file writes are constrained to `export_dir` via `ensure_within_export_dir()`.
- [ ] `conflict_strategy` is respected via `resolve_target_path()`.
- [ ] Sensitive files (`is_sensitive`) are never silently bundled into exports.
- [ ] All `get_settings_schema()` fields declare explicit types and valid defaults.
- [ ] `configure()` handles any valid schema dictionary safely without raising.
- [ ] Tested standalone via `discover_plugins()` and `validate_and_merge_settings()`.
