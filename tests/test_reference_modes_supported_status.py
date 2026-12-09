"""Reference Baseline supported-status contracts across all retained Desk modes."""

import configparser
import io
import logging
import sys
from pathlib import Path

import pytest

import http_server
import kardenwort_desk


REPO_ROOT = Path(__file__).resolve().parent.parent

RETAINED_CLI_SUBCOMMANDS = (
    "controller",
    "server",
    "desk",
    "db-status",
    "lookup",
    "render",
    "export",
    "export-selected",
    "import-selected",
    "reprocess",
    "retext",
    "batch-worker",
    "retext-worker",
    "progressive-worker",
    "edit-save",
    "merge",
    "restore",
    "migrate-tsvs-to-db",
)

FORBIDDEN_MARKERS = (
    "@deprecated",
    "[deprecated]",
    "maintenance-only",
)


def _load_ini(path: Path) -> configparser.ConfigParser:
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read(path, encoding="utf-8-sig")
    return cfg


def test_config_defaults_and_full_template_key_parity():
    for filename in ("config.ini", "config.ini.template"):
        cfg = _load_ini(REPO_ROOT / filename)
        assert cfg.get("storage", "backend") == "sqlite"
        assert cfg.getint("storage", "cache_ttl_seconds") == 86400
        assert cfg.get("sentences_mode", "delivery_mode") == "container"
        assert cfg.getboolean("ui", "launch_in_browser") is True
        assert cfg.get("rendering", "display_mode") == "progressive"
        assert cfg.getboolean("rendering", "auto_inject_updates") is True
        assert cfg.get("audio", "rmb_source") == "word_translation"
        assert cfg.getfloat("audio", "synthesis_timeout") == 30.0

    cfg_live = _load_ini(REPO_ROOT / "config.ini")
    cfg_tmpl = _load_ini(REPO_ROOT / "config.ini.template")
    assert set(cfg_live.sections()) == set(cfg_tmpl.sections())
    for section in cfg_live.sections():
        assert set(cfg_live[section].keys()) == set(cfg_tmpl[section].keys()), (
            f"Key mismatch between config.ini and config.ini.template in section [{section}]"
        )


def test_desk_configs_carry_zero_deprecation_or_frozen_markers():
    for filename in ("config.ini", "config.ini.template"):
        text = (REPO_ROOT / filename).read_text(encoding="utf-8").replace("\r\n", "\n")
        lowered = text.lower()
        assert "[deprecated]" not in lowered, f"{filename} still contains [DEPRECATED]"
        assert "deprecated" not in lowered, f"{filename} still contains deprecated wording"
        assert "frozen" not in lowered, f"{filename} still contains frozen wording"
        assert "maintenance-only" not in lowered, f"{filename} still contains maintenance-only wording"

        for expected_marker in (
            "backend = sqlite",
            "backend = tsv",
            "delivery_mode = container",
            "delivery_mode = multi_window",
            "launch_in_browser = true",
            "launch_in_browser = false",
            "display_mode = progressive",
            "display_mode = monolithic",
            "auto_inject_updates = true",
            "auto_inject_updates = false",
            "[goldendict]",
            "[merge]",
        ):
            assert expected_marker in text, f"{filename} missing supported mode marker: {expected_marker}"


def test_python_classes_and_cli_handlers_carry_clean_supported_docstrings():
    targets = (
        ("TsvStorageAdapter", kardenwort_desk.TsvStorageAdapter),
        ("http_server", http_server),
        ("http_server.cmd_server", http_server.cmd_server),
        ("wait_for_older_siblings_enrichment_in_batch", kardenwort_desk.wait_for_older_siblings_enrichment_in_batch),
        ("persist_default_language", kardenwort_desk.persist_default_language),
        ("persist_config_value", kardenwort_desk.persist_config_value),
        ("cmd_lookup", kardenwort_desk.cmd_lookup),
        ("cmd_render", kardenwort_desk.cmd_render),
        ("cmd_export", kardenwort_desk.cmd_export),
        ("cmd_export_selected", kardenwort_desk.cmd_export_selected),
        ("cmd_import_selected", kardenwort_desk.cmd_import_selected),
        ("cmd_reprocess", kardenwort_desk.cmd_reprocess),
        ("cmd_reprocess_worker", kardenwort_desk.cmd_reprocess_worker),
        ("cmd_retext", kardenwort_desk.cmd_retext),
        ("cmd_retext_worker", kardenwort_desk.cmd_retext_worker),
        ("cmd_progressive_worker", kardenwort_desk.cmd_progressive_worker),
        ("cmd_edit_save", kardenwort_desk.cmd_edit_save),
        ("cmd_merge", kardenwort_desk.cmd_merge),
        ("cmd_restore", kardenwort_desk.cmd_restore),
        ("cmd_migrate_tsvs_to_db", kardenwort_desk.cmd_migrate_tsvs_to_db),
    )
    for label, obj in targets:
        doc = obj.__doc__
        assert doc is not None and doc.strip(), f"{label} missing docstring"
        lowered = doc.lower()
        for forbidden in ("@deprecated", "[deprecated]", "deprecated", "frozen", "maintenance-only"):
            assert forbidden not in lowered, f"{label} docstring unexpectedly contains '{forbidden}'"


@pytest.mark.parametrize("subcommand", RETAINED_CLI_SUBCOMMANDS)
def test_all_cli_subcommands_display_supported_help_without_deprecation_markers(monkeypatch, subcommand):
    mock_out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", mock_out)
    monkeypatch.setattr(sys, "stderr", mock_out)
    monkeypatch.setattr(sys, "argv", ["kardenwort_desk.py", subcommand, "--help"])

    with pytest.raises(SystemExit) as excinfo:
        kardenwort_desk.main()

    assert excinfo.value.code == 0
    lowered = mock_out.getvalue().lower()
    for forbidden in ("[deprecated]", "deprecated", "frozen", "maintenance-only"):
        assert forbidden not in lowered, f"{subcommand} --help unexpectedly contained '{forbidden}'"


def test_top_level_cli_help_contains_no_deprecation_markers(monkeypatch):
    mock_out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", mock_out)
    monkeypatch.setattr(sys, "stderr", mock_out)
    monkeypatch.setattr(sys, "argv", ["kardenwort_desk.py", "--help"])

    with pytest.raises(SystemExit) as excinfo:
        kardenwort_desk.main()

    assert excinfo.value.code == 0
    lowered = mock_out.getvalue().lower()
    for forbidden in ("[deprecated]", "deprecated", "frozen", "maintenance-only"):
        assert forbidden not in lowered, f"Top-level --help unexpectedly contained '{forbidden}'"


def test_source_files_carry_zero_deprecation_annotations_and_retain_ahk_bridges():
    for rel_path in ("kardenwort_desk.py", "kardenwort_controller.py", "http_server.py", "web/js/app.js"):
        text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        lowered = text.lower()
        for marker in FORBIDDEN_MARKERS:
            assert marker not in lowered, f"{rel_path} still contains '{marker}'"

    controller_text = (REPO_ROOT / "kardenwort_controller.py").read_text(encoding="utf-8")
    assert "deprecated" not in controller_text.lower(), "kardenwort_controller.py still contains 'deprecated'"

    app_js = (REPO_ROOT / "web" / "js" / "app.js").read_text(encoding="utf-8")
    assert "deprecated" not in app_js.lower(), "web/js/app.js still contains 'deprecated'"
    for retained_fn in (
        "function isNativeAhkHost()",
        "function checkAhkHost()",
        "function selectedTokenOrder(",
        "function notifyAHKSelection()",
    ):
        assert retained_fn in app_js, f"web/js/app.js missing retained bridge helper: {retained_fn}"


def test_retained_modes_emit_zero_deprecation_warnings(monkeypatch, caplog, tmp_path):
    with caplog.at_level(logging.WARNING):
        for filename in ("config.ini", "config.ini.template"):
            cfg, paths, _, _ = kardenwort_desk.load_config(REPO_ROOT / filename)
            isolated_db = tmp_path / f"{filename}.db"
            cfg.set("storage", "sqlite_db_path", str(isolated_db))
            paths["sqlite_db_path"] = isolated_db
            paths["db_path"] = isolated_db

            cfg.set("storage", "backend", "sqlite")
            paths["storage_backend"] = "sqlite"
            sqlite_adapter = kardenwort_desk.get_storage_adapter(cfg, paths)
            assert getattr(sqlite_adapter, "backend_name", None) == "sqlite"

            cfg.set("storage", "backend", "tsv")
            paths["storage_backend"] = "tsv"
            tsv_adapter = kardenwort_desk.get_storage_adapter(cfg, paths)
            assert getattr(tsv_adapter, "backend_name", None) == "tsv"

        called = []
        monkeypatch.setattr(http_server, "run_controller", lambda args=None: called.append(args) or "ok")
        assert http_server.cmd_server(None) == "ok"
        assert called == [None]

    assert "deprecated" not in caplog.text.lower(), f"Unexpected deprecation warning logged: {caplog.text}"
