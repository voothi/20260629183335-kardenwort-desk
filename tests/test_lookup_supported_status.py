import io
import logging
import sys
from pathlib import Path

import pytest

import kardenwort_desk


REPO_ROOT = Path(__file__).resolve().parent.parent


def _extract_ini_section(text: str, section_header: str) -> str:
    normalized = text.replace("\r\n", "\n")
    start = normalized.index(section_header)
    next_section = normalized.find("\n[", start + len(section_header))
    return normalized[start:] if next_section == -1 else normalized[start:next_section]


def test_lookup_help_describes_supported_goldendict_status(monkeypatch):
    mock_out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", mock_out)
    monkeypatch.setattr(sys, "stderr", mock_out)
    monkeypatch.setattr(sys, "argv", ["kardenwort_desk.py", "lookup", "--help"])

    with pytest.raises(SystemExit) as excinfo:
        kardenwort_desk.main()

    assert excinfo.value.code == 0
    help_text = mock_out.getvalue()
    assert "GoldenDict" in help_text
    assert "[DEPRECATED]" not in help_text
    assert "frozen" not in help_text.lower()


def test_cmd_lookup_outputs_clean_article_without_deprecation_warning(monkeypatch, caplog):
    monkeypatch.setattr(
        kardenwort_desk,
        "core_lookup",
        lambda **kwargs: {"html": "<div>clean-lookup-output</div>"},
    )
    mock_stdout = io.StringIO()
    monkeypatch.setattr(sys, "__stdout__", mock_stdout)
    monkeypatch.setattr(sys, "stdout", mock_stdout)

    args = kardenwort_desk.argparse.Namespace(
        text="Haus",
        language="de",
        target_lang="en",
        config=None,
        format="html",
        text_mode="single",
        sections=None,
        lemma_columns=None,
        theme=None,
        no_headings=False,
        disable_css=False,
        zid="20261101153500",
        bypass_lang_check=True,
        storage=None,
        sentence_match_strategy=None,
        no_checksum_lookup=False,
    )

    with caplog.at_level(logging.WARNING):
        with pytest.raises(SystemExit) as excinfo:
            kardenwort_desk.cmd_lookup(args)

    assert excinfo.value.code == 0
    assert mock_stdout.getvalue().strip() == "<div>clean-lookup-output</div>"
    assert "DEPRECATED" not in caplog.text


def test_goldendict_entrypoints_and_config_carry_no_deprecation_markers():
    for fn in (
        kardenwort_desk.run_lookup_flow,
        kardenwort_desk.render_lookup_html,
        kardenwort_desk._render_lookup_html_impl,
        kardenwort_desk.core_lookup,
        kardenwort_desk.cmd_lookup,
    ):
        assert fn.__doc__ is not None and fn.__doc__.strip(), f"{fn.__name__} missing docstring"
        assert "@deprecated" not in fn.__doc__, f"{fn.__name__} docstring still contains @deprecated"
        assert "frozen" not in fn.__doc__.lower(), f"{fn.__name__} docstring still mentions frozen"

    app_js = (REPO_ROOT / "web" / "js" / "app.js").read_text(encoding="utf-8")
    assert "@deprecated GoldenDict" not in app_js

    controller_py = (REPO_ROOT / "kardenwort_controller.py").read_text(encoding="utf-8")
    assert "@deprecated GoldenDict" not in controller_py

    for ini_name in ("config.ini", "config.ini.template"):
        ini_text = (REPO_ROOT / ini_name).read_text(encoding="utf-8")
        gd_section = _extract_ini_section(ini_text, "[goldendict]")
        assert "DEPRECATED" not in gd_section, f"{ini_name} [goldendict] still contains DEPRECATED"
