"""Shared test helpers for Dict config extraction and Desk-lookup test fixtures."""

import json
import re

import kardenwort_desk as desk


def extract_dict_article_config(html_text: str) -> dict:
    """Extract and parse the per-article `.kw-article-config` JSON island."""
    match = re.search(
        r'<script[^>]*\bclass="kw-article-config"[^>]*>(.*?)</script>',
        html_text,
        flags=re.DOTALL,
    )
    assert match is not None, "Missing Dict .kw-article-config island"
    return json.loads(match.group(1).strip() or "{}")


def _resolve_role_fields(resolved_paths, headers):
    if resolved_paths and "anki_mapping_file" in resolved_paths:
        mapping = desk.load_anki_mapping(resolved_paths["anki_mapping_file"])
        return desk.get_role_fields(mapping, headers)
    return {}


def _resolve_audio_ui_flags(config) -> dict:
    if config is None or not config.has_section(desk.SEC_AUDIO):
        return {}
    audio = config[desk.SEC_AUDIO]
    return {
        "audio_lmb_play": audio.get("lmb_play", "false").strip().lower() == "true",
        "audio_rmb_play": audio.get("rmb_play", "false").strip().lower() == "true",
        "audio_rmb_source": audio.get("rmb_source", "lemma").strip().lower(),
    }


def render_desk_lookup_shell(
    text,
    language,
    target_lang,
    config,
    resolved_paths,
    zid,
    headers,
    data_rows,
    sentence_translation="",
    *,
    theme="compact",
    server_enabled=True,
    server_url="",
    server_port=None,
    api_token="",
    session_zid=None,
    fingerprint="",
    auto_save_on_close=True,
    is_lookup=True,
    sort_rows=True,
    row_occurrence_targets=None,
) -> str:
    """Render a standalone Browser Desk (`web/index.html`) shell configured as a hydrated fixture."""
    eff_zid = session_zid if session_zid is not None else zid
    headers, data_rows = desk._attach_sqlite_manifest_token_order(
        headers,
        data_rows,
        eff_zid,
        config,
        resolved_paths,
    )
    role_fields = _resolve_role_fields(resolved_paths, headers)
    rows_out = (
        desk.sort_rows_by_frequency(data_rows, headers, language, config, resolved_paths, role_fields=role_fields)
        if sort_rows
        else [list(r) for r in (data_rows or [])]
    )

    ui_cfg = dict(desk.resolve_ui_config(config))
    ui_cfg.update(_resolve_audio_ui_flags(config))
    selected_col = role_fields.get("selected")
    ui_cfg["has_highlight_col"] = bool(
        (selected_col and selected_col in (headers or []))
        or any(str(h).strip().lower() in ("deskselected", "selected", "highlight") for h in (headers or []))
    )
    ui_cfg["server_port"] = 18335 if server_port is None else int(server_port)
    ui_cfg["server_enabled"] = bool(server_enabled)
    ui_cfg["auto_save_on_close"] = bool(auto_save_on_close)
    ui_cfg["role_fields"] = dict(role_fields)
    ui_cfg.pop("server_api_key", None)
    eff_token = api_token if server_enabled else ""
    resolved_server_url = (
        str(server_url)
        if server_url
        else (f"http://127.0.0.1:{int(server_port)}" if (server_enabled and server_port is not None) else "")
    )

    session_data = {
        "zid": str(eff_zid or ""),
        "session_zid": str(eff_zid or ""),
        "language": str(language or ""),
        "target_lang": str(target_lang or ""),
        "source_text": str(text or ""),
        "sentence_translation": str(sentence_translation or ""),
        "headers": list(headers or []),
        "data_rows": rows_out,
        "role_fields": dict(role_fields),
        "server_enabled": bool(server_enabled),
        "api_token": eff_token,
        "fingerprint": "" if fingerprint is None else str(fingerprint),
        "is_lookup": bool(is_lookup),
    }
    if resolved_server_url:
        session_data["server_url"] = resolved_server_url
    if row_occurrence_targets is not None:
        session_data["row_occurrence_targets"] = row_occurrence_targets

    bootstrap_payload = {
        "ui_config": ui_cfg,
        "session_data": session_data,
        "zid": str(eff_zid or ""),
        "session_zid": str(eff_zid or ""),
        "language": str(language or ""),
        "target_language": str(target_lang or ""),
        "target_lang": str(target_lang or ""),
        "is_lookup": bool(is_lookup),
        "api_token": eff_token,
        "headers": list(headers or []),
        "data_rows": rows_out,
        "role_fields": dict(role_fields),
    }
    if resolved_server_url:
        bootstrap_payload["server_url"] = resolved_server_url

    return desk.render_declarative_web_shell(
        bootstrap_payload,
        theme=theme,
        lemma_col_name=role_fields.get("lemma", "WordSource"),
        inflected_col_name=role_fields.get("inflected", "WordSourceInflectedForm"),
        trans_col_name=role_fields.get("word_translation", "WordDestination"),
    )
