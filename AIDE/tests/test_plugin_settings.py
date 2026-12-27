import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from core.plugin_base import AIDEPlugin, PLUGIN_API_VERSION
from core.plugin_loader import discover_plugins
from core.plugin_settings import (
    get_plugin_settings_path,
    has_saved_plugin_settings,
    load_plugin_settings,
    save_plugin_settings,
    validate_and_merge_settings,
)


SAMPLE_SCHEMA = [
    {"key": "info_header", "type": "info", "label": "Hjälptext som inte ska sparas"},
    {"key": "onefile", "type": "switch", "default": True},
    {"key": "title", "type": "text", "default": "Standard"},
    {"key": "margin_mm", "type": "number", "default": 20, "min": 5, "max": 50},
    {"key": "ratio", "type": "number", "number_type": "float", "default": 1.5},
    {
        "key": "chapter_break",
        "type": "choice",
        "default": "1",
        "options": [
            {"value": "1", "label": "H1"},
            {"value": "2", "label": "H1 + H2"},
            {"value": "none", "label": "Ingen"},
        ],
    },
    {
        "key": "extra_dirs",
        "type": "multichoice",
        "default": ["assets"],
        "dynamic_source": "top_level_dirs",
    },
    {"key": "icon", "type": "file", "default": ""},
    {"key": "out_dir", "type": "dir", "default": ""},
    {"key": "hidden_imports", "type": "list", "default": ["pkg_a"]},
]


def test_plugin_api_version_is_2():
    assert PLUGIN_API_VERSION == 2


def test_validate_fills_defaults_and_ignores_info_and_unknown_keys():
    result = validate_and_merge_settings(SAMPLE_SCHEMA, {"unknown_key": 123})
    assert "info_header" not in result
    assert "unknown_key" not in result
    assert result == {
        "onefile": True,
        "title": "Standard",
        "margin_mm": 20,
        "ratio": 1.5,
        "chapter_break": "1",
        "extra_dirs": ["assets"],
        "icon": "",
        "out_dir": "",
        "hidden_imports": ["pkg_a"],
    }


def test_validate_coerces_types_and_clamps_numbers():
    raw = {
        "onefile": "false",
        "title": 42,
        "margin_mm": 999,       # kläms till max=50
        "ratio": "2.75",
        "chapter_break": "2",
        "extra_dirs": ["locales", "assets", "locales"],  # dedupliseras
        "hidden_imports": "mod_x, mod_y, mod_x",
    }
    result = validate_and_merge_settings(SAMPLE_SCHEMA, raw)
    assert result["onefile"] is False
    assert result["title"] == "42"
    assert result["margin_mm"] == 50
    assert result["ratio"] == 2.75
    assert result["chapter_break"] == "2"
    assert result["extra_dirs"] == ["locales", "assets"]
    assert result["hidden_imports"] == ["mod_x", "mod_y"]


def test_validate_falls_back_on_invalid_values():
    raw = {
        "onefile": "kanske",
        "margin_mm": "inte_ett_tal",
        "chapter_break": "ogiltigt_val",
        "extra_dirs": "inte_en_lista",
    }
    result = validate_and_merge_settings(SAMPLE_SCHEMA, raw)
    assert result["onefile"] is True
    assert result["margin_mm"] == 20
    assert result["chapter_break"] == "1"
    assert result["extra_dirs"] == ["assets"]


def test_save_and_load_plugin_settings_roundtrip(tmp_path):
    base = str(tmp_path / "plugins_cfg")
    assert has_saved_plugin_settings("Min Plugin / Test", base_dir=base) is False

    written = save_plugin_settings(
        "Min Plugin / Test",
        SAMPLE_SCHEMA,
        {"onefile": False, "margin_mm": 15, "hidden_imports": ["a", "b"]},
        base_dir=base,
    )
    assert os.path.isfile(written)
    assert has_saved_plugin_settings("Min Plugin / Test", base_dir=base) is True

    loaded = load_plugin_settings("Min Plugin / Test", SAMPLE_SCHEMA, base_dir=base)
    assert loaded["onefile"] is False
    assert loaded["margin_mm"] == 15
    assert loaded["hidden_imports"] == ["a", "b"]
    assert loaded["chapter_break"] == "1"


def test_load_survives_corrupt_json(tmp_path):
    base = str(tmp_path / "plugins_cfg")
    path = get_plugin_settings_path("BrokenJSON", base_dir=base)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("{ trasig json !!!")

    loaded = load_plugin_settings("BrokenJSON", SAMPLE_SCHEMA, base_dir=base)
    assert loaded["onefile"] is True
    assert loaded["margin_mm"] == 20


def test_discover_plugins_calls_configure_with_saved_settings(tmp_path):
    plugins_dir = tmp_path / "plugins"
    cfg_dir = str(tmp_path / "cfg")
    p_folder = plugins_dir / "configurable_plugin"
    p_folder.mkdir(parents=True)

    plugin_code = (
        "from core.plugin_base import AIDEPlugin\n"
        "class ConfigurablePlugin(AIDEPlugin):\n"
        "    def __init__(self):\n"
        "        self.configured_with = None\n"
        "    @property\n"
        "    def plugin_name(self):\n"
        "        return 'Configurable Plugin'\n"
        "    def get_settings_schema(self):\n"
        "        return [\n"
        "            {'key': 'mode', 'type': 'choice', 'default': 'fast', 'options': ['fast', 'safe']},\n"
        "            {'key': 'retries', 'type': 'number', 'default': 3},\n"
        "        ]\n"
        "    def configure(self, values):\n"
        "        self.configured_with = dict(values)\n"
    )
    (p_folder / "main_plugin.py").write_text(plugin_code, encoding="utf-8")

    # Spara en inställning i förväg
    schema = [
        {"key": "mode", "type": "choice", "default": "fast", "options": ["fast", "safe"]},
        {"key": "retries", "type": "number", "default": 3},
    ]
    save_plugin_settings("Configurable Plugin", schema, {"mode": "safe"}, base_dir=cfg_dir)

    discovered = discover_plugins(str(plugins_dir), settings_dir=cfg_dir)
    assert "Configurable Plugin" in discovered
    inst = discovered["Configurable Plugin"]
    assert inst.configured_with == {"mode": "safe", "retries": 3}


def test_discover_plugins_survives_crashing_configure(tmp_path):
    plugins_dir = tmp_path / "plugins"
    cfg_dir = str(tmp_path / "cfg")
    p_folder = plugins_dir / "bad_cfg_plugin"
    p_folder.mkdir(parents=True)

    plugin_code = (
        "from core.plugin_base import AIDEPlugin\n"
        "class BadCfgPlugin(AIDEPlugin):\n"
        "    @property\n"
        "    def plugin_name(self):\n"
        "        return 'Bad Cfg Plugin'\n"
        "    def get_settings_schema(self):\n"
        "        return [{'key': 'x', 'type': 'switch', 'default': True}]\n"
        "    def configure(self, values):\n"
        "        raise RuntimeError('configure exploderade')\n"
    )
    (p_folder / "main_plugin.py").write_text(plugin_code, encoding="utf-8")

    logs = []
    discovered = discover_plugins(str(plugins_dir), log_callback=logs.append, settings_dir=cfg_dir)
    assert "Bad Cfg Plugin" in discovered
    assert any("configure exploderade" in m for m in logs)
