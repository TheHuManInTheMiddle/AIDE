"""
ui/plugin_settings_window.py

Dynamiskt inställningsfönster för AIDE-plugins (API v2).

ARKITEKTURPRINCIP:
  - Plugins beskriver sitt schema deklarativt via `get_settings_schema()`,
    AIDE ritar motsvarande CustomTkinter-widgets här.
  - Noll plugin-specifik hårdkodning: fönstret känner aldrig till
    enskilda plugins vid namn.
  - Stödjer både direktöppning för en specifik plugin (t.ex. när det
    aktivt valda exportformatet tillhör en konfigurerbar plugin) och
    en dropdown överst för att växla mellan alla laddade plugins som
    exponerar ett inställningsschema.
"""

from __future__ import annotations

import tkinter as tk
from tkinter import filedialog
from typing import Any, Callable

import customtkinter as ctk

from core.plugin_base import AIDEPlugin
from core.plugin_settings import load_plugin_settings, save_plugin_settings
from ui import theme


def _resolve_localized(value: Any, lang: str, fallback: str = "") -> str:
    """Löser upp antingen en ren sträng eller en språkdict {'sv': ..., 'en': ...}."""
    if isinstance(value, dict):
        if lang in value and value[lang] is not None:
            return str(value[lang])
        if "en" in value and value["en"] is not None:
            return str(value["en"])
        for v in value.values():
            if v is not None:
                return str(v)
        return fallback
    if value is None:
        return fallback
    return str(value)


def _normalize_options(
    raw_options: Any, lang: str
) -> list[tuple[Any, str]]:
    """
    Normaliserar options från schema eller get_dynamic_options() till en
    lista av (value, display_label).
    """
    if not isinstance(raw_options, list):
        return []
    result: list[tuple[Any, str]] = []
    for item in raw_options:
        if isinstance(item, dict) and "value" in item:
            val = item["value"]
            lbl = _resolve_localized(item.get("label"), lang, fallback=str(val))
            result.append((val, lbl))
        elif item is not None:
            result.append((item, str(item)))
    return result


class PluginSettingsWindow(ctk.CTkToplevel):
    def __init__(
        self,
        parent,
        plugins: list[AIDEPlugin],
        initial_plugin: AIDEPlugin | None = None,
        context_provider: Callable[[], dict[str, Any]] | None = None,
        on_saved: Callable[[AIDEPlugin, dict[str, Any]], None] | None = None,
        localizer=None,
    ):
        super().__init__(parent)

        self.localizer = localizer or getattr(parent, "localizer", None)
        if self.localizer is None:
            from core.localization_core import LocalizationCore
            self.localizer = LocalizationCore()

        self._lang = getattr(self.localizer, "system_lang", "sv")
        self._plugins = list(plugins)
        self._by_name = {p.plugin_name: p for p in self._plugins}
        self._context_provider = context_provider or (lambda: {})
        self._on_saved = on_saved

        self._current_plugin: AIDEPlugin | None = (
            initial_plugin
            if initial_plugin in self._plugins
            else (self._plugins[0] if self._plugins else None)
        )

        # Håller referenser till aktiva fältläsare för aktuell plugin:
        # key -> Callable[[], Any]
        self._field_getters: dict[str, Callable[[], Any]] = {}

        self.title(self.localizer.get_text("plugin_settings_window_title"))
        self.geometry("640x640")
        self.minsize(520, 440)
        self.configure(fg_color=theme.COLOR_BG_MAIN)
        self.resizable(True, True)
        self.transient(parent)

        self._build_chrome()
        self._render_current_plugin()

    # ------------------------------------------------------------------
    # Yttre ram (topp-väljare + bottenknappar + scrollbar yta)
    # ------------------------------------------------------------------

    def _build_chrome(self) -> None:
        # Bottenraden packas FÖRST så den aldrig trycks ut ur fönstret
        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(fill="x", padx=16, pady=(8, 12), side="bottom")

        ctk.CTkButton(
            btn_frame,
            text=self.localizer.get_text("settings_cancel"),
            command=self.destroy,
            width=110,
            fg_color=theme.COLOR_GRAY_DARK,
            hover_color=theme.COLOR_GRAY,
        ).pack(side="right", padx=(8, 0))

        self.save_btn = ctk.CTkButton(
            btn_frame,
            text=self.localizer.get_text("settings_save"),
            command=self._save,
            width=110,
            fg_color=theme.COLOR_GREEN_DARK,
            hover_color=theme.COLOR_GREEN,
        )
        self.save_btn.pack(side="right")

        # Topprad med plugin-väljare
        top_frame = ctk.CTkFrame(self, corner_radius=10, fg_color=theme.COLOR_BG_PANEL)
        top_frame.pack(fill="x", padx=12, pady=(12, 6))

        ctk.CTkLabel(
            top_frame,
            text=self.localizer.get_text("plugin_settings_select_label"),
            font=theme.FONT_SECTION,
            text_color=theme.COLOR_TEXT_MUTED,
        ).pack(anchor="w", padx=16, pady=(10, 4))

        names = [p.plugin_name for p in self._plugins]
        initial_name = (
            self._current_plugin.plugin_name
            if self._current_plugin is not None
            else self.localizer.get_text("plugin_settings_none_available")
        )
        self.plugin_select_var = tk.StringVar(value=initial_name)
        self.plugin_menu = ctk.CTkOptionMenu(
            top_frame,
            values=names or [initial_name],
            variable=self.plugin_select_var,
            command=self._on_plugin_selected,
            fg_color=theme.COLOR_GRAY_DARK,
            button_color=theme.COLOR_GRAY,
            state="normal" if names else "disabled",
        )
        self.plugin_menu.pack(fill="x", padx=16, pady=(0, 12))

        # Scrollbar formuläryta
        self.scroll_frame = ctk.CTkScrollableFrame(
            self, corner_radius=10, fg_color=theme.COLOR_BG_PANEL
        )
        self.scroll_frame.pack(fill="both", expand=True, padx=12, pady=(0, 0))

    def _on_plugin_selected(self, selected_name: str) -> None:
        plugin = self._by_name.get(selected_name)
        if plugin is None or plugin is self._current_plugin:
            return
        self._current_plugin = plugin
        self._render_current_plugin()

    # ------------------------------------------------------------------
    # Dynamisk rendering av schema
    # ------------------------------------------------------------------

    def _clear_scroll_frame(self) -> None:
        for child in self.scroll_frame.winfo_children():
            child.destroy()
        self._field_getters.clear()

    def _render_current_plugin(self) -> None:
        self._clear_scroll_frame()

        if self._current_plugin is None:
            self.save_btn.configure(state="disabled")
            ctk.CTkLabel(
                self.scroll_frame,
                text=self.localizer.get_text("plugin_settings_none_available"),
                font=theme.FONT_UI,
                text_color=theme.COLOR_TEXT_MUTED,
            ).pack(anchor="w", padx=16, pady=20)
            return

        self.save_btn.configure(state="normal")
        schema = self._current_plugin.get_settings_schema() or []
        values = load_plugin_settings(self._current_plugin.plugin_name, schema)
        context = self._context_provider() or {}

        if not schema:
            ctk.CTkLabel(
                self.scroll_frame,
                text=self.localizer.get_text("plugin_settings_empty_schema"),
                font=theme.FONT_UI,
                text_color=theme.COLOR_TEXT_MUTED,
            ).pack(anchor="w", padx=16, pady=20)
            return

        for field in schema:
            if not isinstance(field, dict):
                continue
            self._render_field(field, values, context)

    def _render_field(
        self,
        field: dict[str, Any],
        values: dict[str, Any],
        context: dict[str, Any],
    ) -> None:
        key = field.get("key", "")
        ftype = field.get("type", "text")
        label_text = _resolve_localized(field.get("label"), self._lang, fallback=key)
        help_text = _resolve_localized(field.get("help"), self._lang, fallback="")

        if ftype == "info":
            info_box = ctk.CTkFrame(
                self.scroll_frame, corner_radius=8, fg_color=theme.COLOR_BG_PANEL_ALT
            )
            info_box.pack(fill="x", padx=16, pady=(10, 4))
            ctk.CTkLabel(
                info_box,
                text=label_text or help_text,
                font=theme.FONT_UI,
                text_color=theme.COLOR_TEXT_MUTED,
                wraplength=540,
                justify="left",
                anchor="w",
            ).pack(anchor="w", padx=12, pady=8)
            return

        if not key:
            return

        current_val = values.get(key, field.get("default"))

        # Rubrik för fältet (switch har egen etikett på switchen)
        if ftype != "switch":
            ctk.CTkLabel(
                self.scroll_frame,
                text=label_text,
                font=theme.FONT_UI,
                text_color=theme.COLOR_TEXT_PRIMARY,
                anchor="w",
            ).pack(anchor="w", padx=16, pady=(12, 2))

        if ftype == "switch":
            var = tk.BooleanVar(value=bool(current_val))
            sw = ctk.CTkSwitch(
                self.scroll_frame,
                text=label_text,
                variable=var,
                font=theme.FONT_UI,
                text_color=theme.COLOR_TEXT_PRIMARY,
                progress_color=theme.COLOR_BLUE,
            )
            sw.pack(anchor="w", padx=16, pady=(12, 2))
            self._field_getters[key] = var.get

        elif ftype == "text":
            var = tk.StringVar(value="" if current_val is None else str(current_val))
            entry = ctk.CTkEntry(
                self.scroll_frame,
                textvariable=var,
                fg_color=theme.COLOR_BG_PANEL_ALT,
            )
            entry.pack(fill="x", padx=16, pady=(0, 2))
            self._field_getters[key] = var.get

        elif ftype == "number":
            var = tk.StringVar(value="" if current_val is None else str(current_val))
            entry = ctk.CTkEntry(
                self.scroll_frame,
                textvariable=var,
                fg_color=theme.COLOR_BG_PANEL_ALT,
            )
            entry.pack(fill="x", padx=16, pady=(0, 2))
            self._field_getters[key] = var.get

        elif ftype == "choice":
            options = self._resolve_field_options(field, context)
            val_to_label = {str(v): lbl for v, lbl in options}
            label_to_val = {lbl: v for v, lbl in options}
            display_choices = [lbl for _, lbl in options] or [""]

            current_label = val_to_label.get(
                str(current_val), display_choices[0]
            )
            var = tk.StringVar(value=current_label)
            menu = ctk.CTkOptionMenu(
                self.scroll_frame,
                values=display_choices,
                variable=var,
                command=var.set,
                fg_color=theme.COLOR_GRAY_DARK,
                button_color=theme.COLOR_GRAY,
            )
            menu.set(current_label)
            menu.pack(fill="x", padx=16, pady=(0, 2))
            self._field_getters[key] = lambda v=var, m=label_to_val: m.get(v.get(), v.get())

        elif ftype == "multichoice":
            options = self._resolve_field_options(field, context)
            selected_set = {str(x) for x in (current_val or [])}

            # Behåll även tidigare sparade värden som ev. inte finns i aktuell skanning
            known_vals = {str(v) for v, _ in options}
            for extra in sorted(selected_set - known_vals):
                options.append((extra, extra))

            box = ctk.CTkFrame(
                self.scroll_frame, corner_radius=8, fg_color=theme.COLOR_BG_PANEL_ALT
            )
            box.pack(fill="x", padx=16, pady=(0, 2))

            if not options:
                ctk.CTkLabel(
                    box,
                    text=self.localizer.get_text("plugin_settings_no_options"),
                    font=theme.FONT_UI,
                    text_color=theme.COLOR_TEXT_MUTED,
                ).pack(anchor="w", padx=12, pady=8)
                self._field_getters[key] = lambda prev=list(selected_set): prev
            else:
                check_vars: list[tuple[str, tk.BooleanVar]] = []
                for opt_val, opt_label in options:
                    val_str = str(opt_val)
                    cb_var = tk.BooleanVar(value=(val_str in selected_set))
                    cb = ctk.CTkCheckBox(
                        box,
                        text=opt_label,
                        variable=cb_var,
                        font=theme.FONT_UI,
                        text_color=theme.COLOR_TEXT_PRIMARY,
                        fg_color=theme.COLOR_BLUE_DARK,
                        hover_color=theme.COLOR_BLUE,
                    )
                    cb.pack(anchor="w", padx=12, pady=4)
                    check_vars.append((val_str, cb_var))

                self._field_getters[key] = (
                    lambda cv=check_vars: [val for val, v in cv if v.get()]
                )

        elif ftype in ("file", "dir"):
            row = ctk.CTkFrame(self.scroll_frame, fg_color="transparent")
            row.pack(fill="x", padx=16, pady=(0, 2))

            var = tk.StringVar(value="" if current_val is None else str(current_val))
            entry = ctk.CTkEntry(
                row,
                textvariable=var,
                fg_color=theme.COLOR_BG_PANEL_ALT,
            )
            entry.pack(side="left", fill="x", expand=True, padx=(0, 8))

            def _browse(target_var=var, kind=ftype, title=label_text):
                if kind == "file":
                    chosen = filedialog.askopenfilename(title=title)
                else:
                    chosen = filedialog.askdirectory(title=title)
                if chosen:
                    target_var.set(chosen)

            ctk.CTkButton(
                row,
                text=self.localizer.get_text("plugin_settings_browse"),
                width=95,
                fg_color=theme.COLOR_GRAY_DARK,
                hover_color=theme.COLOR_GRAY,
                command=_browse,
            ).pack(side="right")

            self._field_getters[key] = var.get

        elif ftype == "list":
            initial_csv = ", ".join(str(x) for x in (current_val or []))
            var = tk.StringVar(value=initial_csv)
            entry = ctk.CTkEntry(
                self.scroll_frame,
                textvariable=var,
                fg_color=theme.COLOR_BG_PANEL_ALT,
            )
            entry.pack(fill="x", padx=16, pady=(0, 2))
            self._field_getters[key] = (
                lambda v=var: [x.strip() for x in v.get().split(",") if x.strip()]
            )

        if help_text:
            ctk.CTkLabel(
                self.scroll_frame,
                text=help_text,
                font=("Arial", 11),
                text_color=theme.COLOR_TEXT_MUTED,
                wraplength=550,
                justify="left",
                anchor="w",
            ).pack(anchor="w", padx=16, pady=(0, 4))

    def _resolve_field_options(
        self, field: dict[str, Any], context: dict[str, Any]
    ) -> list[tuple[Any, str]]:
        """Hämtar statiska eller dynamiska alternativ för choice/multichoice."""
        dynamic_source = field.get("dynamic_source")
        if dynamic_source and self._current_plugin is not None:
            try:
                dyn = self._current_plugin.get_dynamic_options(dynamic_source, context)
                normalized = _normalize_options(dyn, self._lang)
                if normalized:
                    return normalized
            except Exception:
                pass
        return _normalize_options(field.get("options"), self._lang)

    # ------------------------------------------------------------------
    # Spara & applicera omedelbart
    # ------------------------------------------------------------------

    def _save(self) -> None:
        if self._current_plugin is None:
            self.destroy()
            return

        schema = self._current_plugin.get_settings_schema() or []
        raw_values = {key: getter() for key, getter in self._field_getters.items()}

        save_plugin_settings(self._current_plugin.plugin_name, schema, raw_values)
        validated = load_plugin_settings(self._current_plugin.plugin_name, schema)
        self._current_plugin.configure(validated)

        if self._on_saved is not None:
            self._on_saved(self._current_plugin, validated)

        self.destroy()
