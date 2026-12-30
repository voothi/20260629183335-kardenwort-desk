"""Consolidated session-cached static architectural fitness and contract suite (E0)."""
from __future__ import annotations

import ast
import concurrent.futures
import configparser
import json
import re
import sqlite3
import subprocess
import urllib.parse
from collections.abc import Mapping, Sequence
from pathlib import Path

import jsonschema
import pytest

import kardenwort_desk as desk
import kardenwort_isolation as isolation_cfg
from kardenwort_preference_contract import configured_preferences
import kardenwort_secrets as secrets_store
from tests.schema_validator import assert_dataclass_schema_parity, validate_dataclass
from tests.static import CANONICAL_TEST_MANIFEST, FROZEN_LEGACY_TEST_FILES
from tests.static.conftest import AstParseCache, format_violation
from tests.static.test_docs_and_intent_hygiene import resolve_wiki_root


class CircularDependencyError(AssertionError):
    """Raised when the Desk top-level module import graph contains a cycle."""


BANNED_CORE_IMPORTS = frozenset({
    "sqlite3",
    "PyQt6",
    "PySide6",
    "tkinter",
    "http.server",
    "socket",
    "urllib",
    "requests",
    "subprocess",
    "aiohttp",
})
BANNED_PURE_IO_IMPORTS = BANNED_CORE_IMPORTS | frozenset({"os", "pathlib", "shutil", "io", "builtins"})
BANNED_CORE_WRITE_IMPORTS = frozenset({"io", "builtins"})
BANNED_SHELL_MODULES = frozenset({
    "kardenwort_desk",
    "kardenwort_controller",
    "kardenwort_db",
    "http_server",
})
BANNED_FS_WRITE_CALLS = frozenset({"open", "write_text", "write_bytes", "remove", "unlink", "rmdir"})
BANNED_DYNAMIC_CALLS = frozenset({"open", "exec", "eval", "__import__"})
BANNED_IO_ATTR_CALLS = frozenset({"execute", "cursor", "connect", "urlopen", "get_connection"})

PURE_DOMAIN_MODULES = (
    "kardenwort_admin_contracts",
    "kardenwort_bundle_contracts",
    "kardenwort_tsv_contracts",
    "kardenwort_state_contract",
    "kardenwort_preference_contract",
    "kardenwort_restore_projection",
    "kardenwort_configuration",
    "kardenwort_isolation",
    "kardenwort_translation_validation",
    "kardenwort_theme",
    "kardenwort_lookup_flow",
    "kardenwort_lemma_routing",
    "kardenwort_controller_routes",
    "kardenwort_unresolved_work",
    "text_tokenizer",
    "b64util",
)
EXTRACTED_PURE_BOUNDARY_MODULES = (
    "kardenwort_alignment",
    "kardenwort_grammar",
    "kardenwort_reword",
    "kardenwort_provider_diagnostics",
    "kardenwort_provider_state",
    "kardenwort_progressive_completion",
    "kardenwort_extraction",
    "kardenwort_enrichment",
    "kardenwort_workspace_paths",
)
PURE_DESK_LINGUISTIC_FUNCS = frozenset({
    "format_lemma_article_tooltip",
    "format_pos_tooltip",
    "format_gender_tooltip",
    "format_gender_badge",
    "format_classification_tooltip",
    "aggregate_sequential_distinct",
    "sort_pos_tags",
    "normalize_pos_tag",
    "sanitize_bracketed_field",
})
BOUNDED_EXTRACTED_MODULES = (
    "b64util",
    "http_server",
    "kardenwort_admin_contracts",
    "kardenwort_alignment",
    "kardenwort_assets",
    "kardenwort_audio",
    "kardenwort_audio_runtime",
    "kardenwort_audio_windows",
    "kardenwort_bundle_contracts",
    "kardenwort_tsv_contracts",
    "kardenwort_client_views",
    "kardenwort_configuration",
    "kardenwort_controller_lifetime",
    "kardenwort_controller_routes",
    "kardenwort_delivery",
    "kardenwort_enrichment",
    "kardenwort_events",
    "kardenwort_export_publication",
    "kardenwort_extraction",
    "kardenwort_grammar",
    "kardenwort_isolation",
    "kardenwort_lemma_routing",
    "kardenwort_lookup_flow",
    "kardenwort_overview_membership",
    "kardenwort_preference_contract",
    "kardenwort_preferences",
    "kardenwort_progressive_completion",
    "kardenwort_progressive_context",
    "kardenwort_provider_diagnostics",
    "kardenwort_provider_state",
    "kardenwort_render_preparation",
    "kardenwort_restore_projection",
    "kardenwort_reword",
    "kardenwort_save_receipts",
    "kardenwort_secrets",
    "kardenwort_sqlite_preferences",
    "kardenwort_state_backup",
    "kardenwort_state_contract",
    "kardenwort_state_http",
    "kardenwort_state_runtime",
    "kardenwort_theme",
    "kardenwort_translation_validation",
    "kardenwort_unresolved_work",
    "kardenwort_workspace_paths",
    "text_tokenizer",
)
GOVERNED_TOOLING_MODULES = (
    "scripts/snapshot_check.py",
    "scripts/quality_gate_report_plugin.py",
    "tests/live_asset_firewall.py",
)
_LEGACY_MONOLITH_NAMES = frozenset({"kardenwort_desk.py", "kardenwort_controller.py", "kardenwort_db.py"})
GOVERNED_SHELL_SLICES: dict[str, frozenset[str]] = {
    "kardenwort_db.py": frozenset({
        "get_connection",
        "_configure_connection",
        "_apply_migration",
        "_wal_size",
        "_rotate_if_needed",
        "log",
        "_truncate_log_file_half",
        "_format_db_log_line",
        "_parse_outer_extra_fields",
        "_parse_nested_extra_value",
        "_strip_occurrence_extra_keys",
        "_merge_extra_entry",
        "parse_extra_fields_strict",
        "_deserialize_extra_fields",
        "_serialize_extra_fields",
        "search_sessions",
        "link_sessions_batch",
        "soft_delete_sessions_batch_returning",
        "_kw_contains_ci",
        "_load_active_project_subtree",
        "_collect_project_node_snapshot",
        "compute_project_synthesis_inputs_fingerprint",
        "_sentence_upsert_tuples",
        "_strict_bundle_selected",
        "_strict_bundle_leitner_box",
        "_apply_plan_session_sql",
        "_apply_plan_sparse_children_sql",
        "_apply_plan_replace_children_sql",
        "_apply_plan_overview_sql",
        "_apply_persistence_plan_sql",
        "_resolve_create_project_slug",
        "_validate_project_update_slug",
    }),
    "kardenwort_desk.py": frozenset({
        "enrich_session_intellifiller",
        "sqlite_provider_database",
        "storage_backend_setting",
        "_translation_stage_error",
        "require_import_lemma",
        "persist_retext",
        "query_intellifiller_server",
        "_dispatch_intellifiller_request",
        "_parse_lemma_batch_size",
        "_load_optional_anki_mapping",
        "_collect_existing_header_roles",
        "_canonical_desk_column_roles",
        "_append_non_conflicting_desk_columns",
        "_resolve_verified_legacy_mapping_paths",
        "_build_v3_word_record_from_facts",
        "_extract_tsv_rows_from_v3_meta",
        "_attach_transfer_quality_meta",
        "_load_pinned_anki_mapping",
        "_validate_transfer_snapshot_or_raise",
        "build_download_transfer_snapshot",
        "_read_session_for_comparison",
        "compare_historical_sessions_readonly",
        "_resolve_contained_export_path",
        "_strip_local_db_keys",
        "_rebind_recovered_bundle_zid",
        "_strip_receiver_mapping_for_recovery",
        "_require_verified_recovery_mapping",
        "_load_verified_recovery_tsv_bundle",
        "_load_verified_recovery_source_bundle",
        "_persist_recovered_bundle_atomic",
        "recover_session_from_verified_source",
        "_parse_hover_highlight_config",
        "run_lookup_flow",
        "translate_lemmas_fast_path",
        "_lookup_row_coord",
        "_lookup_resolve_config_options",
        "_lookup_fetch_sentence_translations",
        "_lookup_try_restore_cached",
        "_lookup_acquire_working_rows",
        "_record_wordfill_changes",
        "_lookup_apply_wordfill_for_lemma",
        "_lookup_apply_wordfill",
        "_lookup_persist_sentence_stage",
        "_lookup_translate_missing_lemmas",
        "_lookup_save_session_checked",
        "_lookup_run_enrichment_and_save",
        "_fast_path_check_ips",
        "_fast_path_is_cooled",
        "_fast_path_is_host_offline",
        "_fast_path_call_translate_text",
        "_fast_path_retry_legacy_translate_text",
        "_fast_path_record_failure",
        "_fast_path_handle_tier_exception",
        "_fast_path_try_single_candidate",
        "_fast_path_advance_single_index",
        "_fast_path_try_terminal_argos",
        "_fast_path_finalize_single_failure",
        "_fast_path_translate_single",
        "_fast_path_fill_aligned_parts",
        "_fast_path_try_tier0_semicolon",
        "_fast_path_try_tier1_numbered",
        "_fast_path_try_tier2_newline",
        "_fast_path_run_tier3_concurrent",
        "_fast_path_run_chunked",
        "_fast_path_apply_offline_precheck",
        "_fast_path_resolve_initial_provider",
        "_fast_path_run_batch_tiers",
        "_ordered_int_translation_keys",
        "_can_attach_multi_translated_padding",
        "_attach_multi_translated_padding",
        "_build_tsv_word_record",
        "_extract_tsv_rows_from_desk_meta",
        "_resolve_legacy_tsv_coords",
        "_extract_tsv_rows_from_legacy_plan",
        "_resolve_import_role_fields",
        "_extract_tsv_rows_bundle_parts_with_meta",
        "_extract_tsv_rows_bundle_parts",
        "_coalesce_session_str",
        "_attach_optional_session_fields",
        "_build_adapter_session_record",
        "_resolve_tabular_row_sent_idx",
        "_resolve_tabular_row_coords",
        "_build_tabular_sentence_groups",
        "_lookup_existing_tabular_word",
        "_parse_tabular_selected_cell",
        "_parse_tabular_box_cell",
        "_resolve_tabular_incoming_dest",
        "_resolve_tabular_dest_pair",
        "_resolve_tabular_word_dests_and_prov",
        "_tabular_opt_field",
        "_tabular_sparse_field",
        "_resolve_tabular_quotation",
        "_build_single_tabular_word",
        "_are_tabular_tokens_unique",
        "_extract_tabular_bundle_inputs",
        "_changed_sent_indices_from_direct",
        "_changed_sent_indices_from_tabular",
        "_changed_sentence_indices_for_inheritance",
        "_normalize_direct_word_extra_fields",
        "_apply_direct_replace_provenance",
        "_apply_direct_word_inheritance",
        "_lookup_existing_direct_word",
        "_prepare_single_direct_word",
        "_prepare_direct_words_for_bundle",
        "_validate_writable_extra_key",
        "_prune_single_orphan_overview_coord",
        "_prune_orphaned_overview_selections_in_conn",
        "_restore_overview_selection_if_flagged",
        "_load_frequency_index_for_sort",
        "sort_paired_rows_by_frequency",
        "_row_selected_coord",
        "_extract_child_selected_coords",
        "_synthesize_heading_sentence",
        "_synthesize_session_zero_shift",
        "_synthesize_fallback_word_record",
        "_synthesize_session_word_rows",
        "_merge_member_overview_coords",
        "_synthesize_session_sentences_and_overview",
        "_remap_rows_for_synthesis",
        "_prepare_member_synthesis_headers_and_rows",
        "_synthesize_member_session_snapshot",
        "_tsv_mapped_role_names",
        "_tsv_find_header_index",
        "_tsv_lemma_col_idx",
        "_narrow_tsv_edit_matches",
        "_tsv_build_unique_headers_lower",
        "_tsv_unique_candidate_norms",
        "_tsv_find_unique_role_header_index",
        "_tsv_resolve_save_header_plan",
        "_tsv_find_coord_matches",
        "_tsv_resolve_occurrence_row_idx",
        "_tsv_resolve_row_only_idx",
        "_tsv_has_occurrence_selector",
        "_tsv_resolve_target_idx",
        "_tsv_check_restore_cell",
        "_tsv_check_restore_lemma",
        "_tsv_extract_restore_values",
        "_tsv_check_restore_record_selectors",
        "_tsv_validate_restore_delta",
        "_tsv_row_lemma_cell",
        "_plan_tsv_delete_or_restore_delta",
        "_format_tsv_cell_edit_value",
        "_plan_tsv_cell_edit_delta",
        "_plan_tsv_save_delta",
        "_check_tsv_plan_conflicts",
        "_extract_tsv_row_occ_key",
        "_validate_tsv_final_occurrence_uniqueness",
        "_apply_tsv_planned_edit",
        "_resolve_tsv_deleted_target_lemma",
        "_build_tsv_deleted_row_item",
        "_verify_single_tsv_deletion_inverse",
        "_collect_tsv_occ_keys",
        "_verify_tsv_produced_deletion_keys",
        "_verify_tsv_produced_deletions",
        "_apply_single_tsv_save_op",
        "_apply_tsv_save_plan",
        "_reconstruct_tsv_rows_checked",
        "_is_unsafe_log_zid_str",
        "_validate_safe_log_zid",
        "_validate_optional_trace_id",
        "_validate_optional_session_language_or_raise",
        "_check_log_parent_and_filename",
        "_stat_contained_log_target",
        "_resolve_contained_log_file",
        "_is_safe_results_lookup_token",
        "_is_contained_in_results_root",
        "_contained_existing_results_file",
        "_first_contained_glob_file",
        "_first_contained_updates_tsv",
        "_resolve_sqlite_fallback_adapter",
        "_sqlite_session_row_for_lookup",
        "_build_sqlite_fallback_candidate",
        "_find_contained_sqlite_fallback_tsv",
        "_normalize_lookup_language",
        "_find_direct_results_match",
        "_find_glob_patterns",
        "_resolve_results_root_for_lookup",
        "_lookup_contained_working_tsv",
        "_direct_working_tsv_if_allowed",
        "_validate_restore_session_zid",
        "_resolve_contained_restore_tsv",
        "_validate_lookup_identity",
        "_classify_tsv_source_file",
        "_is_private_export_path",
        "_reject_private_export_path",
        "_assert_valid_writable_parent",
        "_assert_unshared_writable_file_stat",
        "_check_optional_write_root_containment",
        "_validate_results_write_filename",
        "_resolve_contained_results_write_path",
        "_match_contained_ttl_file",
        "_is_valid_ttl_cache_query",
        "_find_contained_cached_session_tsv",
        "_find_contained_prepare_ttl_hit",
        "_check_existing_contained_working_tsv",
        "_validate_tsv_render_identity",
        "_unlink_contained_results_file",
        "_cleanup_contained_render_markers",
        "_cleanup_contained_stub_artifacts",
        "_resolve_render_sub_tsv_path",
        "_resolve_tsv_render_working_path",
        "_write_validated_render_source_txt",
        "_is_unshared_contained_sibling",
        "_resolve_real_results_dir_for_glob",
        "_iter_contained_sibling_tsvs",
        "_has_finished_update_js",
        "_read_contained_render_translation_lines",
        "_write_contained_render_translation_txt",
        "_resolve_sqlite_deleted_target_lemma",
        "_build_sqlite_deleted_row_item",
        "_verify_single_sqlite_deletion_inverse",
        "_verify_sqlite_produced_deletions",
        "_resolve_render_read_translation_txt",
        "_list_dir_txt_names",
        "_is_single_dir_entry_name",
        "_verify_contained_companion_txt",
        "_resolve_companion_source_txt_with_origin",
        "_read_stat_bounded_source_bytes",
        "_read_bounded_companion_bytes",
        "_read_validated_companion_source",
        "find_working_tsv",
        "_collect_sync_import_secrets",
        "_sanitize_sync_import_output",
        "_normalize_export_failure_components",
        "export_import_failure",
        "dispatch_export_import",
    }),
    "kardenwort_controller.py": frozenset({
        "_dispatch_route",
        "_resolve_render_flow_fn",
        "_state_request",
        "committed_delivery",
        "_execute_enrich_lemma",
        "_prepare_sqlite_retry_text",
        "_commit_sqlite_retry",
        "_reword_failure",
        "_reword_secrets",
        "_reword_sources",
        "_reword_skip",
        "_reword_has_lemmas",
        "_count_token_order_sentences",
        "_record_fallback_word_provenance",
        "_build_sqlite_fallback_row_provenances",
        "_build_translation_sidecar_args",
        "_parse_positive_int_option",
        "_parse_non_negative_float_option",
        "_parse_bool_option",
        "run_controller",
        "_controller_binding",
        "_initialize_controller",
        "_controller_cleanup",
        "_controller_runtime",
        "start",
        "start_background",
        "_background_startup_loop",
        "_spawn_services_parallel",
        "_spawn_service_worker",
        "_take_stop_threads",
        "_begin_stop",
        "_finish_stop",
        "_join_startup",
        "_start_monitor",
        "_supervision_loop",
        "_supervise_service",
        "spawn_service",
        "_reuse_healthy_service",
        "_service_script_available",
        "_launch_service",
        "_create_service_process",
        "_await_service_health",
        "_join_monitor",
        "_stop_services",
        "_finish_progressive_task",
        "stop",
        "shutdown",
        "close",
        "retext_session",
        "_persist_retext_updates",
        "_retext_memo",
        "_retext_path",
        "_prepare_legacy_retext",
        "_retext_maps",
        "_persist_retext_rows",
        "_cache_retext_result",
        "_read_retext_sentences",
        "_read_retext_source",
        "_retext_providers",
        "_translate_retext",
        "_align_retext",
        "_publish_retext_result",
        "_load_controller_mapping",
        "_read_work_source",
        "_attach_work_evidence",
        "read_unresolved_work",
        "_read_progressive_sqlite_sentences",
        "_emit_fallback_failed_completion",
        "_build_download_tsv_comments",
        "_serialize_session_download_tsv",
        "restored_occurrence_metadata",
        "_build_materialized_bundle_records",
        "_write_materialized_bundle_in_tx",
        "_commit_project_materialization_tx",
        "_decode_project_synthesis_request",
        "_try_reuse_explicit_materialization",
        "_commit_materialized_with_retries",
        "_materialize_project_snapshot",
        "_read_overview_coords_if_present",
        "_read_session_for_download",
        "_resolve_session_tsv_filename",
        "_handle_import_security_error",
        "_rebind_import_bundle_zid",
        "_insert_imported_bundle",
        "_validate_http_session_zid",
        "_validate_optional_http_zid",
        "_validate_optional_http_language",
        "_validate_optional_http_trace_id",
        "_has_ascii_control_char",
        "_has_double_sep_prefix",
        "_has_unsafe_colon",
        "_is_windows_drive_relative",
        "_has_reserved_dos_segment",
        "_has_trailing_sep",
        "_has_unsafe_render_tsv_leaf",
        "_is_unsafe_render_tsv_syntax",
        "_validate_render_tsv_rel_parts",
        "_raw_render_tsv_rel_parts",
        "_check_render_tsv_lexical_candidate",
        "_check_render_tsv_ancestors",
        "_resolve_render_tsv_candidate",
        "_verify_render_tsv_realpath",
        "_validate_http_render_tsv",
        "_parse_session_create_body",
        "_validate_create_session_identity",
        "_parse_session_status_zid",
        "_iter_contained_session_lock_files",
        "_is_contained_session_lock_busy",
        "_validate_lookup_query_params",
        "_parse_retext_body",
        "_parse_reword_body_identity",
        "_parse_retry_body_identity",
        "_parse_progressive_enqueue_body",
        "_first_body_or_qs_value",
        "_parse_render_identity",
        "_parse_tag_identity",
    }),
    "kardenwort_controller_lifetime.py": frozenset({
        "server_bind",
    }),
    "scripts/run_quality_gate.py": frozenset({
        "_validate_report_keys_and_version",
        "_validate_report_identity_and_status",
        "_is_valid_nonneg_duration",
        "_validate_report_timing_and_lists",
        "_validate_report_collected_files",
        "_validate_gate_report_payload",
        "_check_holdout_root_location",
        "_load_holdout_baseline_json",
        "_validate_holdout_baseline_sections",
        "_has_valid_marker_lists",
        "_validate_holdout_baseline_nodes",
        "_discover_holdout_disk_files",
        "_verify_holdout_disk_and_digests",
        "_validate_loaded_holdout_baseline",
        "_load_and_verify_holdout_baseline",
        "_resolve_holdout_dir_or_outcome",
        "_discover_holdout_in_tempdir",
        "_execute_holdout_with_discovery",
        "_format_redacted_holdout_outcome",
        "_prepare_holdout_context",
        "_run_holdout_temp_session",
        "_run_holdout",
        "_is_zero_exact_int",
        "_load_e7_json_artifact",
        "_check_e7_artifact_identity",
        "_check_e7_benchmark_status",
        "_is_matching_budget_scale",
        "_check_e7_benchmark_profile",
        "_check_e7_benchmark_preconditions",
        "_verify_e7_benchmark_artifact",
        "_check_e7_golden_status",
        "_check_e7_golden_errors",
        "_check_e7_golden_preconditions",
        "_check_e7_golden_runs",
        "_verify_e7_golden_artifact",
        "_evaluate_e7_step_outcome",
        "_cleanup_e7_temp_dir",
        "_resolve_e7_base_dir",
        "_build_e7_steps",
        "_execute_e7_steps",
        "_run_e7",
        "_write_private_protected_manifest",
        "_load_stage_protected_manifest",
        "_resolve_stage_parent_exit",
        "_build_snapshot_stage_record",
        "_run_snapshot_check_stage",
        "_resolve_snapshot_expected_python",
        "_resolve_snapshot_release_log_path",
        "_resolve_snapshot_stages",
        "_format_snapshot_check_summary",
        "_run_snapshot_check",
        "_handle_snapshot_check_cli",
        "_validate_protected_manifest_path",
        "_resolve_protected_manifest_or_error",
        "main",
    }),
}

SQL_TABLE_AUDIT_MODULES = (
    "kardenwort_client_views.py",
    "kardenwort_controller.py",
    "kardenwort_db.py",
    "kardenwort_desk.py",
    "kardenwort_overview_membership.py",
    "kardenwort_provider_state.py",
    "kardenwort_save_receipts.py",
    "kardenwort_sqlite_preferences.py",
    "kardenwort_state_backup.py",
    "kardenwort_state_runtime.py",
)
_CONTROLLER_ROUTE_CC_RATCHET: dict[str, int] = {
    "_route_health": 13,
    "_route_events": 14,
    "_route_events_subscriptions": 5,
    "_route_session_create": 4,
    "_route_internal_selection": 13,
    "_route_internal_stage": 5,
    "_route_session_save": 10,
    "_route_session_retext": 4,
    "_route_session_reword": 7,
    "_route_session_retry": 4,
    "_route_session_export": 1,
    "_route_progressive_enqueue": 8,
    "_route_queue_status": 8,
    "_route_worker_status": 2,
    "_route_session_status": 223,
    "_route_api_render": 64,
    "_route_verify_language": 6,
    "_route_lookup_or_session_render": 98,
    "_route_api_lookup": 44,
    "_route_api_tag": 17,
    "_route_api_export": 1,
    "_route_confirm_language": 58,
    "_route_spawn_tabs": 20,
    "_route_audio": 2,
    "_route_admin_page": 4,
    "_route_static_assets": 5,
    "_route_static_web": 13,
    "_route_admin_projects": 5,
    "_route_admin_projects_update": 7,
    "_route_admin_projects_delete": 3,
    "_route_admin_projects_link": 4,
    "_route_admin_projects_batch_link": 4,
    "_route_admin_projects_unlink": 4,
    "_route_admin_projects_reorder": 4,
    "_route_admin_projects_export_deck": 3,
    "_route_admin_projects_synthesize": 28,
    "_route_admin_sessions": 8,
    "_route_admin_sessions_delete": 7,
    "_route_admin_sessions_batch_delete": 6,
    "_route_session_tsv": 3,
    "_route_import_tsv": 3,
    "_route_admin_trash": 2,
    "_route_admin_trash_restore": 9,
    "_route_admin_trash_purge": 6,
    "_route_backup_snapshot": 3,
    "_route_backup_dump_sql": 2,
    "_route_db_vacuum": 2,
    "_route_admin_telemetry": 3,
    "_route_shutdown": 2,
}
CORE_REQUIRED_SQLITE_TABLES = frozenset({
    "sessions",
    "sentences",
    "words",
    "projects",
    "project_sessions",
    "overview_selections",
    "overview_selection_members",
    "save_receipts",
    "preferences",
    "client_view_state",
    "session_provider_state",
})
CANONICAL_HYGIENE_TIERS = ("unit", "integration", "e2e", "ahk")
INTERNAL_DB_MOCK_TARGETS = (
    "KardenwortDB",
    "SqliteStorageAdapter",
    "kardenwort_db",
    "sqlite3",
    "StorageRouter",
)
MOCK_CALL_NAMES = frozenset({"patch", "MagicMock", "Mock", "AsyncMock"})
COMPILER_COUPLING_MARKERS = (
    "@ts-check",
    "@ts-ignore",
    "@ts-nocheck",
    "<reference path=",
    "@type ",
    "import('",
    'import("',
)
REMEDIATED_FAIL_FAST_FUNCTIONS: dict[str, frozenset[str]] = {
    "kardenwort_controller.py": frozenset({
        "_build_translation_sidecar_args",
        "_parse_positive_int_option",
        "_parse_non_negative_float_option",
        "_parse_bool_option",
        "_setup_service_definitions",
        "create_session",
    }),
    "kardenwort_desk.py": frozenset({
        "record_session_active_provider",
        "get_session_active_providers",
        "_parse_lemma_batch_size",
        "translate_lemmas_fast_path",
        "_load_optional_anki_mapping",
        "execute_export",
        "execute_selected_pipeline",
        "cmd_reprocess_worker",
        "cross_pollinate_from_siblings",
    }),
}

_DRAFT_2020_12_URI = "https://json-schema.org/draft/2020-12/schema"
_FSM_SCHEMA_URI = "https://kardenwort.dev/schemas/fsm/v1"
_ERR_LITERAL_RE = re.compile(r"\bERR_[A-Z0-9_]+\b")
_MIGRATION_PREFIX_RE = re.compile(r"^(\d+)")
_SQL_STATEMENT_RE = re.compile(
    r"\b(?:SELECT\b.+\bFROM\b|INSERT\s+(?:OR\s+\w+\s+)?INTO\b|"
    r'UPDATE\s+["`]?[a-z_][a-z0-9_]*["`]?\s+SET\b|DELETE\s+FROM\b|CREATE\s+TABLE\b)',
    re.I | re.S,
)
_SQL_CTE_RE = re.compile(
    r"\b(?:WITH(?:\s+RECURSIVE)?|,)\s+([a-z_][a-z0-9_]*)\s*(?:\([^)]*\))?\s*AS\s*\(",
    re.I,
)
_SQL_TABLE_RE = re.compile(
    r'\b(?:FROM|INTO|JOIN)\s+["`]?([a-z_][a-z0-9_]*)["`]?|\bUPDATE\s+["`]?([a-z_][a-z0-9_]*)["`]?\s+SET\b',
    re.I,
)
_SQL_INSERT_COLS_RE = re.compile(
    r'\bINSERT\s+(?:OR\s+\w+\s+)?INTO\s+["`]?([a-z_][a-z0-9_]*)["`]?\s*\(([^()]+)\)',
    re.I,
)
_SQL_UPDATE_SET_RE = re.compile(
    r'\bUPDATE\s+["`]?([a-z_][a-z0-9_]*)["`]?\s+SET\s+(.*?)(?:\bWHERE\b|\bRETURNING\b|;|$)',
    re.I | re.S,
)
_SQL_QUALIFIED_COL_RE = re.compile(r'\b([a-z_][a-z0-9_]*)\.([a-z_][a-z0-9_]*)\b', re.I)
_SQL_IGNORED_TOKENS = frozenset({
    "select",
    "values",
    "set",
    "where",
    "overview_selections_new",
    "session_provider_state_new",
    "words_new",
    "sessions_new",
})
_SQL_PSEUDO_TABLES = frozenset({"excluded", "old", "new", "sqlite_master", "sqlite_temp_master"})


_PURE_SUBMODULE_ALLOWLIST = frozenset({"urllib.parse"})


def _extract_node_imports(node: ast.AST) -> set[str]:
    names: set[str] = set()
    if isinstance(node, ast.Import):
        for alias in node.names:
            names.add(alias.name)
            if alias.name not in _PURE_SUBMODULE_ALLOWLIST:
                names.add(alias.name.split(".")[0])
    elif isinstance(node, ast.ImportFrom) and node.module:
        names.add(node.module)
        if node.module not in _PURE_SUBMODULE_ALLOWLIST:
            names.add(node.module.split(".")[0])
        for alias in node.names:
            if alias.name != "*":
                names.add(f"{node.module}.{alias.name}")
    return names


def _collect_imports(tree: ast.AST) -> set[str]:
    imported: set[str] = set()
    for node in ast.walk(tree):
        imported.update(_extract_node_imports(node))
    return imported


def _collect_call_names(tree: ast.AST) -> tuple[set[str], set[str]]:
    direct: set[str] = set()
    attrs: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                direct.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                attrs.add(node.func.attr)
    return direct, attrs


def _cyclomatic_complexity(node: ast.AST) -> int:
    count = 1
    for child in ast.walk(node):
        count += isinstance(child, (ast.If, ast.For, ast.While, ast.ExceptHandler, ast.IfExp))
        if isinstance(child, ast.BoolOp):
            count += len(child.values) - 1
        if isinstance(child, ast.comprehension):
            count += 1 + len(child.ifs)
    return count


def _module_functions(tree: ast.AST) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


def _dfs_cycle(node: str, graph: dict[str, set[str]], color: dict[str, int], stack: list[str]) -> None:
    color[node] = 1
    stack.append(node)
    for neighbor in sorted(graph.get(node, ())):
        state = color.get(neighbor, 0)
        if state == 1:
            cycle = " -> ".join(stack[stack.index(neighbor):] + [neighbor])
            raise CircularDependencyError(
                format_violation(
                    rule="Top-level Desk Python modules MUST form a strictly acyclic dependency graph.",
                    because=f"Circular import cycle detected: {cycle}.",
                    fix="Break the cycle by extracting shared pure contracts into an inward leaf module.",
                )
            )
        if state == 0:
            _dfs_cycle(neighbor, graph, color, stack)
    stack.pop()
    color[node] = 2


def _assert_acyclic_graph(graph: dict[str, set[str]]) -> None:
    color: dict[str, int] = {}
    stack: list[str] = []
    for module_name in sorted(graph):
        if color.get(module_name, 0) == 0:
            _dfs_cycle(module_name, graph, color, stack)


def _docstring_node_ids(tree: ast.AST) -> set[int]:
    doc_ids: set[int] = set()
    scoped = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    for node in ast.walk(tree):
        body = getattr(node, "body", None) if isinstance(node, scoped) else None
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
            if isinstance(body[0].value.value, str):
                doc_ids.add(id(body[0].value))
    return doc_ids


def _joined_str_text(node: ast.JoinedStr) -> str:
    parts = [v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str)]
    return " ".join(parts)


def _joined_str_child_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            ids.update(id(val) for val in node.values)
    return ids


def _iter_non_doc_strings(tree: ast.AST) -> list[str]:
    excluded = _docstring_node_ids(tree) | _joined_str_child_ids(tree)
    strings: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            strings.append(_joined_str_text(node))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in excluded:
            strings.append(node.value)
    return strings


def _tables_in_sql_text(text: str) -> set[str]:
    ctes = {match.lower() for match in _SQL_CTE_RE.findall(text)}
    excluded = ctes | _SQL_IGNORED_TOKENS
    return {
        low
        for g1, g2 in _SQL_TABLE_RE.findall(text)
        for low in ((g1 or g2).lower(),)
        if low and low not in excluded and not low.startswith("sqlite_")
    }


def _extract_sql_tables(tree: ast.AST) -> set[str]:
    tables: set[str] = set()
    for text in _iter_non_doc_strings(tree):
        if _SQL_STATEMENT_RE.search(text):
            tables.update(_tables_in_sql_text(text))
    return tables


def _extract_update_set_columns(set_clause: str) -> set[str]:
    cols: set[str] = set()
    depth = 0
    buf: list[str] = []
    parts: list[str] = []
    for ch in set_clause:
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf))
    for part in parts:
        match = re.match(r'\s*["`]?([a-z_][a-z0-9_]*)["`]?\s*=', part, re.I)
        if match:
            cols.add(match.group(1).lower())
    return cols


def _extract_sql_column_refs(tree: ast.AST, known_tables: set[str]) -> set[tuple[str, str]]:
    refs: set[tuple[str, str]] = set()
    for text in _iter_non_doc_strings(tree):
        if not _SQL_STATEMENT_RE.search(text):
            continue
        ctes = {match.lower() for match in _SQL_CTE_RE.findall(text)}
        for tbl, cols_raw in _SQL_INSERT_COLS_RE.findall(text):
            low_tbl = tbl.lower()
            if low_tbl in known_tables and low_tbl not in ctes:
                for col in cols_raw.split(","):
                    cleaned = col.strip().strip('"`').lower()
                    if re.fullmatch(r"[a-z_][a-z0-9_]*", cleaned):
                        refs.add((low_tbl, cleaned))
        for tbl, set_clause in _SQL_UPDATE_SET_RE.findall(text):
            low_tbl = tbl.lower()
            if low_tbl in known_tables and low_tbl not in ctes:
                for col in _extract_update_set_columns(set_clause):
                    refs.add((low_tbl, col))
        for tbl, col in _SQL_QUALIFIED_COL_RE.findall(text):
            low_tbl = tbl.lower()
            low_col = col.lower()
            if low_tbl in known_tables and low_tbl not in ctes and low_tbl not in _SQL_PSEUDO_TABLES:
                refs.add((low_tbl, low_col))
    return refs


def _migration_sort_key(path: Path) -> tuple[int, int, str]:
    match = _MIGRATION_PREFIX_RE.match(path.name)
    if match:
        return (0, int(match.group(1)), path.name)
    return (1, 0, path.name)


def _calls_symbol(node: ast.AST, symbol: str) -> bool:
    direct, attrs = _collect_call_names(node)
    return symbol in direct or symbol in attrs


def _handler_catches_type_error(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return False
    return any(isinstance(n, ast.Name) and n.id == "TypeError" for n in ast.walk(handler.type))


def _handler_mentions_task_type(handler: ast.ExceptHandler) -> bool:
    return any(isinstance(n, ast.Constant) and n.value == "task_type" for n in ast.walk(handler))


def _is_dispatch_shim_handler(handler: ast.ExceptHandler) -> bool:
    if not _handler_catches_type_error(handler):
        return False
    return _handler_mentions_task_type(handler) or _calls_symbol(handler, "dispatch_single_provider")


def _run_node_check(js_path: Path) -> tuple[Path, int, str]:
    result = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True, timeout=15)
    return js_path, result.returncode, result.stderr.strip()


def _is_time_sleep_attr(func: ast.Attribute) -> bool:
    return func.attr == "sleep" and isinstance(func.value, ast.Name) and func.value.id == "time"


def _call_is_sleep_or_timeout(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Attribute):
        if func.attr == "wait_for_timeout":
            return "wait_for_timeout"
        return "time.sleep" if _is_time_sleep_attr(func) else None
    if isinstance(func, ast.Name) and func.id == "sleep":
        return "sleep"
    return None


def _call_target_label(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _expr_text(node: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _expr_text(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""


def _call_arg_text(node: ast.Call) -> str:
    parts = [_expr_text(arg) for arg in node.args]
    parts.extend(_expr_text(kw.value) for kw in node.keywords)
    return " ".join(part for part in parts if part)


def _is_patch_object_call(node: ast.Call) -> bool:
    if not isinstance(node.func, ast.Attribute) or node.func.attr != "object":
        return False
    base = _expr_text(node.func.value)
    return base == "patch" or base.endswith(".patch")


def _is_monkeypatch_setattr_call(node: ast.Call) -> bool:
    if not isinstance(node.func, ast.Attribute) or node.func.attr != "setattr":
        return False
    return _expr_text(node.func.value) == "monkeypatch"


def _is_mock_call(node: ast.Call) -> bool:
    label = _call_target_label(node)
    return label in MOCK_CALL_NAMES or _is_patch_object_call(node) or _is_monkeypatch_setattr_call(node)


def _call_mocks_internal_db(node: ast.Call) -> str | None:
    label = _call_target_label(node)
    if label not in {"patch", "setattr"} and not _is_patch_object_call(node):
        return None
    combined = _call_arg_text(node)
    for forbidden in INTERNAL_DB_MOCK_TARGETS:
        if forbidden in combined:
            return forbidden
    return None


def _count_function_mocks(func: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    total = 0
    for node in ast.walk(func):
        if isinstance(node, ast.Call) and _is_mock_call(node):
            total += 1
    return total


def _audit_call_issues(tree: ast.Module, label: str) -> list[str]:
    issues: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        sleep_hit = _call_is_sleep_or_timeout(node)
        if sleep_hit:
            issues.append(f"{label}:{node.lineno} forbidden {sleep_hit}()")
        db_hit = _call_mocks_internal_db(node)
        if db_hit:
            issues.append(f"{label}:{node.lineno} forbidden internal DB mock targeting {db_hit}")
    return issues


def _audit_canonical_test_tree(tree: ast.Module, label: str) -> list[str]:
    issues = _audit_call_issues(tree, label)
    for func in _module_functions(tree):
        if func.name.startswith("test_") and _count_function_mocks(func) > 3:
            count = _count_function_mocks(func)
            issues.append(f"{label}:{func.lineno} {func.name} uses {count} mocks (> 3 limit)")
    return issues


def _write_temp_template_config(repo_root: Path, tmp_path: Path) -> Path:
    cfg = configparser.ConfigParser(allow_no_value=True, interpolation=None)
    cfg.read(repo_root / "config.ini.template", encoding="utf-8-sig")
    if cfg.has_section("environment"):
        for key in list(cfg["environment"].keys()):
            cfg.set("environment", key, str(tmp_path))
    mapping = tmp_path / "anki-mapping.ini"
    mapping.write_text("", encoding="utf-8")
    cfg.set("settings", "anki_mapping_file", str(mapping))
    target = tmp_path / "template_copy.ini"
    with target.open("w", encoding="utf-8") as handle:
        cfg.write(handle)
    return target


def _write_minimal_empty_defaults_config(tmp_path: Path) -> Path:
    mapping = tmp_path / "minimal-anki-mapping.ini"
    mapping.write_text("", encoding="utf-8")
    target = tmp_path / "minimal.ini"
    target.write_text(f"[settings]\nanki_mapping_file = {mapping}\n", encoding="utf-8")
    return target


def _validate_fsm_schema_document(data: dict, rel: str) -> None:
    assert "version" in data and "domain" in data, format_violation(
        rule="FSM JSON contract tables MUST declare 'version' and 'domain'.",
        because=f"{rel} is missing required top-level FSM metadata.",
        fix=f"Restore 'version' and 'domain' fields in {rel}.",
    )
    if data["domain"] == "backend_dispatch":
        required = {"strategies", "routing_table"}
    else:
        required = {"initial_state", "states", "events", "transitions"}
    missing = sorted(required - set(data))
    assert not missing, format_violation(
        rule="FSM JSON contract tables MUST declare complete state/transition tables.",
        because=f"{rel} is missing required keys: {missing}.",
        fix=f"Add missing FSM keys {missing} to {rel}.",
    )


def _check_pure_module(ast_cache: AstParseCache, path: Path, banned_imports: frozenset[str]) -> list[str]:
    tree = ast_cache.parse(path)
    imports = _collect_imports(tree)
    direct_calls, attr_calls = _collect_call_names(tree)
    issues: list[str] = []
    bad_io = sorted(imports & (banned_imports | BANNED_CORE_WRITE_IMPORTS))
    if bad_io:
        issues.append(f"{path.name}: banned I/O imports {bad_io}")
    bad_shell = sorted(imports & BANNED_SHELL_MODULES)
    if bad_shell:
        issues.append(f"{path.name}: shell imports {bad_shell}")
    bad_calls = sorted((direct_calls & BANNED_DYNAMIC_CALLS) | (attr_calls & BANNED_FS_WRITE_CALLS))
    if bad_calls:
        issues.append(f"{path.name}: forbidden calls {bad_calls}")
    return issues


def test_pure_domain_and_core_modules_have_no_io_or_shell_imports(
    ast_cache: AstParseCache, repo_root: Path, tmp_path: Path
) -> None:
    violations: list[str] = []
    for name in PURE_DOMAIN_MODULES:
        violations.extend(_check_pure_module(ast_cache, repo_root / f"{name}.py", BANNED_PURE_IO_IMPORTS))
    for name in EXTRACTED_PURE_BOUNDARY_MODULES:
        violations.extend(_check_pure_module(ast_cache, repo_root / f"{name}.py", BANNED_CORE_IMPORTS))
    secrets_imports = _collect_imports(ast_cache.parse(repo_root / "kardenwort_secrets.py"))
    bad_secrets = sorted(secrets_imports & (BANNED_SHELL_MODULES | BANNED_CORE_IMPORTS))
    if bad_secrets:
        violations.append(f"kardenwort_secrets.py: forbidden shell/DB/network imports {bad_secrets}")
    assert not violations, format_violation(
        rule="Pure functional core and contract modules MUST NOT import I/O, UI, DB, network, or shell modules.",
        because="; ".join(violations),
        fix="Move I/O or shell coordination out of the pure module into an imperative shell adapter.",
    )
    # Self-test: _check_pure_module MUST reject io.open and builtins.open write bypasses.
    io_probe = tmp_path / "probe_io_write.py"
    io_probe.write_text("import io\nio.open('leak.txt', 'w')\n", encoding="utf-8")
    builtins_probe = tmp_path / "probe_builtins_write.py"
    builtins_probe.write_text("import builtins\nbuiltins.open('leak.txt', 'w')\n", encoding="utf-8")
    io_issues = _check_pure_module(ast_cache, io_probe, BANNED_CORE_IMPORTS)
    builtins_issues = _check_pure_module(ast_cache, builtins_probe, BANNED_CORE_IMPORTS)
    assert any("io" in msg for msg in io_issues) and any("open" in msg for msg in io_issues), io_issues
    assert any("builtins" in msg for msg in builtins_issues) and any("open" in msg for msg in builtins_issues), (
        builtins_issues
    )


def test_pure_linguistic_functions_in_desk_have_no_db_or_io_calls(ast_cache: AstParseCache, repo_root: Path) -> None:
    tree = ast_cache.parse(repo_root / "kardenwort_desk.py")
    found: set[str] = set()
    violations: list[str] = []
    for func in _module_functions(tree):
        if func.name in PURE_DESK_LINGUISTIC_FUNCS:
            found.add(func.name)
            _, attrs = _collect_call_names(func)
            illegal = sorted(attrs & BANNED_IO_ATTR_CALLS)
            if illegal:
                violations.append(f"{func.name}: {illegal}")
    missing = sorted(PURE_DESK_LINGUISTIC_FUNCS - found)
    assert not missing and not violations, format_violation(
        rule="Pure linguistic helpers in kardenwort_desk.py MUST remain present and free of DB/network calls.",
        because=f"missing={missing}, violations={violations}",
        fix="Keep linguistic formatting/sorting helpers pure and pass fetched data in as plain arguments.",
    )


def test_no_dispatch_single_provider_typeerror_shim_in_desk(ast_cache: AstParseCache, repo_root: Path) -> None:
    tree = ast_cache.parse(repo_root / "kardenwort_desk.py")
    shim_lines = [
        handler.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Try) and any(_calls_symbol(stmt, "dispatch_single_provider") for stmt in node.body)
        for handler in node.handlers
        if _is_dispatch_shim_handler(handler)
    ]
    assert not shim_lines, format_violation(
        rule="Production code MUST NOT wrap dispatch_single_provider in TypeError fallback shims.",
        because=f"Found TypeError shim handler(s) in kardenwort_desk.py at line(s): {shim_lines}.",
        fix="Update callers/tests to the canonical dispatch_single_provider signature and remove the shim.",
    )


def test_full_desk_module_dependency_graph_is_acyclic(ast_cache: AstParseCache, repo_root: Path) -> None:
    paths = ast_cache.desk_module_paths()
    module_names = {p.stem for p in paths}
    graph = {p.stem: _collect_imports(ast_cache.parse(p)) & module_names for p in paths}
    assert len(graph) >= 35, format_violation(
        rule="Top-level Desk module dependency graph MUST cover all Desk modules.",
        because=f"Only discovered {len(graph)} top-level Desk modules in {repo_root}.",
        fix="Verify top-level kardenwort_*.py, text_tokenizer.py, b64util.py, and http_server.py exist.",
    )
    _assert_acyclic_graph(graph)


def test_cycle_detector_raises_circular_dependency_error() -> None:
    with pytest.raises(CircularDependencyError, match=r"a -> b -> a"):
        _assert_acyclic_graph({"a": {"b"}, "b": {"a"}})
    with pytest.raises(CircularDependencyError, match=r"a -> b -> c -> a"):
        _assert_acyclic_graph({"a": {"b"}, "b": {"c"}, "c": {"a"}})


def test_extracted_modules_meet_cyclomatic_complexity_ceiling(ast_cache: AstParseCache, repo_root: Path) -> None:
    expected_bounded = {
        p.stem for p in repo_root.glob("kardenwort_*.py") if p.name not in _LEGACY_MONOLITH_NAMES
    } | {"text_tokenizer", "b64util"}
    missing_bounded = sorted(expected_bounded - set(BOUNDED_EXTRACTED_MODULES))
    assert not missing_bounded, format_violation(
        rule=(
            "BOUNDED_EXTRACTED_MODULES MUST dynamically cover every extracted "
            "kardenwort_*.py + text_tokenizer + b64util."
        ),
        because=f"Unregistered extracted module(s): {missing_bounded}.",
        fix="Add missing extracted modules to BOUNDED_EXTRACTED_MODULES so CC <= 7 is enforced.",
    )
    violations: list[str] = []
    for name in BOUNDED_EXTRACTED_MODULES:
        tree = ast_cache.parse(repo_root / f"{name}.py")
        for func in _module_functions(tree):
            score = _cyclomatic_complexity(func)
            if score > 7:
                violations.append(f"{name}.py:{func.name}={score}")
    for rel_mod in GOVERNED_TOOLING_MODULES:
        tree = ast_cache.parse(repo_root / rel_mod)
        for func in _module_functions(tree):
            score = _cyclomatic_complexity(func)
            if score > 7:
                violations.append(f"{rel_mod}:{func.name}={score}")
    assert not violations, format_violation(
        rule="All extracted Desk and governed tooling modules MUST keep every function at CC <= 7.",
        because=f"Complexity ceiling exceeded: {violations}.",
        fix="Extract cohesive pure helper functions or use table-driven dispatch to reduce CC to <= 7.",
    )


def _check_slice_file(
    ast_cache: AstParseCache,
    repo_root: Path,
    filename: str,
    expected_names: frozenset[str],
) -> tuple[list[str], list[str]]:
    tree = ast_cache.parse(repo_root / filename)
    measured = {f.name: _cyclomatic_complexity(f) for f in _module_functions(tree) if f.name in expected_names}
    missing = [f"{filename}:{name}" for name in sorted(expected_names - set(measured))]
    over = [f"{filename}:{name}={score}" for name, score in sorted(measured.items()) if score > 7]
    return missing, over


def test_governed_shell_slices_meet_cyclomatic_complexity_ceiling(ast_cache: AstParseCache, repo_root: Path) -> None:
    missing: list[str] = []
    violations: list[str] = []
    for filename, expected_names in GOVERNED_SHELL_SLICES.items():
        file_missing, file_over = _check_slice_file(ast_cache, repo_root, filename, expected_names)
        missing.extend(file_missing)
        violations.extend(file_over)
    assert not missing and not violations, format_violation(
        rule="Governed shell slice functions MUST remain present and at cyclomatic complexity CC <= 7.",
        because=f"missing={missing}, over_ceiling={violations}.",
        fix="Decompose branching inside governed shell helpers into pure helpers with CC <= 7.",
    )


def test_controller_route_handlers_meet_cc_ratchet(ast_cache: AstParseCache, repo_root: Path) -> None:
    tree = ast_cache.parse(repo_root / "kardenwort_controller.py")
    measured: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "ControllerRequestHandler":
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("_route_"):
                    measured[item.name] = _cyclomatic_complexity(item)
    over_ceiling = [
        f"{name}={score} (ceiling={_CONTROLLER_ROUTE_CC_RATCHET.get(name, 7)})"
        for name, score in sorted(measured.items())
        if score > _CONTROLLER_ROUTE_CC_RATCHET.get(name, 7)
    ]
    assert measured and not over_ceiling, format_violation(
        rule="Controller _route_* handlers MUST NOT exceed their CC ratchet ceiling (new routes MUST stay CC <= 7).",
        because=f"Route CC ratchet violations: {over_ceiling}.",
        fix="Extract pure helpers or decompose branches so route handler complexity never increases.",
    )


def test_sqlite_migrations_integrity_and_table_parity(
    ast_cache: AstParseCache,
    repo_root: Path,
    tmp_path: Path,
) -> None:
    from kardenwort_db import KardenwortDB

    migration_files = sorted((repo_root / "schemas" / "migrations").glob("*.sql"), key=_migration_sort_key)
    assert len(migration_files) >= 17, format_violation(
        rule="SQLite migration directory MUST contain all canonical forward-only SQL migrations.",
        because=f"Found only {len(migration_files)} migration files under schemas/migrations/.",
        fix="Restore missing SQL migration files under schemas/migrations/.",
    )
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        for sql_file in migration_files:
            try:
                conn.executescript(sql_file.read_text(encoding="utf-8"))
            except sqlite3.Error as exc:
                pytest.fail(
                    format_violation(
                        rule="All schemas/migrations/*.sql MUST apply cleanly to an empty SQLite database.",
                        because=f"Migration {sql_file.name} raised sqlite3.Error: {exc}.",
                        fix=f"Fix SQL DDL/DML syntax or dependency ordering in schemas/migrations/{sql_file.name}.",
                    )
                )
        integrity = conn.execute("PRAGMA integrity_check;").fetchall()
        fk_errors = conn.execute("PRAGMA foreign_key_check;").fetchall()
        migrated_tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';"
            ).fetchall()
        }
        schema_columns: dict[str, set[str]] = {}
        for tbl in migrated_tables:
            col_rows = conn.execute(f'PRAGMA table_info("{tbl}");').fetchall()
            schema_columns[tbl.lower()] = {str(r[1]).lower() for r in col_rows} | {"rowid", "_rowid_", "oid"}
    finally:
        conn.close()

    assert integrity == [("ok",)] and not fk_errors, format_violation(
        rule="Migrated in-memory SQLite schema MUST pass PRAGMA integrity_check and foreign_key_check.",
        because=f"integrity_check={integrity}, foreign_key_check={fk_errors}.",
        fix="Inspect foreign-key constraints and table definitions in schemas/migrations/*.sql.",
    )

    # Real KardenwortDB._apply_migration idempotency contract check
    db_file = tmp_path / "migration_contract.db"
    db = KardenwortDB(db_path=db_file, migrations_dir=repo_root / "schemas" / "migrations")
    db.run_migrations()
    db.run_migrations()
    with db.get_connection(read_only=True) as real_conn:
        real_integrity = [tuple(r) for r in real_conn.execute("PRAGMA integrity_check;").fetchall()]
        real_fk = real_conn.execute("PRAGMA foreign_key_check;").fetchall()
        applied_count = real_conn.execute("SELECT COUNT(*) FROM _migrations;").fetchone()[0]
    assert real_integrity == [("ok",)] and not real_fk and applied_count == len(migration_files), format_violation(
        rule="KardenwortDB._apply_migration MUST apply all migrations cleanly and remain idempotent.",
        because=f"integrity={real_integrity}, fk={real_fk}, applied={applied_count}/{len(migration_files)}.",
        fix="Inspect KardenwortDB._apply_migration and schemas/migrations/*.sql.",
    )

    referenced_tables: set[str] = set()
    column_violations: list[str] = []
    known_lower = {t.lower() for t in migrated_tables}
    for mod_name in SQL_TABLE_AUDIT_MODULES:
        tree = ast_cache.parse(repo_root / mod_name)
        referenced_tables.update(_extract_sql_tables(tree))
        for tbl, col in sorted(_extract_sql_column_refs(tree, known_lower)):
            if col not in schema_columns.get(tbl, set()):
                column_violations.append(f"{mod_name}:{tbl}.{col}")
    missing_tables = sorted((referenced_tables | CORE_REQUIRED_SQLITE_TABLES) - migrated_tables)
    assert not missing_tables and not column_violations, format_violation(
        rule="Every SQLite table and column referenced across all 9 SQL modules MUST exist in the migrated schema.",
        because=f"missing_tables={missing_tables}, unknown_columns={column_violations}.",
        fix="Add a forward-only SQL migration or fix the SQL table/column name typo.",
    )


def test_all_eight_config_dataclasses_match_json_schemas(repo_root: Path) -> None:
    import kardenwort_isolation as isolation_mod
    import kardenwort_secrets as secrets_mod
    from tests.schema_validator import (
        _SCHEMA_FILES,
        assert_dataclass_schema_parity,
        validate_dataclass,
    )

    disk_schemas = sorted(p.name for p in (repo_root / "schemas" / "config").glob("*.json"))
    registered_schemas = sorted(_SCHEMA_FILES.values())
    assert len(disk_schemas) == 8 and disk_schemas == registered_schemas, format_violation(
        rule="All 8 schemas/config/*.json files MUST be registered 1:1 in tests/schema_validator._SCHEMA_FILES.",
        because=f"disk={disk_schemas}, registered={registered_schemas}.",
        fix="Register every config JSON Schema in tests/schema_validator.py.",
    )
    config_classes = (
        desk.RuntimeTokenConfig,
        desk.BatchMergeConfig,
        desk.DeGCSConfig,
        desk.SentenceBoundaryConfig,
        desk.SentencesModeConfig,
        desk.HoverHighlightConfig,
        secrets_mod.SecretsConfig,
        isolation_mod.TestingIsolationConfig,
    )
    for cls in config_classes:
        assert_dataclass_schema_parity(cls)
        validate_dataclass(cls())


def test_all_json_schemas_are_valid(repo_root: Path) -> None:
    schema_files = sorted((repo_root / "schemas").rglob("*.json"))
    assert len(schema_files) >= 11, format_violation(
        rule="schemas/ MUST contain all canonical JSON contract schemas.",
        because=f"Only discovered {len(schema_files)} JSON files under schemas/.",
        fix="Verify schemas/config, schemas/fsm, schemas/ipc, and schemas/error_catalog.json exist.",
    )
    for path in schema_files:
        rel = path.relative_to(repo_root).as_posix()
        data = json.loads(path.read_text(encoding="utf-8"))
        schema_uri = data.get("$schema")
        if schema_uri == _DRAFT_2020_12_URI:
            jsonschema.Draft202012Validator.check_schema(data)
        elif schema_uri == _FSM_SCHEMA_URI:
            _validate_fsm_schema_document(data, rel)
        else:
            pytest.fail(
                format_violation(
                    rule="Every schemas/**/*.json file MUST declare a recognized $schema URI.",
                    because=f"{rel} declares unrecognized $schema={schema_uri!r}.",
                    fix=f"Use {_DRAFT_2020_12_URI!r} or {_FSM_SCHEMA_URI!r} in {rel}.",
                )
            )


def test_error_catalog_and_production_err_literal_parity(ast_cache: AstParseCache, repo_root: Path) -> None:
    catalog_path = repo_root / "schemas" / "error_catalog.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(catalog).validate(
        {"version": catalog["version"], "error_codes": catalog["error_codes"]}
    )
    code_list = [entry["code"] for entry in catalog["error_codes"]]
    assert len(code_list) == len(set(code_list)), format_violation(
        rule="schemas/error_catalog.json MUST NOT contain duplicate error codes.",
        because=f"Detected duplicate entries among {len(code_list)} catalog codes.",
        fix="Deduplicate error_codes entries in schemas/error_catalog.json.",
    )
    catalog_codes = set(code_list)
    enum_codes = {member.value for member in desk.ErrorCode}
    assert catalog_codes == enum_codes == set(desk._VALID_ERROR_CODES), format_violation(
        rule="schemas/error_catalog.json, ErrorCode enum, and _VALID_ERROR_CODES MUST stay 1:1 synchronized.",
        because=(
            f"catalog_only={sorted(catalog_codes - enum_codes)}, "
            f"enum_only={sorted(enum_codes - catalog_codes)}, "
            f"frozenset_diff={sorted(enum_codes ^ set(desk._VALID_ERROR_CODES))}."
        ),
        fix="Synchronize schemas/error_catalog.json and kardenwort_desk.ErrorCode.",
    )
    import kardenwort_controller as controller

    matrix = dict(controller.ERROR_STATUS_MATRIX)
    matrix_codes = set(matrix.keys())
    assert matrix_codes == catalog_codes, format_violation(
        rule="Runtime ERROR_STATUS_MATRIX MUST match schemas/error_catalog.json 1:1.",
        because=(
            f"missing_from_matrix={sorted(catalog_codes - matrix_codes)}, "
            f"extra_in_matrix={sorted(matrix_codes - catalog_codes)}."
        ),
        fix="Synchronize kardenwort_controller.ERROR_STATUS_MATRIX with schemas/error_catalog.json.",
    )
    invalid_statuses = {
        code: status
        for code, status in sorted(matrix.items())
        if type(status) is not int or not (400 <= status <= 599)
    }
    assert not invalid_statuses, format_violation(
        rule="Every ERROR_STATUS_MATRIX value MUST be an integer HTTP error status in 400..599.",
        because=f"Invalid HTTP status mappings: {invalid_statuses}.",
        fix="Assign integer HTTP 4xx/5xx statuses in kardenwort_controller.ERROR_STATUS_MATRIX.",
    )
    emitted: set[str] = set()
    for mod_path in ast_cache.desk_module_paths():
        for text in _iter_non_doc_strings(ast_cache.parse(mod_path)):
            emitted.update(_ERR_LITERAL_RE.findall(text))
    unregistered = sorted(emitted - catalog_codes)
    assert not unregistered, format_violation(
        rule="Every ERR_* string literal emitted by production Desk modules MUST be registered in error_catalog.json.",
        because=f"Unregistered ERR_* literals found: {unregistered}.",
        fix="Register each new ERR_* code in schemas/error_catalog.json and kardenwort_desk.ErrorCode.",
    )


def _assert_loaded_template_owner_defaults(repo_root: Path, tmp_path: Path) -> None:
    loaded_cfg, loaded_paths, loaded_gd, _ = desk.load_config(_write_temp_template_config(repo_root, tmp_path))
    actual = (
        loaded_cfg.get("settings", "default_language"),
        loaded_cfg.get("triggers", "run_lemma_enrichment"),
        loaded_paths.get("storage_backend"),
        loaded_gd.get("server_enabled"),
    )
    assert actual == ("en", "manual", "sqlite", True), format_violation(
        rule="load_config(config.ini.template) MUST preserve all four Owner Item 11A defaults.",
        because=f"Loaded tuple (lang, enrich, backend, server_enabled)={actual!r}.",
        fix="Ensure load_config and _migrate_config preserve template defaults without overriding them.",
    )


_TRACKED_INI_SECRET_KEY_NAMES = frozenset({
    "api_key",
    "api_token",
    "token",
    "password",
    "secret",
    "auth_key",
    "access_key",
    "private_key",
})
_TRACKED_INI_SECRET_KEY_SUFFIXES = (
    "_api_key",
    "_token",
    "_secret",
    "_password",
    "_auth_key",
    "_access_key",
    "_private_key",
)


def _is_tracked_ini_secret_key(key: str, section: str = "") -> bool:
    low = key.strip().lower()
    if low in _TRACKED_INI_SECRET_KEY_NAMES:
        return True
    if section.strip().lower() == "deepl" and low == "key":
        return True
    return low.endswith(_TRACKED_INI_SECRET_KEY_SUFFIXES)


def _has_url_userinfo(raw_val: str | None) -> bool:
    text = (raw_val or "").strip()
    if "://" not in text or "@" not in text:
        return False
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError:
        return False
    return bool(parsed.username or parsed.password)


def _resolve_git_toplevel(repo_root: Path) -> Path:
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    return Path(proc.stdout.strip()).resolve()


def _list_tracked_ini_files(git_root: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "ls-files", "*.ini", "*.ini.template"],
        cwd=git_root,
        capture_output=True,
        text=True,
        check=True,
    )
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _scan_ini_files_for_secrets(base_root: Path, rel_paths: Sequence[str]) -> list[str]:
    leaked: list[str] = []
    for rel_path in rel_paths:
        cfg_path = base_root / rel_path
        if not cfg_path.is_file():
            continue
        parsed_cfg = configparser.ConfigParser(allow_no_value=True, interpolation=None)
        try:
            parsed_cfg.read(cfg_path, encoding="utf-8-sig")
        except configparser.Error as exc:
            leaked.append(f"{rel_path}:<PARSE_ERROR:{type(exc).__name__}>")
            continue
        for key, raw_val in parsed_cfg.defaults().items():
            if (_is_tracked_ini_secret_key(key, "DEFAULT") and (raw_val or "").strip()) or _has_url_userinfo(raw_val):
                leaked.append(f"{rel_path}:[DEFAULT] {key}")
        for section in parsed_cfg.sections():
            for key, raw_val in parsed_cfg.items(section):
                if (_is_tracked_ini_secret_key(key, section) and (raw_val or "").strip()) or _has_url_userinfo(raw_val):
                    leaked.append(f"{rel_path}:[{section}] {key}")
    return leaked


def test_config_template_and_runtime_default_parity(repo_root: Path, tmp_path: Path) -> None:
    tpl = configparser.ConfigParser(allow_no_value=True, interpolation=None)
    tpl.read(repo_root / "config.ini.template", encoding="utf-8-sig")
    expected_template = {
        ("settings", "default_language"): "en",
        ("triggers", "run_lemma_enrichment"): "manual",
        ("storage", "backend"): "sqlite",
        ("server", "enabled"): "true",
        ("server", "api_key"): "",
        ("sentences_mode", "sentence_deduplicate_pos_aware"): "true",
        ("sentences_mode", "overview_deduplicate_pos_aware"): "false",
        ("settings", "deduplicate_pos_aware"): "true",
    }
    mismatches = {
        f"[{s}] {k}": (tpl.get(s, k, fallback="<MISSING>").strip(), exp)
        for (s, k), exp in expected_template.items()
        if tpl.get(s, k, fallback="<MISSING>").strip() != exp
    }
    assert not mismatches, format_violation(
        rule="config.ini.template MUST uphold Owner Item 11A, Item 3A, and scrubbed secret defaults.",
        because=f"Template mismatches (actual, expected): {mismatches}.",
        fix="Restore canonical defaults in config.ini.template.",
    )
    git_root = _resolve_git_toplevel(repo_root)
    desk_tpl_rel = (repo_root / "config.ini.template").resolve().relative_to(git_root).as_posix()
    tracked_ini_files = _list_tracked_ini_files(git_root)
    assert desk_tpl_rel in tracked_ini_files and len(tracked_ini_files) >= 2, format_violation(
        rule="Static E0 secret scanner MUST enumerate tracked *.ini and *.ini.template files via git ls-files.",
        because=f"Unexpected tracked INI list under {git_root}: {tracked_ini_files}.",
        fix="Run tests inside the git repository with tracked INI files intact.",
    )
    leaked_secrets = _scan_ini_files_for_secrets(git_root, tracked_ini_files)
    assert not leaked_secrets, format_violation(
        rule="ALL git-tracked *.ini and *.ini.template files MUST NOT contain plaintext credentials.",
        because=f"Non-empty secret key(s) detected in tracked INI file(s): {leaked_secrets}.",
        fix="Move credentials into ~/.kardenwort/secrets.ini and leave tracked INI secret key(s) empty.",
    )
    probe_dir = tmp_path / "ini_secret_scanner_probe"
    probe_dir.mkdir()
    (probe_dir / "probe.ini").write_text(
        "[probe]\n"
        "api_key = leaked-1\n"
        "api_token = leaked-2\n"
        "custom_api_key = leaked-3\n"
        "auth_token = leaked-4\n"
        "client_secret = leaked-5\n"
        "db_password = leaked-6\n"
        "auth_key = leaked-7\n"
        "aws_access_key = leaked-8\n"
        "ssh_private_key = leaked-9\n"
        "service_url = http://user:pass@127.0.0.1:8081\n"
        "plain_url = http://127.0.0.1:8081\n"
        "prompt_template = non-secret-prompt\n"
        "empty_api_key =\n"
        "; commented_token = ignored\n"
        "[DeepL]\n"
        "Key = leaked-deepl\n",
        encoding="utf-8",
    )
    probe_hits = _scan_ini_files_for_secrets(probe_dir, ["probe.ini"])
    assert probe_hits == [
        "probe.ini:[probe] api_key",
        "probe.ini:[probe] api_token",
        "probe.ini:[probe] custom_api_key",
        "probe.ini:[probe] auth_token",
        "probe.ini:[probe] client_secret",
        "probe.ini:[probe] db_password",
        "probe.ini:[probe] auth_key",
        "probe.ini:[probe] aws_access_key",
        "probe.ini:[probe] ssh_private_key",
        "probe.ini:[probe] service_url",
        "probe.ini:[DeepL] key",
    ], f"Secret-leak scanner self-check mismatch: {probe_hits}"
    _assert_loaded_template_owner_defaults(repo_root, tmp_path)
    # Owner Item 11A strict runtime fallback parity (empty config matches config.ini.template defaults).
    min_cfg, min_paths, min_gd, _ = desk.load_config(_write_minimal_empty_defaults_config(tmp_path))
    fallback_checks = {
        "default_language": (min_cfg.get("settings", "default_language", fallback=""), {"en"}),
        "run_lemma_enrichment": (min_cfg.get("triggers", "run_lemma_enrichment", fallback=""), {"manual"}),
        "storage.backend": (min_paths.get("storage_backend"), {"sqlite"}),
        "server.enabled": (min_gd.get("server_enabled"), {True}),
    }
    unexpected = {k: val for k, (val, allowed) in fallback_checks.items() if val not in allowed}
    assert not unexpected, format_violation(
        rule="Empty-config runtime fallback defaults MUST match Owner Item 11A (en, manual, sqlite, True).",
        because=f"Unexpected empty-config runtime fallback values: {unexpected}.",
        fix="Align empty-config runtime fallbacks to Owner Item 11A (en, manual, sqlite, True).",
    )


def _tier_entry_issue(tier: str, entry: Path, allowed: frozenset[str]) -> str | None:
    if entry.is_dir():
        return None if entry.name == "__pycache__" else f"unexpected subdirectory tests/{tier}/{entry.name}/"
    if entry.is_file() and entry.suffix == ".py" and entry.name not in allowed:
        return f"unlisted canonical test file tests/{tier}/{entry.name}"
    return None


def _check_single_tier_dir(tier: str, tier_dir: Path, allowed: frozenset[str]) -> list[str]:
    if not tier_dir.is_dir():
        return [f"missing canonical directory tests/{tier}/"]
    issues = [_tier_entry_issue(tier, entry, allowed) for entry in sorted(tier_dir.iterdir())]
    return [item for item in issues if item is not None]


def _check_canonical_tier_files(tests_dir: Path) -> list[str]:
    issues: list[str] = []
    for tier, allowed in CANONICAL_TEST_MANIFEST.items():
        issues.extend(_check_single_tier_dir(tier, tests_dir / tier, allowed))
    return issues


def test_canonical_and_legacy_test_file_manifests_prevent_bloat(repo_root: Path) -> None:
    tests_dir = repo_root / "tests"
    actual_legacy = {p.name for p in tests_dir.glob("test_*.py")}
    added_legacy = sorted(actual_legacy - FROZEN_LEGACY_TEST_FILES)
    missing_legacy = sorted(FROZEN_LEGACY_TEST_FILES - actual_legacy)
    tier_issues = _check_canonical_tier_files(tests_dir)
    holdout_exists = (tests_dir / "holdout").exists()
    assert not added_legacy and not missing_legacy and not tier_issues and not holdout_exists, format_violation(
        rule="Tests MUST conform to the fixed canonical file manifest and frozen 299-file legacy baseline.",
        because=(
            f"added_legacy={added_legacy}, missing_legacy={missing_legacy}, "
            f"tier_issues={tier_issues}, public_holdout_exists={holdout_exists}."
        ),
        fix="Fold new assertions into the matching existing canonical domain/UC test file; keep holdout external.",
    )


def test_all_javascript_files_pass_node_syntax_check(repo_root: Path) -> None:
    js_files = sorted(list((repo_root / "web").rglob("*.js")) + list((repo_root / "assets").rglob("*.js")))
    assert len(js_files) >= 21, format_violation(
        rule="Static JS syntax gate MUST scan all bundled web/ and assets/ JavaScript files.",
        because=f"Expected at least 21 JS files, found {len(js_files)}.",
        fix="Verify web/ and assets/ JS sources are present.",
    )
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_run_node_check, js_files))
    failures = [f"{p.relative_to(repo_root).as_posix()}: {err}" for p, rc, err in results if rc != 0]
    assert not failures, format_violation(
        rule="All bundled JavaScript files MUST pass `node --check` cleanly.",
        because="; ".join(failures),
        fix="Fix the reported JavaScript syntax error(s) and re-run E0.",
    )


_JS_COMMENT_OR_STRING_RE = re.compile(
    r"""(?P<string>'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`)|(?P<comment>//[^\n]*|/\*[\s\S]*?\*/)""",
)
_JS_LOCALSTORAGE_TOKEN_PATTERNS = (
    ("kardenwort_api_token", re.compile(r"\bkardenwort_api_token\b", re.IGNORECASE)),
    (
        "localStorage_token_access",
        re.compile(
            r"\blocalStorage\b[^\n;]*\b(?:kardenwort_api_token|api_token|api_key|auth_token|access_token|token)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "storage_helper_localStorage_token",
        re.compile(
            r"(?:get|set|read|write|remove)StorageItem\s*\(\s*['\"]localStorage['\"][^\n;]*"
            r"(?:kardenwort_api_token|api_token|api_key|auth_token|access_token|token)",
            re.IGNORECASE,
        ),
    ),
)


def _strip_js_comments(source: str) -> str:
    return _JS_COMMENT_OR_STRING_RE.sub(lambda m: m.group("string") or "", source)


def _scan_js_for_localstorage_token_persistence(source: str, rel_path: str) -> list[str]:
    stripped = _strip_js_comments(source)
    hits: list[str] = []
    for line_no, line in enumerate(stripped.splitlines(), start=1):
        for label, pattern in _JS_LOCALSTORAGE_TOKEN_PATTERNS:
            if pattern.search(line):
                hits.append(f"{rel_path}:{line_no} ({label})")
                break
    return hits


def test_frontend_javascript_forbids_localstorage_token_persistence(repo_root: Path) -> None:
    js_files = sorted(list((repo_root / "web").rglob("*.js")) + list((repo_root / "assets").rglob("*.js")))
    assert len(js_files) >= 21, format_violation(
        rule="Static E0 token-storage guard MUST scan all bundled web/ and assets/ JavaScript files.",
        because=f"Expected at least 21 JS files, found {len(js_files)}.",
        fix="Verify web/ and assets/ JS sources are present.",
    )
    violations: list[str] = []
    for js_path in js_files:
        rel = js_path.relative_to(repo_root).as_posix()
        violations.extend(_scan_js_for_localstorage_token_persistence(js_path.read_text(encoding="utf-8"), rel))
    assert not violations, format_violation(
        rule="Frontend JavaScript in web/ and assets/ MUST NOT persist or read auth tokens via localStorage.",
        because=f"Forbidden localStorage token access detected: {violations}.",
        fix="Keep auth tokens strictly in memory / #kardenwort-admin-bootstrap; never touch localStorage for tokens.",
    )
    probe_bad = (
        "localStorage.setItem('kardenwort_api_token', t);\n"
        "const tok = localStorage.getItem('api_token');\n"
        "localStorage['api_key'] = x;\n"
        "writeStorageItem('localStorage', 'token', x);\n"
    )
    probe_good = (
        "// Never store api_token in localStorage\n"
        "removeStorageItem('localStorage', 'kw_highlight_same_lemma');\n"
    )
    assert len(_scan_js_for_localstorage_token_persistence(probe_bad, "probe_bad.js")) == 4
    assert _scan_js_for_localstorage_token_persistence(probe_good, "probe_good.js") == []


def test_bundled_javascript_has_no_compiler_coupling(repo_root: Path) -> None:
    js_root = repo_root / "web" / "js"
    banned_files = [
        p.relative_to(repo_root).as_posix()
        for p in sorted(list(js_root.rglob("*.d.ts")) + list(js_root.rglob("jsconfig.json")))
    ]
    marker_hits = [
        f"{p.relative_to(repo_root).as_posix()}:{marker}"
        for p in sorted(js_root.rglob("*.js"))
        for marker in COMPILER_COUPLING_MARKERS
        if marker in p.read_text(encoding="utf-8")
    ]
    assert not banned_files and not marker_hits, format_violation(
        rule="Bundled web/js/ MUST remain plain JavaScript with zero TypeScript compiler coupling.",
        because=f"banned_files={banned_files}, marker_hits={marker_hits}.",
        fix="Remove TypeScript declaration files, jsconfig.json, and @ts-*/@type/import() compiler pragmas.",
    )


def test_canonical_suites_enforce_no_sleep_no_db_mocks_and_three_mock_limit(
    ast_cache: AstParseCache,
    repo_root: Path,
) -> None:
    violations: list[str] = []
    for tier in CANONICAL_HYGIENE_TIERS:
        for test_file in sorted((repo_root / "tests" / tier).glob("test_*.py")):
            rel = test_file.relative_to(repo_root).as_posix()
            violations.extend(_audit_canonical_test_tree(ast_cache.parse(test_file), rel))
    harness_files = (
        repo_root / "tests" / "conftest.py",
        repo_root / "tests" / "e2e" / "conftest.py",
        repo_root / "tests" / "fixtures" / "sidecar_twins.py",
    )
    for harness_file in harness_files:
        if harness_file.is_file():
            rel = harness_file.relative_to(repo_root).as_posix()
            violations.extend(_audit_call_issues(ast_cache.parse(harness_file), rel))
    assert not violations, format_violation(
        rule="Canonical suites and test harnesses MUST contain zero sleep, zero DB mocks, and <= 3 mocks/test.",
        because="; ".join(violations),
        fix="Replace sleeps with condition polling, use real isolated SQLite, and extract pure helpers if > 3 mocks.",
    )


def test_canonical_hygiene_scanner_catches_forbidden_patterns() -> None:
    sample = (
        "import time\n"
        "from unittest.mock import MagicMock, patch\n"
        "def test_bad(page, monkeypatch):\n"
        "    time.sleep(0.1)\n"
        "    page.wait_for_timeout(500)\n"
        "    with patch('kardenwort_db.KardenwortDB'):\n"
        "        a, b, c, d = MagicMock(), MagicMock(), MagicMock(), MagicMock()\n"
        "def test_bad_monkeypatch_and_patch_object(monkeypatch, desk):\n"
        "    monkeypatch.setattr(kardenwort_db, 'KardenwortDB', object)\n"
        "    patch.object(desk.SqliteStorageAdapter, 'save_session')\n"
        "    patch(target='sqlite3.connect')\n"
        "    monkeypatch.setattr(desk, 'a', 1)\n"
        "    monkeypatch.setattr(desk, 'b', 2)\n"
        "    monkeypatch.setattr(desk, 'c', 3)\n"
        "    monkeypatch.setattr(desk, 'd', 4)\n"
    )
    findings = _audit_canonical_test_tree(ast.parse(sample, filename="probe.py"), "probe.py")
    joined = "\n".join(findings)
    assert (
        "time.sleep" in joined
        and "wait_for_timeout" in joined
        and "KardenwortDB" in joined
        and "SqliteStorageAdapter" in joined
        and "sqlite3" in joined
        and "test_bad uses" in joined
        and "test_bad_monkeypatch_and_patch_object uses" in joined
        and "> 3 limit" in joined
    ), format_violation(
        rule=(
            "Canonical test-hygiene AST scanner MUST detect sleep, wait_for_timeout, DB mocks "
            "(including monkeypatch.setattr, patch.object, attributes, kwargs), and > 3 mocks."
        ),
        because=f"Scanner missed one or more synthetic violations: {findings}.",
        fix="Verify _audit_canonical_test_tree checks all prohibited patterns across positional and keyword args.",
    )


def _is_broad_silent_except_handler(handler: ast.ExceptHandler) -> bool:
    if len(handler.body) != 1 or not isinstance(handler.body[0], (ast.Pass, ast.Continue)):
        return False
    if handler.type is None:
        return True
    return any(
        isinstance(node, ast.Name) and node.id in {"Exception", "BaseException"}
        for node in ast.walk(handler.type)
    )


def _find_silent_except_violations(
    ast_cache: AstParseCache,
    repo_root: Path,
    filename: str,
    target_funcs: frozenset[str],
) -> tuple[list[str], list[str]]:
    tree = ast_cache.parse(repo_root / filename)
    found: set[str] = set()
    violations: list[str] = []
    for func in _module_functions(tree):
        if func.name not in target_funcs:
            continue
        found.add(func.name)
        for node in ast.walk(func):
            if isinstance(node, ast.ExceptHandler) and _is_broad_silent_except_handler(node):
                violations.append(f"{filename}:{node.lineno} in {func.name}")
    missing = [f"{filename}:{name}" for name in sorted(target_funcs - found)]
    return missing, violations


def test_remediated_controller_and_desk_functions_have_no_silent_except_pass(
    ast_cache: AstParseCache,
    repo_root: Path,
) -> None:
    missing: list[str] = []
    violations: list[str] = []
    for filename, target_funcs in REMEDIATED_FAIL_FAST_FUNCTIONS.items():
        file_missing, file_hits = _find_silent_except_violations(ast_cache, repo_root, filename, target_funcs)
        missing.extend(file_missing)
        violations.extend(file_hits)
    assert not missing and not violations, format_violation(
        rule=(
            "Remediated controller/desk functions MUST NOT silently swallow exceptions "
            "with `except Exception: pass/continue`."
        ),
        because=f"missing={missing}, silent_swallowers={violations}.",
        fix=(
            "Fail fast with ValueError on invalid explicit config/mapping, "
            "or narrow exception types and log via logger.warning."
        ),
    )


def test_silent_except_scanner_catches_forbidden_handlers() -> None:
    sample = (
        "def bad():\n"
        "    try:\n"
        "        pass\n"
        "    except Exception:\n"
        "        pass\n"
        "    for _ in range(1):\n"
        "        try:\n"
        "            pass\n"
        "        except Exception:\n"
        "            continue\n"
        "    try:\n"
        "        pass\n"
        "    except:\n"
        "        pass\n"
        "    try:\n"
        "        pass\n"
        "    except ValueError as exc:\n"
        "        logger.warning('%s', exc)\n"
    )
    tree = ast.parse(sample, filename="probe_silent.py")
    flagged = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.ExceptHandler) and _is_broad_silent_except_handler(node)
    ]
    assert len(flagged) == 3, format_violation(
        rule="Hashimoto silent-except scanner MUST flag broad pass/continue handlers and allow narrowed logged ones.",
        because=f"Expected exactly 3 flagged handlers in synthetic probe, got lines={flagged}.",
        fix="Verify _is_broad_silent_except_handler catches Exception/BaseException/bare pass/continue only.",
    )


def test_frontend_skeleton_and_workspace_tabs_hashimoto_guards(repo_root: Path) -> None:
    app_js = (repo_root / "web" / "js" / "app.js").read_text(encoding="utf-8")
    assert r"/\.\.\.$/" not in app_js, format_violation(
        rule="web/js/app.js MUST NOT detect skeleton placeholders using trailing-ellipsis regex `/\\.\\.\\.$/`.",
        because="Found `/\\.\\.\\.$/` heuristic in web/js/app.js, risking deletion of real ellipsis translations.",
        fix="Use explicit `data-skeleton-placeholder=\"true\"` markers and bounded legacy label allowlist.",
    )
    tabs_rel = "web/js/components/WorkspaceTabs.js"
    tabs_js = (repo_root / tabs_rel).read_text(encoding="utf-8")
    extracted_tabs = _run_node_js_analyzer(
        [{
            "path": str(repo_root / tabs_rel),
            "rel": tabs_rel,
            "names": ["formatProviderSkeletonLabel", "getTextBaseProvider"],
        }],
        include_source=True,
    )
    fpsl_info = extracted_tabs[tabs_rel]["functions"].get("formatProviderSkeletonLabel")
    assert fpsl_info is not None, format_violation(
        rule="WorkspaceTabs.js MUST define formatProviderSkeletonLabel delegating fail-fast to window.",
        because="Could not locate function formatProviderSkeletonLabel in web/js/components/WorkspaceTabs.js.",
        fix="Restore canonical fail-fast formatProviderSkeletonLabel delegator in WorkspaceTabs.js.",
    )
    body = fpsl_info["source"]
    forbidden_keys = [k for k in ("'argos':", "'google':", "'deepl':", "'intellifiller':") if k in body]
    has_throw = "throw new Error('Required canonical formatProviderSkeletonLabel helper is unavailable')" in body
    assert has_throw and not forbidden_keys, format_violation(
        rule="WorkspaceTabs.formatProviderSkeletonLabel MUST delegate fail-fast with zero inline fallback map.",
        because=f"has_throw={has_throw}, forbidden_inline_map_keys={forbidden_keys}.",
        fix="Delete inline provider label map and throw Error when window.formatProviderSkeletonLabel is absent.",
    )

    # Owner Decision 4A: zero "cached:sqlite" / 'cached:sqlite' literals in production Python or JS
    prod_sources: list[Path] = sorted(repo_root.glob("kardenwort_*.py"))
    prod_sources.extend(sorted((repo_root / "web" / "js").rglob("*.js")))
    prod_sources.extend(sorted((repo_root / "assets").glob("*.js")))
    cached_hits = [
        str(p.relative_to(repo_root))
        for p in prod_sources
        if ("'cached:sqlite'" in p.read_text(encoding="utf-8") or '"cached:sqlite"' in p.read_text(encoding="utf-8"))
    ]
    assert not cached_hits, format_violation(
        rule="Production Python and JS files MUST contain zero 'cached:sqlite' literals (Owner Decision 4A).",
        because=f"Found 'cached:sqlite' literal(s) in: {cached_hits}.",
        fix="Remove synthetic cached:sqlite tooltip/guard literals; omit synthetic cache attribution.",
    )

    # Trailing-ellipsis blocker guard in app.js and translation-validation.js
    tv_js = (repo_root / "web" / "js" / "translation-validation.js").read_text(encoding="utf-8")
    ellipsis_hits = [
        label
        for label, src in (("web/js/app.js", app_js), ("web/js/translation-validation.js", tv_js))
        if (".endsWith('...')" in src or '.endsWith("...")' in src or ".slice(-3)" in src)
    ]
    assert not ellipsis_hits, format_violation(
        rule="app.js and translation-validation.js MUST NOT use trailing-ellipsis text heuristics.",
        because=f"Found trailing-ellipsis heuristic in: {ellipsis_hits}.",
        fix="Determine unfinished state from skeleton DOM markers, stored failures, or bounded legacy labels.",
    )

    # WorkspaceTabs shadow / drifted fallback guard
    assert "function syncSelectionsToCardsAndState(" not in tabs_js, format_violation(
        rule="WorkspaceTabs.js MUST NOT define a local shadow syncSelectionsToCardsAndState stub.",
        because="Found local `function syncSelectionsToCardsAndState(` in web/js/components/WorkspaceTabs.js.",
        fix="Delegate fail-fast to canonical window.syncSelectionsToCardsAndState.",
    )
    gtbp_info = extracted_tabs[tabs_rel]["functions"].get("getTextBaseProvider")
    gtbp_body = gtbp_info["source"] if gtbp_info else ""
    assert "throw new Error('Required canonical getTextBaseProvider helper is unavailable')" in gtbp_body, (
        format_violation(
            rule="WorkspaceTabs.getTextBaseProvider MUST delegate fail-fast to window.getTextBaseProvider.",
            because="Missing fail-fast throw in WorkspaceTabs.js getTextBaseProvider.",
            fix="Delete inline bootstrap/DOM fallback and throw when window.getTextBaseProvider is unavailable.",
        )
    )


_CORE_DOCUMENTED_API_ROUTES: tuple[str, ...] = (
    "/api/v1/health",
    "/api/v1/shutdown",
    "/session/render",
    "/api/v1/render",
    "/session/status",
    "/events",
    "/api/v1/events",
    "/session/save",
    "/session/save-receipt",
    "/session/reword",
    "/session/retext",
    "/session/export",
    "/api/v1/export",
    "/api/v1/client-view",
    "/api/v1/config",
    "/api/v1/set-language",
    "/api/v1/browser-state/import",
    "/internal/selection",
    "/verify-language",
    "/api/v1/confirm-language",
    "/api/v1/audio/synthesize",
    "/lookup",
    "/api/v1/lookup",
    "/api/v1/tag",
    "/admin",
    "/api/v1/admin/sessions*",
    "/api/v1/admin/projects*",
    "/api/v1/admin/projects/synthesize",
    "/api/v1/admin/sessions/batch-delete",
)
_CONTRACT_ROUTE_TOKEN_RE = re.compile(r"`(/[a-zA-Z0-9_/*.\-]+)`")


def _route_covered_by_exact_paths(endpoint: str, exact_paths: frozenset[str]) -> bool:
    if endpoint.endswith("*"):
        prefix = endpoint[:-1]
        return any(path.startswith(prefix) for path in exact_paths)
    return endpoint in exact_paths


def _wiki_documented_api_routes() -> list[str]:
    wiki_root = resolve_wiki_root(Path(__file__).resolve().parents[2])
    if wiki_root is None:
        return []
    contract_path = wiki_root / "contracts" / "20261213181510-service-api-sse-and-error-contracts.md"
    if not contract_path.is_file():
        return []
    text = contract_path.read_text(encoding="utf-8")
    section_match = re.search(r"## 2\. Canonical HTTP REST Surface(.*?)## 3\.", text, re.S)
    if section_match is None:
        return []
    return _CONTRACT_ROUTE_TOKEN_RE.findall(section_match.group(1))


def _controller_handler_methods(
    ast_cache: AstParseCache,
    repo_root: Path,
) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    tree = ast_cache.parse(repo_root / "kardenwort_controller.py")
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "ControllerRequestHandler":
            return {
                item.name: item
                for item in node.body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
    return {}


def _controller_handler_signatures(ast_cache: AstParseCache, repo_root: Path) -> dict[str, list[str]]:
    return {
        name: [arg.arg for arg in fn.args.args]
        for name, fn in _controller_handler_methods(ast_cache, repo_root).items()
    }


def _call_target_name(call: ast.Call) -> tuple[bool, str | None]:
    func = call.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "self":
        return True, func.attr
    if isinstance(func, ast.Name):
        return False, func.id
    return False, None


def _is_allow_browser_nav_false(call: ast.Call) -> bool:
    for kw in call.keywords:
        if kw.arg == "allow_browser_nav":
            return isinstance(kw.value, ast.Constant) and kw.value.value is False
    return False


def _except_catches_structured_error(handler: ast.ExceptHandler) -> bool:
    exc_type = handler.type
    if exc_type is None:
        return True
    if isinstance(exc_type, ast.Name) and exc_type.id == "StructuredError":
        return True
    if isinstance(exc_type, ast.Tuple):
        return any(isinstance(elt, ast.Name) and elt.id == "StructuredError" for elt in exc_type.elts)
    return False


def _is_method_ne_get_test(test: ast.AST) -> bool:
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
        return False
    if not isinstance(test.ops[0], ast.NotEq):
        return False
    left, right = test.left, test.comparators[0]
    return (
        isinstance(left, ast.Name)
        and left.id == "method"
        and isinstance(right, ast.Constant)
        and right.value == "GET"
    )


def _node_calls_self_auth_token(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            is_self, attr = _call_target_name(sub)
            if is_self and attr == "_authenticate_token":
                return True
    return False


def _call_disables_require_configured(node: ast.Call) -> bool:
    for kw in node.keywords:
        if kw.arg == "require_configured":
            return not (isinstance(kw.value, ast.Constant) and kw.value.value is True)
    return False


def _extract_string_set(node: ast.expr) -> set[str] | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        vals: set[str] = set()
        for elt in node.elts:
            if not (isinstance(elt, ast.Constant) and isinstance(elt.value, str)):
                return None
            vals.add(elt.value)
        return vals
    return None


def _eval_method_predicate(test: ast.expr, http_method: str) -> bool | None:
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        inner = _eval_method_predicate(test.operand, http_method)
        return None if inner is None else (not inner)
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
        return None
    if not (isinstance(test.left, ast.Name) and test.left.id == "method"):
        return None
    op = test.ops[0]
    rhs = _extract_string_set(test.comparators[0])
    if rhs is None:
        return None
    if isinstance(op, ast.Eq):
        return len(rhs) == 1 and http_method in rhs
    if isinstance(op, ast.NotEq):
        return len(rhs) == 1 and http_method not in rhs
    if isinstance(op, ast.In):
        return http_method in rhs
    if isinstance(op, ast.NotIn):
        return http_method not in rhs
    return None


def _node_direct_auth_kind(
    node: ast.AST,
    http_method: str,
    methods: Mapping[str, ast.FunctionDef | ast.AsyncFunctionDef],
    depth: int,
) -> str:
    found = "none"
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Call):
            continue
        is_self, target = _call_target_name(sub)
        if not is_self:
            continue
        if target == "_authenticate_token":
            if _call_disables_require_configured(sub):
                return "unsafe_unconfigured"
            found = "token"
        elif target == "_require_credential_admission":
            cand = "token" if _is_allow_browser_nav_false(sub) else "browser"
            if found == "none":
                found = cand
        elif depth < 1 and target in methods:
            helper_auth, _ = _block_method_auth(methods[target].body, http_method, methods, depth + 1)
            if helper_auth == "unsafe_unconfigured":
                return "unsafe_unconfigured"
            if helper_auth in ("token", "browser") and found == "none":
                found = helper_auth
    return found


def _merge_if_branch_auth(
    b_auth: str,
    b_exits: bool,
    e_auth: str,
    e_exits: bool,
) -> tuple[str, bool]:
    if "unsafe_unconfigured" in (b_auth, e_auth):
        return "unsafe_unconfigured", False
    if b_auth == "raised" and e_auth == "raised":
        return "raised", True
    if b_auth == "raised":
        return e_auth, e_exits
    if e_auth == "raised":
        return b_auth, b_exits
    if (b_exits and b_auth == "none") or (e_exits and e_auth == "none"):
        return "none", True
    if b_auth == "token" and e_auth == "token":
        return "token", b_exits and e_exits
    if b_auth in ("token", "browser") and e_auth in ("token", "browser"):
        return "browser", b_exits and e_exits
    return "none", b_exits and e_exits


def _stmt_method_auth(
    stmt: ast.stmt,
    http_method: str,
    methods: Mapping[str, ast.FunctionDef | ast.AsyncFunctionDef],
    depth: int,
) -> tuple[str, bool]:
    if isinstance(stmt, ast.Raise):
        return "raised", True
    if isinstance(stmt, ast.Return):
        val_auth = _node_direct_auth_kind(stmt.value, http_method, methods, depth) if stmt.value else "none"
        return val_auth, True
    if isinstance(stmt, ast.If):
        pred = _eval_method_predicate(stmt.test, http_method)
        if pred is True:
            return _block_method_auth(stmt.body, http_method, methods, depth)
        if pred is False:
            return _block_method_auth(stmt.orelse, http_method, methods, depth)
        b_auth, b_exits = _block_method_auth(stmt.body, http_method, methods, depth)
        e_auth, e_exits = _block_method_auth(stmt.orelse, http_method, methods, depth)
        return _merge_if_branch_auth(b_auth, b_exits, e_auth, e_exits)
    if isinstance(stmt, ast.Try):
        if any(_except_catches_structured_error(h) for h in stmt.handlers):
            if any(_node_calls_self_auth_token(s) for s in stmt.body):
                return "none", False
        return _block_method_auth(stmt.body, http_method, methods, depth)
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        return _block_method_auth(stmt.body, http_method, methods, depth)
    return _node_direct_auth_kind(stmt, http_method, methods, depth), False


def _block_method_auth(
    stmts: Sequence[ast.stmt],
    http_method: str,
    methods: Mapping[str, ast.FunctionDef | ast.AsyncFunctionDef],
    depth: int,
) -> tuple[str, bool]:
    established = "none"
    for stmt in stmts:
        st_auth, st_exits = _stmt_method_auth(stmt, http_method, methods, depth)
        if st_auth == "unsafe_unconfigured":
            return "unsafe_unconfigured", False
        if established == "none":
            if st_auth == "raised":
                return "raised", True
            if st_auth in ("token", "browser"):
                established = st_auth
                if st_exits:
                    return established, True
            elif st_exits:
                return "none", True
        elif st_exits:
            return established, True
    return established, False


def _analyze_handler_auth_ast(
    handler_name: str,
    methods: Mapping[str, ast.FunctionDef | ast.AsyncFunctionDef],
    route_methods: tuple[str, ...] | None = None,
) -> dict[str, object]:
    info: dict[str, object] = {
        "has_auth_token": False,
        "has_token_only_admission": False,
        "has_browser_nav_admission": False,
        "has_optional_try_auth": False,
        "has_non_get_guarded_auth": False,
        "has_unconfigured_auth_bypass": False,
        "rejects_query_token": False,
        "method_auth": {},
    }
    visited: set[str] = set()
    queue_names: list[tuple[str, int]] = [(handler_name, 0)]
    while queue_names:
        cur_name, depth = queue_names.pop(0)
        if cur_name in visited or cur_name not in methods:
            continue
        visited.add(cur_name)
        fn = methods[cur_name]
        for node in ast.walk(fn):
            if isinstance(node, ast.Try) and any(_except_catches_structured_error(h) for h in node.handlers):
                if any(_node_calls_self_auth_token(stmt) for stmt in node.body):
                    info["has_optional_try_auth"] = True
            elif isinstance(node, ast.If) and _is_method_ne_get_test(node.test):
                if any(_node_calls_self_auth_token(stmt) for stmt in node.body):
                    info["has_non_get_guarded_auth"] = True
            elif isinstance(node, ast.Call):
                is_self, target = _call_target_name(node)
                if is_self and target == "_authenticate_token":
                    info["has_auth_token"] = True
                    if _call_disables_require_configured(node):
                        info["has_unconfigured_auth_bypass"] = True
                elif is_self and target == "_require_credential_admission":
                    if _is_allow_browser_nav_false(node):
                        info["has_token_only_admission"] = True
                    else:
                        info["has_browser_nav_admission"] = True
                elif target == "_has_query_token_param":
                    info["rejects_query_token"] = True
                elif (
                    is_self
                    and depth < 1
                    and target in methods
                    and target not in ("_authenticate_token", "_require_credential_admission")
                ):
                    queue_names.append((target, depth + 1))

    if handler_name in methods:
        checked_methods = [m for m in (route_methods or ("GET", "POST")) if m != "OPTIONS"]
        method_auth: dict[str, str] = {}
        for http_method in checked_methods:
            auth_res, _ = _block_method_auth(methods[handler_name].body, http_method, methods, 0)
            method_auth[http_method] = auth_res
            if auth_res == "unsafe_unconfigured":
                info["has_unconfigured_auth_bypass"] = True
        info["method_auth"] = method_auth
    return info


def _check_route_auth_policy_matches_ast(
    route_label: str,
    policy: str,
    route_methods: tuple[str, ...],
    auth_info: Mapping[str, object],
) -> str | None:
    if auth_info.get("has_unconfigured_auth_bypass"):
        return f"{route_label} (require_configured=False bypass, ast={dict(auth_info)})"
    non_opt = [m for m in route_methods if m != "OPTIONS"]
    method_auth = auth_info.get("method_auth")
    per_method = method_auth if isinstance(method_auth, Mapping) else {}
    if policy == "public":
        if (
            "POST" in route_methods
            or auth_info["has_auth_token"]
            or auth_info["has_token_only_admission"]
            or auth_info["has_browser_nav_admission"]
        ):
            return f"{route_label} (declared=public, ast={dict(auth_info)})"
        return None
    if policy == "token_required":
        enforces_token = bool(auth_info["has_auth_token"] or auth_info["has_token_only_admission"])
        all_branches_token = bool(non_opt) and all(per_method.get(m) in ("token", "raised") for m in non_opt)
        if (
            not enforces_token
            or not all_branches_token
            or auth_info["has_browser_nav_admission"]
            or auth_info["has_optional_try_auth"]
        ):
            return f"{route_label} (declared=token_required, ast={dict(auth_info)})"
        return None
    if policy == "browser_or_token":
        all_branches_guarded = bool(non_opt) and all(
            per_method.get(m) in ("browser", "token", "raised") for m in non_opt
        )
        if (
            not auth_info["has_browser_nav_admission"]
            or not all_branches_guarded
            or auth_info["has_optional_try_auth"]
        ):
            return f"{route_label} (declared=browser_or_token, ast={dict(auth_info)})"
        return None
    if policy == "optional_token_redacted":
        if (
            "POST" in route_methods
            or not auth_info["has_optional_try_auth"]
            or not auth_info["rejects_query_token"]
            or auth_info["has_browser_nav_admission"]
        ):
            return f"{route_label} (declared=optional_token_redacted, ast={dict(auth_info)})"
        return None
    if policy == "get_public_post_token":
        if (
            "GET" not in route_methods
            or "POST" not in route_methods
            or per_method.get("GET") != "none"
            or per_method.get("POST") != "token"
            or auth_info["has_browser_nav_admission"]
            or auth_info["has_optional_try_auth"]
        ):
            return f"{route_label} (declared=get_public_post_token, ast={dict(auth_info)})"
        return None
    return f"{route_label} (unknown policy={policy})"


def test_controller_declarative_route_table_parity(ast_cache: AstParseCache, repo_root: Path) -> None:
    import kardenwort_controller_routes as routes
    from kardenwort_state_http import STATE_ROUTES

    exact_paths = routes.all_declared_exact_paths()
    assert len(routes.EXACT_ROUTE_TABLE) == len(routes.EXACT_ROUTES_BY_PATH), format_violation(
        rule="EXACT_ROUTE_TABLE MUST NOT contain duplicate path entries.",
        because=f"table_len={len(routes.EXACT_ROUTE_TABLE)}, unique_len={len(routes.EXACT_ROUTES_BY_PATH)}.",
        fix="Deduplicate path entries in kardenwort_controller_routes.EXACT_ROUTE_TABLE.",
    )
    handler_sigs = _controller_handler_signatures(ast_cache, repo_root)
    handler_methods = set(handler_sigs)
    missing_handlers = sorted(routes.all_declared_handler_names() - handler_methods)
    assert not missing_handlers, format_violation(
        rule="Every handler referenced by kardenwort_controller_routes MUST exist on ControllerRequestHandler.",
        because=f"Missing ControllerRequestHandler methods: {missing_handlers}.",
        fix="Implement or align each missing handler method on ControllerRequestHandler.",
    )
    bad_sigs = [
        f"{name}({', '.join(handler_sigs[name])})"
        for name in sorted(routes.all_declared_handler_names())
        if handler_sigs[name][:3] != ["self", "method", "path"]
    ]
    assert not bad_sigs, format_violation(
        rule="Every declared route handler (including _state_request) MUST accept (self, method, path, ...).",
        because=f"Misaligned handler signatures: {bad_sigs}.",
        fix="Align handler signature to (self, method, path, qs=None, match=None).",
    )
    all_specs = (*routes.EXACT_ROUTE_TABLE, *routes.PREFIX_ROUTE_TABLE, *routes.PATTERN_ROUTE_TABLE)
    bad_auth = [
        getattr(spec, "path", getattr(spec, "prefix", getattr(spec, "name", "?")))
        for spec in all_specs
        if spec.auth_policy not in routes.VALID_AUTH_POLICIES
        or ("POST" in spec.methods and spec.auth_policy == "public")
    ]
    assert not bad_auth, format_violation(
        rule="Every route MUST declare a valid auth_policy and mutating POST routes MUST NEVER be public.",
        because=f"Invalid or unsafe auth_policy on route(s): {bad_auth}.",
        fix="Assign a valid non-public auth_policy in kardenwort_controller_routes.py.",
    )
    handler_ast_map = _controller_handler_methods(ast_cache, repo_root)
    policy_drift: list[str] = []
    route_checks: list[tuple[str, str, str, tuple[str, ...]]] = [
        (
            getattr(spec, "path", getattr(spec, "prefix", getattr(spec, "name", "?"))),
            spec.handler_name,
            spec.auth_policy,
            spec.methods,
        )
        for spec in all_specs
    ]
    route_checks.append(("/ (session query)", routes.ROOT_LOOKUP_HANDLER_NAME, "browser_or_token", ("GET", "OPTIONS")))
    # Verify _authenticate_token itself defaults require_configured=True in its signature.
    auth_fn = handler_ast_map.get("_authenticate_token")
    assert auth_fn is not None, "ControllerRequestHandler._authenticate_token missing"
    kw_defaults = dict(zip(
        (arg.arg for arg in auth_fn.args.kwonlyargs),
        auth_fn.args.kw_defaults,
    ))
    req_cfg_default = kw_defaults.get("require_configured")
    assert isinstance(req_cfg_default, ast.Constant) and req_cfg_default.value is True, format_violation(
        rule="ControllerRequestHandler._authenticate_token MUST default require_configured=True.",
        because=(
            "Observed kwonly default for require_configured="
            f"{ast.dump(req_cfg_default) if req_cfg_default else None}."
        ),
        fix="Set require_configured: bool = True on ControllerRequestHandler._authenticate_token.",
    )
    for route_label, hname, policy, rmethods in route_checks:
        auth_info = _analyze_handler_auth_ast(hname, handler_ast_map, rmethods)
        mismatch = _check_route_auth_policy_matches_ast(f"{route_label}->{hname}", policy, rmethods, auth_info)
        if mismatch is not None:
            policy_drift.append(mismatch)
    assert not policy_drift, format_violation(
        rule="Every route's declared auth_policy MUST match its ControllerRequestHandler AST auth enforcement.",
        because=f"auth_policy drift detected: {policy_drift}.",
        fix="Align auth_policy in kardenwort_controller_routes.py with actual handler auth calls.",
    )
    synthetic_src = (
        "class FakeHandler:\n"
        "    def h_token_only(self, method, path, qs, match=None):\n"
        "        self._require_credential_admission(method, allow_browser_nav=False)\n"
        "    def h_opt_no_qs_guard(self, method, path, qs, match=None):\n"
        "        try:\n"
        "            self._authenticate_token(require_configured=True)\n"
        "        except StructuredError:\n"
        "            pass\n"
        "    def h_unprotected(self, method, path, qs, match=None):\n"
        "        return None\n"
        "    def h_post_only_branch(self, method, path, qs, match=None):\n"
        "        if method == 'POST':\n"
        "            self._authenticate_token(require_configured=True)\n"
        "        self._send_json(200, {'ok': True})\n"
        "    def h_early_return_bypass(self, method, path, qs, match=None):\n"
        "        if qs.get('fast'):\n"
        "            self._send_json(200, {'leak': True})\n"
        "            return\n"
        "        self._authenticate_token(require_configured=True)\n"
        "    def h_require_cfg_false(self, method, path, qs, match=None):\n"
        "        self._authenticate_token(require_configured=False)\n"
        "    def h_both_branches_auth(self, method, path, qs, match=None):\n"
        "        if method == 'POST':\n"
        "            self._authenticate_token(require_configured=True)\n"
        "        else:\n"
        "            self._authenticate_token(require_configured=True)\n"
    )
    syn_cls = ast.parse(synthetic_src).body[0]
    syn_methods = {n.name: n for n in syn_cls.body if isinstance(n, ast.FunctionDef)}
    assert _check_route_auth_policy_matches_ast(
        "/a", "browser_or_token", ("POST",), _analyze_handler_auth_ast("h_token_only", syn_methods, ("POST",))
    ) is not None
    assert _check_route_auth_policy_matches_ast(
        "/b", "token_required", ("GET",), _analyze_handler_auth_ast("h_opt_no_qs_guard", syn_methods, ("GET",))
    ) is not None
    assert _check_route_auth_policy_matches_ast(
        "/c", "token_required", ("POST",), _analyze_handler_auth_ast("h_unprotected", syn_methods, ("POST",))
    ) is not None
    assert _check_route_auth_policy_matches_ast(
        "/d", "optional_token_redacted", ("GET",), _analyze_handler_auth_ast("h_opt_no_qs_guard", syn_methods, ("GET",))
    ) is not None
    assert _check_route_auth_policy_matches_ast(
        "/e",
        "token_required",
        ("GET", "POST", "OPTIONS"),
        _analyze_handler_auth_ast("h_post_only_branch", syn_methods, ("GET", "POST", "OPTIONS")),
    ) is not None
    assert _check_route_auth_policy_matches_ast(
        "/f",
        "token_required",
        ("GET", "OPTIONS"),
        _analyze_handler_auth_ast("h_early_return_bypass", syn_methods, ("GET", "OPTIONS")),
    ) is not None
    assert _check_route_auth_policy_matches_ast(
        "/g",
        "token_required",
        ("POST", "OPTIONS"),
        _analyze_handler_auth_ast("h_require_cfg_false", syn_methods, ("POST", "OPTIONS")),
    ) is not None
    assert _check_route_auth_policy_matches_ast(
        "/h",
        "token_required",
        ("GET", "POST", "OPTIONS"),
        _analyze_handler_auth_ast("h_both_branches_auth", syn_methods, ("GET", "POST", "OPTIONS")),
    ) is None
    missing_state_routes = sorted(set(STATE_ROUTES) - exact_paths)
    assert not missing_state_routes, format_violation(
        rule="Every STATE_ROUTES entry MUST be declared in kardenwort_controller_routes.EXACT_ROUTE_TABLE.",
        because=f"Unregistered STATE_ROUTES: {missing_state_routes}.",
        fix="Add the missing state routes to kardenwort_controller_routes.EXACT_ROUTE_TABLE.",
    )
    unresolved = [
        path
        for path in sorted(exact_paths)
        if routes.allowed_methods_for_path(path) is None
        or routes.resolve_route(path, {}) is None
        or routes.auth_policy_for_path(path) not in routes.VALID_AUTH_POLICIES
    ]
    for prefix_spec in routes.PREFIX_ROUTE_TABLE:
        probe = f"{prefix_spec.prefix}sample.js"
        if routes.allowed_methods_for_path(probe) is None or routes.resolve_route(probe, {}) is None:
            unresolved.append(probe)
    for pattern_probe in (
        "/api/v1/sessions/20260101000001/worker_status",
        "/api/v1/sessions/20260101000001/tsv",
    ):
        if routes.allowed_methods_for_path(pattern_probe) is None or routes.resolve_route(pattern_probe, {}) is None:
            unresolved.append(pattern_probe)
    assert not unresolved, format_violation(
        rule="Every exact, prefix, and pattern route MUST resolve methods, auth_policy, and handler cleanly.",
        because=f"Unresolved routes: {unresolved}.",
        fix="Ensure EXACT_ROUTE_TABLE, PREFIX_ROUTE_TABLE, PATTERN_ROUTE_TABLE, and resolve_route remain consistent.",
    )
    expected_contract_routes = sorted(set(_CORE_DOCUMENTED_API_ROUTES) | set(_wiki_documented_api_routes()))
    missing_contract_routes = [
        ep for ep in expected_contract_routes if not _route_covered_by_exact_paths(ep, exact_paths)
    ]
    assert not missing_contract_routes, format_violation(
        rule="Declarative controller route table MUST cover every canonical documented HTTP API route.",
        because=f"Missing documented routes in EXACT_ROUTE_TABLE: {missing_contract_routes}.",
        fix="Register missing endpoints in kardenwort_controller_routes.EXACT_ROUTE_TABLE.",
    )


_APP_JS_STRANGLED_LINE_CEILING = 12500
_REQUIRED_APP_JS_DELEGATIONS: tuple[str, ...] = (
    "window.LemmaFormatters",
    "window.TranslationProviderSync",
    "window.SkeletonLifecycle",
    "window.DeskWatchdog",
    "window.DeskAudioResolver",
    "window.SaveHistory",
)
_GOVERNED_JS_SLICES: dict[str, tuple[str, ...]] = {
    "web/js/components/LemmaTable.js": (
        "formatProviderSkeletonLabel",
        "stripProvenancePrefix",
        "formatProvenanceTooltip",
        "formatTranslationCellTooltip",
        "toUnicodeBoldChar",
        "toUnicodeBold",
        "parseTargetTokenIndices",
        "extractComponentWords",
        "addWordsToMap",
        "isStemMatch",
        "collectSlugMatches",
        "isSlugComponent",
        "collectComponentTargetWords",
        "collectInflectedTargetWords",
        "splitSentenceTokens",
        "isWordToken",
        "shouldBoldToken",
        "boldSentenceTokens",
        "formatInflectedTooltip",
        "readBootGrammarConfig",
        "getGrammarConfig",
        "grammarArray",
        "normalizeGenderCode",
        "hasLeadingGermanArticle",
        "trimPosPart",
        "isNonNounOnlyPos",
        "isGermanPronounOrLower",
        "resolveTooltipLang",
        "formatGermanLemmaTooltip",
        "formatLemmaTooltip",
        "lookupPosFullName",
        "formatPosPart",
        "formatPosTooltip",
        "endsWithAny",
        "mascSuffixMinLen",
        "femSuffixMinLen",
        "neutSuffixMinLen",
        "matchMascSuffix",
        "matchesFemInSuffix",
        "matchFemSuffix",
        "matchNeutSuffix",
        "detectGermanGenderSuffix",
        "isAiProvenance",
        "lookupGenderFullName",
        "formatGenderTooltip",
        "formatPrefixedClassification",
        "formatRoleClassification",
        "formatClassificationTooltip",
        "normalizeExistingGenderBadge",
        "formatGenderBadge",
    ),
    "web/js/components/TranslationView.js": (
        "readDomProvider",
        "getTextBaseProvider",
        "getLemmaBaseProvider",
        "normalizeProviderName",
        "capitalizeProviderName",
        "parseProviderTaskFlags",
        "syncProviderState",
        "rewriteSkeletonSpanTag",
        "rewriteSkeletonMarkup",
        "applySkeletonLabelToNode",
        "syncTextContainerSkeletons",
        "getWorkspaceCards",
        "syncCardTextSkeletons",
        "syncLemmaTableSkeletons",
        "syncCardWordSkeleton",
        "syncCardWordSkeletons",
        "updateActiveProvider",
    ),
    "web/js/translation-validation.js": (
        "cellHasProvenance",
        "hasPendingAttr",
        "cellHasPendingSkeleton",
        "isUnfinishedTranslationText",
        "parseAudioBoolFlag",
        "readBootUiScope",
        "readAudioRmbScopes",
        "readRawAudioRmbPlay",
        "readRawAudioRmbSource",
        "resolveAudioRmbConfig",
        "hasOwn",
        "hasNonEmptyId",
        "positiveSentenceKey",
        "indexAppRowCoords",
        "indexAppRowProvenance",
        "getAppStateRows",
        "indexAppRowEntry",
        "buildAppRowsCoordIndex",
        "lookupCompositeProvenance",
        "hasSingleCoordProv",
        "hasNoCoordProv",
        "findSentencedProvenanceFallback",
        "hasTokenOrder",
        "findRowProvenanceFallback",
        "sameNormLemma",
        "candidateRowIdMatches",
        "candidateLemmaCompatible",
        "matchSingleCoordCandidate",
        "matchMultiCoordByLemma",
        "findDirectSentencedRow",
        "lookupCompositeRow",
        "resolveSentencedCardAppRow",
        "isSentenceMismatch",
        "resolveFallbackCardAppRow",
        "resolveCardAppRow",
        "isStatusFinishedObj",
        "isAppStateFinished",
        "isAppStateFailed",
        "tdHasStoredFailure",
        "countDomTranslationFailures",
        "resolveActiveTabSeqFromDom",
        "resolveActiveTabSeqFromTabs",
        "resolveActiveTabSeq",
        "hasSkeletonMarkup",
        "hasWordPendingFlag",
        "isCardWordPending",
        "isCardTextStillPending",
        "countInactiveCardPending",
        "countActiveCardPending",
        "translationContainerHasSkel",
        "inspectTranslationContainerPending",
        "countCardListPending",
        "countPendingSkeletons",
        "wordHasAnySkeleton",
        "clearWordPendingFlags",
        "resolveAppRowTrans",
        "resolveAppRowMorph",
        "applyDefinedField",
        "applyAppRowMetaToWord",
        "applyAppRowTransToWord",
        "applyAppRowTextFieldsToWord",
        "applyAppRowMorphToWord",
        "normalizeCardWordSkeleton",
        "normalizeCardModelSkeletons",
        "rebindWorkspaceTabsAfterNormalize",
        "normalizeCardSkeletons",
        "parsePositiveSecondsMs",
        "extractTimeoutMsFromObject",
        "throwMalformedBootstrapJson",
        "parseBootstrapJson",
        "readBootstrapDomTimeoutMs",
        "readBootstrapTimeoutMs",
        "isTableCellOrScrollWrapper",
        "clearEmptyCellSkeletonMeta",
        "isSkeletonPlaceholderNode",
        "removeSkeletonClassesAndAttrs",
        "hasSkeletonClass",
        "stripSingleNestedSkeletonNode",
        "stripNestedSkeletonNodes",
        "stripTextContainerSkeleton",
        "resolveTableCellTarget",
        "resolveScrollTarget",
        "stripTableCellSkeleton",
        "stripLeafSkeletonNode",
        "stripSkeletonPlaceholderNode",
    ),
    "web/js/services/sse.js": (
        "isHttpLocation",
        "readBootstrapRoot",
        "readBootstrapSession",
        "normalizeExplicitHttpBase",
        "resolveConfiguredServerUrl",
        "normalizeServerBase",
        "isHttpOriginOrConfiguredBase",
        "isWatchdogWebMode",
        "readDomZid",
        "readQueryZid",
        "readBodyZid",
        "resolveWatchdogZid",
        "isWatchdogCurrentlyActive",
        "clearWatchdogHandles",
        "isOfflineNavigator",
        "isWatchdogTranslatingStage",
        "isWatchdogDataBusy",
        "isWatchdogDataFinished",
        "hasWatchdogUpdatePayload",
        "readStatusProviderPair",
        "applyGeneralWatchdogProvider",
        "applyWatchdogStatusProviders",
        "attachWatchdogVisibilityListener",
        "onWatchdogOnline",
        "onWatchdogFocusTick",
        "attachWatchdogNetworkListeners",
        "createWatchdogState",
        "isCurrentRun",
        "isRunInactive",
        "isPollStale",
        "parseStatusPollResponse",
        "getActiveElapsedMs",
        "stopPolling",
        "stopWatchdogTimers",
        "completeWatchdog",
        "enterHeartbeatFallback",
        "onBudgetExpired",
        "pauseWatchdogTimer",
        "resumeWatchdogTimer",
        "stripDomAndCardSkeletons",
        "applyProbePayload",
        "probePostTimeoutStatus",
        "executeCleanSkeletonStrip",
        "extendBusyBudget",
        "unwrapStatusData",
        "canExtendBusyBudget",
        "dispatchWatchdogUpdate",
        "handleCleanupStatusData",
        "handleCleanupError",
        "parseStatusCleanupResponse",
        "cleanupOrphanSkeletons",
        "shouldSkipPoll",
        "handlePollBudgetChecks",
        "restoreActivePollingIfBusy",
        "handlePollStatusData",
        "handlePollError",
        "pollSessionStatus",
        "startWatchdogPolling",
        "onVisibilityChange",
        "connectSse",
        "isRelevantWatchdogEvent",
        "onWatchdogStreamEvent",
        "bindWatchdogGlobals",
        "initWatchdog",
        "stopWatchdog",
        "handleWatchdogPageHide",
        "handleWatchdogPageShow",
    ),
    "web/js/features/audio.js": (
        "isPendingTransCell",
        "requireUnfinishedValidator",
        "isTransColCell",
        "findRowTransCell",
        "getRowTranslationToPlay",
        "readBootUiConfig",
        "toAudioFlagBool",
        "effectiveRmbSource",
        "isRmbPlayEnabled",
        "cellTrimmedText",
        "readRowLemmaAndInflected",
        "getRowWordsToPlay",
        "resolveRowRmbAudio",
        "splitNonEmptyCommaParts",
        "getCleanConstituentInflection",
        "getExpandedConstituentInflection",
        "hasDelimitedCompoundChars",
        "isExactSpanRowMatch",
        "isStemSpanRowMatch",
        "evaluateSpanRowCandidate",
        "findBestSpanRowMatch",
        "isCompoundMismatch",
        "resolveInflectionFromRow",
        "resolveLemmaFromRow",
        "readSpanTextInfo",
        "getSpanSpecificSpokenWord",
        "pushDistinctSpoken",
        "pickRowSpokenTerm",
        "collectRowsSpokenTerms",
        "collectDirectMatchRows",
        "matchesExactCaseRow",
        "narrowExactCaseRows",
        "resolveDirectInflectionTerm",
        "resolveDirectMatchTerms",
        "resolveUnmatchedTokenWords",
        "hasTokenRows",
        "collectSingleTokenWords",
        "getSingleTokenWordsToPlay",
        "getCompoundWordsToPlay",
    ),
    "web/js/app.js": (
        "requireLemmaFormatters",
        "requireTranslationProviderSync",
        "requireSkeletonLifecycle",
        "buildAppRowsCoordIndex",
        "findRowProvenanceFallback",
        "countPendingSkeletons",
        "normalizeCardSkeletons",
        "readBootstrapTimeoutMs",
        "stripSkeletonPlaceholderNode",
        "initWatchdog",
        "requireAudioResolver",
        "isTranslationColumnCell",
        "bootstrapUiConfig",
        "isAudioRmbEnabled",
        "resolveTableRowRmbAudio",
        "getTableRowWordsToPlay",
        "getSingleTokenWordsToPlay",
    ),
    "assets/admin.js": (
        "invalidateAdminBatchModals",
        "_closeAdminBatchConfirmModal",
        "_closeAdminBatchAssignModal",
        "applyAdminSelectionFence",
        "_hideAdminElementById",
        "_resetAdminMasterCheckbox",
        "_disableAdminPaginationButtons",
        "_applyAdminUnreadyFence",
        "beginAdminExplorerTransition",
        "freezeAdminBatchAction",
        "_resolveAdminBatchTargetIds",
        "isAdminBatchActionValid",
        "isAdminExplorerReady",
        "buildAdminBatchPayloadFromFrozen",
        "buildAdminBatchHeaders",
        "renderAdminSessionsErrorState",
        "_filterNonEmptyStrings",
        "_formatAmbiguousLegacyHeaders",
        "_isExactTransferQuality",
        "formatTsvImportDiagnostics",
        "setTsvInspectorCopyReady",
    ),
    "web/js/features/selection-membership.js": (
        "selMemNfcString",
        "selMemVerbatimLemmaKey",
        "selMemNormalizeLemmaKey",
        "selMemIsMissing",
        "selMemCoordKey",
        "selMemBaseCoordFromKey",
        "selMemQualifiedKey",
        "selMemExplicitTargetLemma",
        "selMemMatchTargetItem",
        "selMemFindTargetLemmaForCoord",
        "selMemResolveWordLemmaKey",
        "selMemEntryBaseCoord",
        "selMemCountSharedBuckets",
        "selMemKeySuffix",
        "selMemExtractQualifier",
        "selMemResolveMembershipKey",
        "selMemIsOccEntrySelected",
        "selMemIsOvEntrySelected",
        "selMemNormalizeOccSection",
        "selMemNormalizeOvSection",
        "selMemProjectFlatOverview",
        "selMemNormalizeSharedMembership",
        "selMemDeleteBareAndChildren",
        "selMemApplyOverlayEntry",
        "selMemMergeOverlaySection",
        "selMemIsSelectedInMap",
        "selMemHasOverlayForKeys",
        "selMemValidateHydrationSingleTarget",
        "selMemValidateHydrationTargets",
        "selMemSingleTargetLemma",
        "selMemEventTargetLemma",
        "selMemTagLemmaMatches",
        "selMemHasNonEmptyField",
        "selMemMatchesRowId",
        "selMemMatchesOverviewTokenOnly",
        "selMemMatchesOverviewTagCoord",
        "selMemChildSentMatches",
        "selMemMatchesChildTagCoord",
        "selMemMatchTagEventItem",
        "selMemHasExplicitTagTargetLemma",
        "selMemIsAmbiguousTagMatch",
    ),
    "web/js/features/save-history-deletions.js": (
        "saveHistDelPlainObject",
        "saveHistDelOptString",
        "saveHistDelSqliteCoordsMatch",
        "saveHistDelValidSqliteRecord",
        "saveHistDelValidTsvRecord",
        "saveHistDelRestoreRecMatches",
        "saveHistDelRestoreArrayValid",
        "saveHistDelItemCoordsMatch",
        "saveHistDelItemHeaderMatches",
        "saveHistDelIsLegacyEcho",
        "saveHistDelItemMatches",
        "saveHistDelIndexReturned",
        "saveHistDelFindMatch",
        "saveHistDelMatchPairs",
        "saveHistDelCloneRecord",
        "saveHistDelAttachPair",
        "saveHistDelBindResults",
        "saveHistDelDeltaOcc",
        "saveHistDelCollectRestoring",
        "saveHistDelIsDeferred",
        "saveHistDelOrderBatch",
        "saveHistDelPlanSaveBatch",
    ),
    "web/js/features/save-history.js": (
        "saveHistRequireDeletions",
        "saveHistNormalizeLemma",
        "saveHistIsLemmaColumn",
        "saveHistDeltaKey",
        "saveHistOccIdentity",
        "saveHistDeleteActionItems",
        "saveHistActionItems",
        "saveHistRecordIntent",
        "saveHistPendingDeltas",
        "saveHistExtractRenames",
        "saveHistIndexSubmitted",
        "saveHistCollectOccupiedOccs",
        "saveHistValidateRenameTargets",
        "saveHistBuildNextAcknowledged",
        "saveHistRetargetDeleteAction",
        "saveHistRetargetAction",
        "saveHistApplyAcknowledgement",
        "saveHistHasPendingEdit",
        "saveHistPlanSaveBatch",
    ),
    "web/js/features/update.js": (
        "activeFlooredRequest",
        "advanceMinRevision",
        "allRequestedAffirmativelyCovered",
        "applyCommittedAfter",
        "applyRefreshResponse",
        "applyView",
        "assertBucketUnionMatches",
        "classifyCommittedPhase",
        "classifyReadErrorSettlement",
        "coverageOriginValid",
        "coverageRevisionValid",
        "failurePrefix",
        "finishRefresh",
        "gateRefreshProjection",
        "hasLemmaState",
        "hasUnknownTextBucket",
        "isRefreshStale",
        "isRetryableStaleRead",
        "invalidResolution",
        "isPlainObject",
        "lemmaAffirmativelyComplete",
        "lemmaResolutionUncertain",
        "optionalRevision",
        "read",
        "readCommittedAfter",
        "resolveMinRevision",
        "safeApplyAfter",
        "sameCoordLemmaCount",
        "seedInitialMinRevision",
        "sentenceAffirmativelyComplete",
        "sortedUniqueNumbers",
        "textResolutionUncertain",
        "validIndexList",
        "validOptionalLemma",
        "validateBucketEntries",
        "validateBucketEntry",
        "validateBuckets",
        "validateCoverage",
        "validateCoverageArrays",
        "validateCoverageHeader",
        "validateCoverageLemma",
        "validateCoverageSentence",
        "validateLemmaItem",
        "validateResolutionInputs",
        "validateTextEvidence",
        "validateTextIndicesForState",
        "validateWorkEvidence",
    ),
    "web/js/features/export.js": (
        "unwrap",
        "effects",
        "safeExportBaseName",
        "artifactLabel",
        "formatOneExportComponent",
        "formatExportComponentList",
        "partialPairOutcome",
        "partialSelectionText",
        "savedArtifactPrefix",
        "partialProofFailedText",
        "partialNotRequestedText",
        "partial",
        "classify",
        "rejected",
        "feedbackKind",
        "relocationNote",
        "acknowledgedSuffix",
        "acknowledged",
        "busy",
        "risky",
        "transition",
        "active",
        "publish",
        "blocked",
        "repeat",
        "finish",
        "diagnostic",
        "send",
        "begin",
        "prepare",
        "submit",
        "resend",
        "dismiss",
    ),
    "web/dict/article.js": (
        "resolveArticleExportDetails",
        "extractArticleExportEffects",
        "readArticleEffectField",
        "formatArticleComponentOutcome",
        "formatArticlePreparedTag",
        "isArticleProofFailure",
        "formatArticleProofFailed",
        "formatArticleNotRequested",
        "formatArticlePreparedEffect",
        "formatArticleExportEffects",
    ),
}


_NODE_JS_CC_SCRIPT = r"""
const fs = require('fs');
const payload = JSON.parse(fs.readFileSync(0, 'utf8'));
const REGEX_PREV = new Set([
  '(', '[', '{', ',', ';', ':', '=', '!', '?', '&', '|', '^', '~',
  '+', '-', '*', '%', '<', '>', '=>', '&&', '||', '??',
  'return', 'case', 'throw', 'in', 'of', 'typeof', 'void', 'delete',
  'new', 'else', 'do', 'yield', 'await'
]);
const DECISION_WORDS = new Set(['if', 'for', 'while', 'case', 'catch']);
const DECISION_OPS = new Set(['&&', '||', '??', '?']);

function tokenize(src) {
  const tokens = [];
  const n = src.length;
  let i = 0;
  let prevSig = null;
  const tplStack = [];

  function pushTok(type, value, start, end) {
    tokens.push({ type, value, start, end });
    prevSig = value;
  }

  function scanTemplate(startIdx) {
    let j = startIdx;
    while (j < n) {
      const c = src[j];
      if (c === '\\') { j += 2; continue; }
      if (c === '`') { return j + 1; }
      if (c === '$' && src[j + 1] === '{') {
        tplStack.push(0);
        return j + 2;
      }
      j += 1;
    }
    return j;
  }

  while (i < n) {
    const ch = src[i];
    const next = src[i + 1] || '';
    if (/\s/.test(ch)) { i += 1; continue; }
    if (ch === '/' && next === '/') {
      i += 2;
      while (i < n && src[i] !== '\n') i += 1;
      continue;
    }
    if (ch === '/' && next === '*') {
      i += 2;
      while (i < n && !(src[i] === '*' && src[i + 1] === '/')) i += 1;
      i += 2;
      continue;
    }
    if (ch === '\'' || ch === '"') {
      const start = i;
      const q = ch;
      i += 1;
      while (i < n) {
        if (src[i] === '\\') { i += 2; continue; }
        if (src[i] === q) { i += 1; break; }
        i += 1;
      }
      pushTok('str', '""', start, i);
      continue;
    }
    if (ch === '`') {
      const start = i;
      i = scanTemplate(i + 1);
      pushTok('tpl', '``', start, i);
      continue;
    }
    if (ch === '/' && (prevSig === null || REGEX_PREV.has(prevSig))) {
      const start = i;
      i += 1;
      let inClass = false;
      while (i < n) {
        if (src[i] === '\\') { i += 2; continue; }
        if (src[i] === '[') inClass = true;
        else if (src[i] === ']') inClass = false;
        else if (src[i] === '/' && !inClass) { i += 1; break; }
        else if (src[i] === '\n') break;
        i += 1;
      }
      while (i < n && /[a-z]/i.test(src[i])) i += 1;
      pushTok('regex', '//', start, i);
      continue;
    }
    if (/[A-Za-z_$]/.test(ch)) {
      const start = i;
      i += 1;
      while (i < n && /[A-Za-z0-9_$]/.test(src[i])) i += 1;
      pushTok('id', src.slice(start, i), start, i);
      continue;
    }
    if (/[0-9]/.test(ch)) {
      const start = i;
      i += 1;
      while (i < n && /[0-9a-fA-FxXoObBn._]/.test(src[i])) i += 1;
      pushTok('num', '0', start, i);
      continue;
    }
    const two = ch + next;
    if (two === '&&' || two === '||' || two === '??' || two === '?.' || two === '=>') {
      pushTok('op', two, i, i + 2);
      i += 2;
      continue;
    }
    if (ch === '{' && tplStack.length > 0) {
      tplStack[tplStack.length - 1] += 1;
      pushTok('punc', '{', i, i + 1);
      i += 1;
      continue;
    }
    if (ch === '}' && tplStack.length > 0) {
      if (tplStack[tplStack.length - 1] === 0) {
        tplStack.pop();
        i = scanTemplate(i + 1);
        continue;
      }
      tplStack[tplStack.length - 1] -= 1;
      pushTok('punc', '}', i, i + 1);
      i += 1;
      continue;
    }
    pushTok('punc', ch, i, i + 1);
    i += 1;
  }
  return tokens;
}

function analyzeSource(src, wantedNames, includeSource) {
  const wanted = new Set(wantedNames);
  const tokens = tokenize(src);
  const found = {};
  for (let i = 0; i < tokens.length; i++) {
    const t = tokens[i];
    if (t.type !== 'id' || t.value !== 'function') continue;
    const nameTok = tokens[i + 1];
    if (!nameTok || nameTok.type !== 'id' || !wanted.has(nameTok.value)) continue;
    if (found[nameTok.value]) continue;
    let j = i + 2;
    if (!tokens[j] || tokens[j].value !== '(') continue;
    let pDepth = 0;
    while (j < tokens.length) {
      if (tokens[j].value === '(') pDepth += 1;
      else if (tokens[j].value === ')') { pDepth -= 1; if (pDepth === 0) { j += 1; break; } }
      j += 1;
    }
    if (!tokens[j] || tokens[j].value !== '{') continue;
    const bodyStart = tokens[j].start;
    let bDepth = 0;
    let cc = 1;
    let bodyEnd = src.length;
    while (j < tokens.length) {
      const cur = tokens[j];
      if (cur.value === '{') bDepth += 1;
      else if (cur.value === '}') {
        bDepth -= 1;
        if (bDepth === 0) { bodyEnd = cur.end; break; }
      } else if (cur.type === 'id' && DECISION_WORDS.has(cur.value)) {
        cc += 1;
      } else if (DECISION_OPS.has(cur.value)) {
        cc += 1;
      }
      j += 1;
    }
    const entry = { cc };
    if (includeSource) entry.source = src.slice(t.start, bodyEnd);
    found[nameTok.value] = entry;
  }
  return found;
}

const out = {};
for (const item of payload.files) {
  const src = item.source !== undefined ? item.source : fs.readFileSync(item.path, 'utf8');
  out[item.rel] = { functions: analyzeSource(src, item.names, !!payload.include_source) };
}
process.stdout.write(JSON.stringify(out));
"""


def _run_node_js_analyzer(files: list[dict[str, object]], *, include_source: bool = False) -> dict[str, dict]:
    proc = subprocess.run(
        ["node", "-e", _NODE_JS_CC_SCRIPT],
        input=json.dumps({"files": files, "include_source": include_source}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=True,
    )
    return json.loads(proc.stdout)


def test_extracted_frontend_slices_enforce_cc_ceiling_and_exports(repo_root: Path) -> None:
    specs = [
        {"path": str(repo_root / rel_path), "rel": rel_path, "names": list(names)}
        for rel_path, names in _GOVERNED_JS_SLICES.items()
    ]
    analyzed = _run_node_js_analyzer(specs)
    missing: list[str] = []
    over_ceiling: list[str] = []
    for rel_path, names in _GOVERNED_JS_SLICES.items():
        funcs = analyzed.get(rel_path, {}).get("functions", {})
        for name in names:
            info = funcs.get(name)
            if info is None:
                missing.append(f"{rel_path}:{name}")
                continue
            complexity = int(info["cc"])
            if complexity > 7:
                over_ceiling.append(f"{rel_path}:{name}(CC={complexity})")
    assert not missing and not over_ceiling, format_violation(
        rule="All Step 7/7 extracted frontend JS slices and app.js delegators MUST stay at CC <= 7 (Node lexer).",
        because=f"missing={missing}, over_ceiling={over_ceiling}.",
        fix="Decompose any extracted JS helper exceeding CC=7 into cohesive pure sub-functions.",
    )
    app_js = (repo_root / "web" / "js" / "app.js").read_text(encoding="utf-8")
    app_lines = len(app_js.splitlines())
    missing_delegations = [sym for sym in _REQUIRED_APP_JS_DELEGATIONS if sym not in app_js]
    assert app_lines < _APP_JS_STRANGLED_LINE_CEILING and not missing_delegations, format_violation(
        rule=(
            "web/js/app.js MUST stay strangled below 12,500 lines and delegate to all "
            "extracted frontend modular slices."
        ),
        because=f"app_js_lines={app_lines}, missing_delegations={missing_delegations}.",
        fix="Keep extracted helpers inside registered web/js modules instead of duplicating them in app.js.",
    )


def test_node_js_lexer_ignores_literals_and_catches_real_cc_exceedance() -> None:
    sample_js = (
        "function cleanFn(x) {\n"
        "  const s = 'if (a && b || c ? d : e) { }';\n"
        "  const t = `if (x && y) { ${x?.prop ?? 1} }`;\n"
        "  const r = /if|for|&&|\\?/g;\n"
        "  // if (a) { while (b) {} }\n"
        "  /* case 1: catch (e) {} */\n"
        "  if (x) { return s + t + r; }\n"
        "  return '';\n"
        "}\n"
        "function overLimit(a, b, c, d, e, f, g) {\n"
        "  if (a && b || c) { if (d) { while (e) { for (let i = 0; i < 1; i++) { return f ? g : 0; } } } }\n"
        "  return 1;\n"
        "}\n"
    )
    analyzed = _run_node_js_analyzer(
        [{"rel": "probe.js", "source": sample_js, "names": ["cleanFn", "overLimit"]}],
        include_source=True,
    )
    funcs = analyzed["probe.js"]["functions"]
    assert funcs["cleanFn"]["cc"] == 3 and "return ''" in funcs["cleanFn"]["source"]
    assert funcs["overLimit"]["cc"] == 8


def test_monolith_asts_are_parsed_at_most_once_per_session(ast_cache: AstParseCache, repo_root: Path) -> None:
    desk_path = repo_root / "kardenwort_desk.py"
    ctrl_path = repo_root / "kardenwort_controller.py"
    desk_tree = ast_cache.parse(desk_path)
    ctrl_tree = ast_cache.parse(ctrl_path)
    assert ast_cache.parse(desk_path) is desk_tree
    assert ast_cache.parse(ctrl_path) is ctrl_tree
    desk_parses = ast_cache.parse_count(desk_path)
    ctrl_parses = ast_cache.parse_count(ctrl_path)
    assert desk_parses == 1 and ctrl_parses == 1, format_violation(
        rule="Large monolith files MUST be parsed into AST at most once per static pytest session.",
        because=f"kardenwort_desk.py parses={desk_parses}, kardenwort_controller.py parses={ctrl_parses}.",
        fix="Route all static AST checks through the session-scoped ast_cache fixture in tests/static/conftest.py.",
    )


def _is_broad_exception_handler(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return True
    if isinstance(handler.type, ast.Name) and handler.type.id in ("Exception", "BaseException"):
        return True
    if isinstance(handler.type, ast.Tuple):
        return any(
            isinstance(elt, ast.Name) and elt.id in ("Exception", "BaseException")
            for elt in handler.type.elts
        )
    return False


def _is_silent_handler_body(body: Sequence[ast.stmt]) -> bool:
    if len(body) != 1:
        return False
    stmt = body[0]
    if isinstance(stmt, (ast.Pass, ast.Continue)):
        return True
    return isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and stmt.value.value is Ellipsis


def test_zero_broad_silent_python_exception_handlers(ast_cache: AstParseCache, repo_root: Path) -> None:
    """Step 7.14 Task 5.4: Production Python modules, trace analysis, and gate scripts forbid broad silent handlers."""
    targets = sorted(repo_root.glob("kardenwort_*.py")) + [
        repo_root / "profiling" / "analyze_traces.py",
        repo_root / "profiling" / "run_goldens.py",
        repo_root / "scripts" / "benchmark_release_interactions.py",
        repo_root / "scripts" / "run_quality_gate.py",
    ]
    violations: list[str] = []
    for path in targets:
        if not path.is_file():
            continue
        tree = ast_cache.parse(path)
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and _is_broad_exception_handler(node):
                if _is_silent_handler_body(node.body):
                    violations.append(f"{path.relative_to(repo_root).as_posix()}:{node.lineno}")
    assert not violations, format_violation(
        rule="Production Desk/controller/trace/gate Python files MUST NOT use broad silent exception handlers.",
        because=f"Found broad silent except handler(s): {violations}.",
        fix="Catch the narrow expected exception type(s) and emit observable logging or preserve the primary error.",
    )


CRITICAL_PATH_NO_SENTINEL_HANDLERS: dict[str, frozenset[str]] = {
    "kardenwort_controller.py": frozenset({
        "restored_occurrence_metadata",
        "recovery_update_rows",
        "committed_recovery_snapshot",
        "_load_controller_mapping",
        "_read_work_source",
        "_attach_work_evidence",
        "read_unresolved_work",
        "_read_progressive_sqlite_sentences",
        "_enrichment_role_columns",
        "_serialize_session_download_tsv",
        "_parse_import_tsv_request",
        "_insert_imported_bundle",
    }),
    "kardenwort_db.py": frozenset({
        "_parse_outer_extra_fields",
        "_parse_nested_extra_value",
        "parse_extra_fields_strict",
        "_deserialize_extra_fields",
        "_serialize_extra_fields",
        "save_session_bundle",
        "search_sessions",
        "link_sessions_batch",
        "soft_delete_sessions_batch_returning",
        "_kw_contains_ci",
        "_load_active_project_subtree",
        "_collect_project_node_snapshot",
        "compute_project_synthesis_inputs_fingerprint",
        "_sentence_upsert_tuples",
        "_strict_bundle_selected",
        "_strict_bundle_leitner_box",
        "_apply_plan_session_sql",
        "_apply_plan_sparse_children_sql",
        "_apply_plan_replace_children_sql",
        "_apply_plan_overview_sql",
        "_apply_persistence_plan_sql",
        "_resolve_create_project_slug",
        "_validate_project_update_slug",
    }),
    "kardenwort_desk.py": frozenset({
        "load_anki_mapping",
        "_load_optional_anki_mapping",
        "_extract_tsv_rows_bundle_parts_with_meta",
        "parse_tsv_to_bundle",
        "migrate_tsvs_to_db",
        "save_session",
        "restore_session",
        "reword_occurrence_fields",
        "reword_query_occurrences",
        "commit_reword_sqlite",
        "persist_retext",
    }),
}

_EXPLICIT_ERROR_CALL_NAMES = frozenset({
    "sentence_stage_error",
    "combine_worker_errors",
    "StructuredError",
    "QueryExecutionError",
    "AdminContractError",
    "BundleContractError",
    "TsvContractError",
})
_DEFAULT_ZERO_ARG_CONSTRUCTORS = frozenset({"dict", "list", "set", "tuple", "str", "int"})


def _is_default_sentinel_expr(expr: ast.expr | None) -> bool:
    if expr is None:
        return True
    if isinstance(expr, ast.Constant) and expr.value in (None, False, 0, "", b""):
        return True
    if isinstance(expr, ast.Dict):
        return len(expr.keys) == 0
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return len(expr.elts) == 0
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
        return (
            expr.func.id in _DEFAULT_ZERO_ARG_CONSTRUCTORS
            and not expr.args
            and not expr.keywords
        )
    return False


def _handler_propagates_explicit_error(handler: ast.ExceptHandler) -> bool:
    direct, attrs = _collect_call_names(handler)
    if (direct | attrs) & _EXPLICIT_ERROR_CALL_NAMES:
        return True
    return any(isinstance(node, ast.Raise) for stmt in handler.body for node in ast.walk(stmt))


def _find_default_or_sentinel_stmt(stmts: Sequence[ast.stmt]) -> str | None:
    for stmt in stmts:
        if isinstance(stmt, ast.Return) and _is_default_sentinel_expr(stmt.value):
            return f"return {ast.unparse(stmt.value) if stmt.value is not None else 'None'}"
        if isinstance(stmt, ast.Assign) and _is_default_sentinel_expr(stmt.value):
            return f"{ast.unparse(stmt.targets[0])} = {ast.unparse(stmt.value)}"
        if isinstance(stmt, ast.AnnAssign) and stmt.value is not None and _is_default_sentinel_expr(stmt.value):
            return f"{ast.unparse(stmt.target)} = {ast.unparse(stmt.value)}"
        if isinstance(stmt, ast.If):
            hit = _find_default_or_sentinel_stmt(stmt.body) or _find_default_or_sentinel_stmt(stmt.orelse)
            if hit:
                return hit
    return None


def _handler_hides_error_with_default_or_sentinel(handler: ast.ExceptHandler) -> str | None:
    if not _is_broad_exception_handler(handler):
        return None
    if _handler_propagates_explicit_error(handler):
        return None
    return _find_default_or_sentinel_stmt(handler.body)


def _scan_tree_for_sentinel_handlers(tree: ast.AST, label: str, target_funcs: frozenset[str] | None) -> list[str]:
    hits: list[str] = []
    if target_funcs is None:
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler):
                reason = _handler_hides_error_with_default_or_sentinel(node)
                if reason:
                    hits.append(f"{label}:{node.lineno} ({reason})")
        return hits
    for func in _module_functions(tree):
        if func.name not in target_funcs:
            continue
        for node in ast.walk(func):
            if isinstance(node, ast.ExceptHandler):
                reason = _handler_hides_error_with_default_or_sentinel(node)
                if reason:
                    hits.append(f"{label}:{node.lineno} in {func.name} ({reason})")
    return hits


def _scan_sanitize_extra_fields_usage(ast_cache: AstParseCache, repo_root: Path) -> list[str]:
    hits: list[str] = []
    for path in sorted(repo_root.glob("kardenwort_*.py")):
        if path.name == "kardenwort_db.py":
            continue
        tree = ast_cache.parse(path)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and any(a.name == "sanitize_extra_fields" for a in node.names):
                hits.append(f"{path.name}:{node.lineno} imports sanitize_extra_fields")
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id == "sanitize_extra_fields":
                    hits.append(f"{path.name}:{node.lineno} calls sanitize_extra_fields")
                elif isinstance(node.func, ast.Attribute) and node.func.attr == "sanitize_extra_fields":
                    hits.append(f"{path.name}:{node.lineno} calls .sanitize_extra_fields")
    return hits


def test_critical_paths_forbid_broad_default_or_sentinel_handlers(
    ast_cache: AstParseCache,
    repo_root: Path,
) -> None:
    """Task 6.1: Critical paths and pure cores forbid broad default/sentinel handlers and lossy extra_fields."""
    # Negative fixtures: scanner MUST reject broad handlers substituting defaults/sentinels.
    neg_cases = (
        ("return_empty_dict", "def f():\n    try:\n        x()\n    except Exception:\n        return {}\n"),
        ("return_empty_list", "def f():\n    try:\n        x()\n    except Exception:\n        return []\n"),
        ("bare_assign_list", "def f():\n    try:\n        x()\n    except:\n        rows = []\n"),
        ("base_assign_none", "def f():\n    try:\n        x()\n    except BaseException:\n        data = None\n"),
        (
            "logged_return_dict",
            "def f():\n    try:\n        x()\n    except Exception as exc:\n"
            "        logger.warning('%s', exc)\n        return {}\n",
        ),
    )
    for case_name, snippet in neg_cases:
        found = _scan_tree_for_sentinel_handlers(ast.parse(snippet, filename=case_name), case_name, None)
        assert found, f"Sentinel-handler scanner missed negative fixture {case_name!r}"

    # Positive controls: documented recovery carrying an explicit error or narrow/re-raise MUST pass.
    pos_cases = (
        (
            "explicit_error_tuple",
            "def f():\n    try:\n        x()\n    except Exception as exc:\n"
            "        return None, sentence_stage_error(exc, provider='storage', code='QUERY_FAILED')\n",
        ),
        (
            "narrow_raise_domain",
            "def f():\n    try:\n        x()\n    except ValueError as exc:\n"
            "        raise QueryExecutionError('INVALID_STATE', str(exc)) from None\n",
        ),
        ("narrow_reraise", "def f():\n    try:\n        x()\n    except (ValueError, TypeError):\n        raise\n"),
    )
    for case_name, snippet in pos_cases:
        found = _scan_tree_for_sentinel_handlers(ast.parse(snippet, filename=case_name), case_name, None)
        assert not found, f"Sentinel-handler scanner wrongly flagged positive control {case_name!r}: {found}"

    violations: list[str] = []
    missing_funcs: list[str] = []
    for filename, target_funcs in CRITICAL_PATH_NO_SENTINEL_HANDLERS.items():
        tree = ast_cache.parse(repo_root / filename)
        present = {func.name for func in _module_functions(tree)}
        missing_funcs.extend(f"{filename}:{name}" for name in sorted(target_funcs - present))
        violations.extend(_scan_tree_for_sentinel_handlers(tree, filename, target_funcs))
    for mod_name in (*PURE_DOMAIN_MODULES, *EXTRACTED_PURE_BOUNDARY_MODULES):
        mod_path = repo_root / f"{mod_name}.py"
        violations.extend(_scan_tree_for_sentinel_handlers(ast_cache.parse(mod_path), mod_path.name, None))
    violations.extend(_scan_sanitize_extra_fields_usage(ast_cache, repo_root))

    assert not missing_funcs and not violations, format_violation(
        rule=(
            "Critical paths and pure cores MUST NOT hide failures with broad default/sentinel "
            "handlers or call lossy sanitize_extra_fields."
        ),
        because=f"missing={missing_funcs}, violations={violations}.",
        fix="Propagate explicit domain errors or use parse_extra_fields_strict with record labels.",
    )


_POSITIONAL_DOM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("tds_or_cells_index", re.compile(r"\b(?:tds|cells)\s*\[\s*\d+\s*\]")),
    ("member_cells_index", re.compile(r"\.cells\s*\[\s*\d+\s*\]")),
    ("row_children_index", re.compile(r"\b(?:row|tr)\.children\s*\[\s*\d+\s*\]")),
    ("query_all_td_index", re.compile(r"""querySelectorAll\s*\(\s*['"]td['"]\s*\)\s*\[\s*\d+\s*\]""")),
)


def _scan_js_for_positional_dom_indexing(source: str, rel_path: str) -> list[str]:
    stripped = _strip_js_comments(source)
    hits: list[str] = []
    for line_no, line in enumerate(stripped.splitlines(), start=1):
        for label, pattern in _POSITIONAL_DOM_PATTERNS:
            if pattern.search(line):
                hits.append(f"{rel_path}:{line_no} ({label})")
                break
    return hits


def test_frontend_js_enforces_semantic_dom_targeting(repo_root: Path) -> None:
    """Task 6.1: Frontend JS MUST target table cells semantically without positional numeric indexing."""
    neg_samples = (
        "const val = tds[0].textContent;\n"
        "const col = cells[2].innerText;\n"
        "const cell = row.cells[1];\n"
        "const child = tr.children[0];\n"
        "const q = row.querySelectorAll('td')[3];\n"
    )
    neg_hits = _scan_js_for_positional_dom_indexing(neg_samples, "probe_bad.js")
    assert len(neg_hits) == 5, f"Positional DOM scanner missed patterns: {neg_hits}"

    pos_samples = (
        "// Legacy note: avoid tds[0] and row.cells[1]\n"
        "const trans = tr.querySelector('.col-translation');\n"
        "const src = tr.querySelector('td[data-col=\"WordSource\"]');\n"
        "const lemma = tr.querySelector('[data-testid=\"kw-cell-lemma\"]');\n"
    )
    assert _scan_js_for_positional_dom_indexing(pos_samples, "probe_good.js") == []

    js_files = sorted(list((repo_root / "web").rglob("*.js")) + list((repo_root / "assets").rglob("*.js")))
    assert len(js_files) >= 21, f"Expected >= 21 JS files, found {len(js_files)}"
    violations: list[str] = []
    for js_path in js_files:
        rel = js_path.relative_to(repo_root).as_posix()
        violations.extend(_scan_js_for_positional_dom_indexing(js_path.read_text(encoding="utf-8"), rel))
    assert not violations, format_violation(
        rule=(
            "Frontend JS MUST use semantic selectors (.col-*, [data-col], [data-testid]) "
            "instead of positional td indexing."
        ),
        because=f"Found positional DOM cell indexing: {violations}.",
        fix="Replace positional cell indexing with explicit semantic selectors.",
    )


# =============================================================================
# Step 7.19 Phase 5 Task 5.8 (G7): Reclassified Boundary/Static Controls
# =============================================================================


def test_owner_checklist_config_provenance_and_schema_alignments():
    """Task 3.3 (Owner Items 5A, 10A, 11A, 12A, 13A): template, provenance, defaults, and HoverHighlightConfig."""
    repo_root = Path(__file__).resolve().parents[2]
    tpl_text = (repo_root / "config.ini.template").read_text(encoding="utf-8-sig")

    # Item 5A: stale monolithic-incompatibility comment updated for container progressive streaming
    assert "fundamentally incompatible with progressive" not in tpl_text

    # Item 10A: no fabricated cached:sqlite provenance when text_provenance is absent
    sent_map, prov = desk._validated_lookup_sentence_match(
        [{"sentence_destination": "Dom.", "text_provenance": None}]
    )
    assert sent_map == {0: "Dom.", "FULL_TEXT": "Dom."}
    assert prov is None

    # Item 11A: empty-config preference and storage defaults match config.ini.template
    empty_cp = configparser.ConfigParser(interpolation=None)
    assert configured_preferences(empty_cp)["default_language"] == "en"
    assert desk.storage_backend_setting(empty_cp, {}) == "sqlite"

    # Item 12A: dead fallback_to_tsv removed from [storage] in config.ini.template
    tpl_cp = configparser.ConfigParser(allow_no_value=True, interpolation=None)
    tpl_cp.read_string(tpl_text)
    assert not tpl_cp.has_option("storage", "fallback_to_tsv")

    # Item 13A: hover_highlight* documented in [rendering] and validated by HoverHighlightConfig + JSON Schema
    assert tpl_cp.get("rendering", "hover_highlight") == "true"
    assert tpl_cp.get("rendering", "hover_highlight_bookmarks") == "3"
    assert tpl_cp.get("rendering", "hover_highlight_rainbow") == "true"

    parsed = desk.HoverHighlightConfig.from_config(tpl_cp)
    assert parsed == desk.HoverHighlightConfig(enabled=True, bookmarks=3, rainbow=True)
    assert_dataclass_schema_parity(desk.HoverHighlightConfig)
    validate_dataclass(parsed)

    bad_cp = configparser.ConfigParser(interpolation=None)
    bad_cp.read_dict({"rendering": {"hover_highlight_bookmarks": "0"}})
    with pytest.raises(ValueError, match="hover_highlight_bookmarks"):
        desk.HoverHighlightConfig.from_config(bad_cp)


def test_secrets_config_schema_parity_and_validation():
    """Step 7.5 Task 1.1: SecretsConfig matches schemas/config/secrets_config.json and rejects invalid paths."""
    assert_dataclass_schema_parity(secrets_store.SecretsConfig)
    default_cfg = secrets_store.SecretsConfig()
    assert default_cfg.secrets_file == "~/.kardenwort/secrets.ini"
    validate_dataclass(default_cfg)

    cp = configparser.ConfigParser(interpolation=None)
    assert secrets_store.SecretsConfig.from_config(cp) == default_cfg
    cp.read_dict({"secrets": {"secrets_file": "~/custom/keys.ini"}})
    custom = secrets_store.SecretsConfig.from_config(cp)
    assert custom.secrets_file == "~/custom/keys.ini"
    assert secrets_store.SecretsConfig.from_config(custom) is custom
    validate_dataclass(custom)

    for bad in ("", "   ", "a\nb", "a\rb"):
        with pytest.raises(ValueError):
            secrets_store.SecretsConfig(secrets_file=bad)


def test_testing_isolation_config_schema_parity_and_validation():
    """Step 7.5 Task 4.1: TestingIsolationConfig matches JSON Schema and validates port invariants."""
    assert_dataclass_schema_parity(isolation_cfg.TestingIsolationConfig)
    default_cfg = isolation_cfg.TestingIsolationConfig()
    validate_dataclass(default_cfg)
    assert isolation_cfg.TestingIsolationConfig.from_config(default_cfg) is default_cfg

    cp = configparser.ConfigParser(interpolation=None)
    cp.read_dict(
        {
            "server": {"port": "18335"},
            "testing": {
                "controller_port": "28335",
                "spacy_twin_port": "28081",
                "translation_twin_port": "28082",
                "intellifiller_twin_port": "28083",
                "anki_connect_twin_port": "28765",
                "extra_protected_ports": "9100, 9200",
            },
        }
    )
    parsed = isolation_cfg.TestingIsolationConfig.from_config(cp)
    assert parsed == isolation_cfg.TestingIsolationConfig(
        controller_port=28335,
        spacy_twin_port=28081,
        translation_twin_port=28082,
        intellifiller_twin_port=28083,
        anki_connect_twin_port=28765,
        extra_protected_ports=(9100, 9200),
    )
    validate_dataclass(parsed)

    with pytest.raises(ValueError):
        isolation_cfg.TestingIsolationConfig(controller_port=80)
    with pytest.raises(ValueError):
        isolation_cfg.TestingIsolationConfig(controller_port=70000)
    with pytest.raises(ValueError):
        isolation_cfg.TestingIsolationConfig(controller_port=True)
    with pytest.raises(ValueError, match="collides"):
        isolation_cfg.TestingIsolationConfig(controller_port=9100, extra_protected_ports=(9100,))


def test_phase1_quality_gate_unpinned_groups_and_inventory_parity():
    """Step 7.16 Task 1.7: Real inventory has zero private paths and rejects dropping any unpinned 1b425fa group."""
    import copy

    from scripts import run_quality_gate as rqg

    inv = rqg._load_reviewed_inventory()
    all_nodes = sorted(inv["item_markers"].keys())
    all_markers = inv["item_markers"]
    assert len(all_nodes) == inv["total_collected"]
    assert inv["total_collected"] >= 722

    # All canonical tier partitions are internally valid and exact
    for tier_name, spec in rqg._TIER_SPECS.items():
        if spec.inventory_key is None:
            continue
        rep = {"selected": all_nodes, "item_markers": all_markers}
        sel, des, _, err = rqg._partition_discovered_nodes(spec, rep, inventory=inv)
        assert err is None, f"{tier_name}: {err}"
        assert set(sel) | set(des) == set(all_nodes)
        assert set(sel).isdisjoint(set(des))

    # The four formerly unpinned 1b425fa groups (2 static, 5 unit + 1 moved to integration in Step 7.19 G7,
    # 27 integration, 26 e2e -- all 60 cases preserved) must all remain pinned
    unpinned_groups: dict[str, tuple[tuple[str, ...], list[str]]] = {
        "static": (
            ("pytest:static", "E2"),
            [
                "tests/static/test_architecture_and_contracts.py::"
                "test_critical_paths_forbid_broad_default_or_sentinel_handlers",
                "tests/static/test_architecture_and_contracts.py::"
                "test_frontend_js_enforces_semantic_dom_targeting",
            ],
        ),
        "unit": (
            ("E1", "canonical:pytest"),
            [
                "tests/unit/test_alignment_and_reword_core.py::test_f6_unresolved_work_bounded_affirmative_coverage",
                "tests/unit/test_contracts_and_config_invariants.py::"
                "test_admin_membership_fingerprint_and_precondition_pure_contracts",
                "tests/unit/test_contracts_and_config_invariants.py::"
                "test_phase4_desk_tsv_metadata_reader_validation_limits_and_legacy_inference",
                "tests/unit/test_contracts_and_config_invariants.py::"
                "test_phase4_tsv_contracts_continuous_reader_header_plan_mapping_and_coords",
                "tests/unit/test_contracts_and_config_invariants.py::"
                "test_step715_phase3_bundle_contracts_intent_f2_f3_hybrid_and_sparse",
            ],
        ),
        "integration": (
            ("E3", "canonical:pytest"),
            [
                "tests/integration/test_controller_reword_retext_and_races.py::"
                "test_f6_update_js_affirmative_evidence_matrix_and_cc_ceiling",
                "tests/integration/test_controller_reword_retext_and_races.py::"
                "test_session_status_reports_affirmative_work_coverage_and_detects_vanished_target",
                "tests/integration/test_controller_reword_retext_and_races.py::"
                "test_task_5_5_http_retext_and_retry_real_92col_mapping_empty_unchanged_failed_late[sqlite]",
                "tests/integration/test_controller_reword_retext_and_races.py::"
                "test_task_5_5_http_retext_and_retry_real_92col_mapping_empty_unchanged_failed_late[tsv]",
                "tests/integration/test_controller_reword_retext_and_races.py::"
                "test_task_5_5_single_destination_mapping_never_clobbers_main_with_padded",
                "tests/integration/test_controller_reword_retext_and_races.py::"
                "test_task_5_6_failed_sqlite_sentence_read_emits_failure_without_provider_dispatch[cached-complete]",
                "tests/integration/test_controller_reword_retext_and_races.py::"
                "test_task_5_6_failed_sqlite_sentence_read_emits_failure_without_provider_dispatch[cached-empty]",
                "tests/integration/test_controller_reword_retext_and_races.py::"
                "test_task_5_6_zero_row_sqlite_and_tsv_progressive_retain_documented_behavior",
                "tests/integration/test_projects_trash_and_export.py::"
                "test_f1_membership_precondition_concurrent_writers_barrier",
                "tests/integration/test_projects_trash_and_export.py::"
                "test_f1_membership_precondition_equal_count_swap_eligibility_and_exclusions",
                "tests/integration/test_projects_trash_and_export.py::"
                "test_f1_membership_precondition_explicit_stale_project_headers_and_duplicates",
                "tests/integration/test_projects_trash_and_export.py::"
                "test_f4_real_92col_mapping_roundtrip_sparse_coords_contraction_zero_word_and_study_fields",
                "tests/integration/test_projects_trash_and_export.py::"
                "test_f5_unicode_separators_padded_headers_aliases_query_multiplicity_and_oversized_ints",
                "tests/integration/test_projects_trash_and_export.py::"
                "test_phase4_external_study_export_unchanged_and_bounded_large_file_behavior",
                "tests/integration/test_projects_trash_and_export.py::"
                "test_phase4_mixed_directory_migration_companion_precedence_collisions_and_repeatability",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_step715_phase3_f2_direct_source_validation_and_historical_parity",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_step715_phase3_f3_source_replacement_invalidates_dependents_and_metadata",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_step715_phase3_sparse_hybrid_projection_legacy_and_concurrent_integrity",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_task_5_6_malformed_configured_mapping_fails_fast_without_defaults_or_leaks"
                "[ambig_roles-[fields]\\nA\\nB\\n\\n[desk_columns]\\nA=lemma\\nB=lemma\\n]",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_task_5_6_malformed_configured_mapping_fails_fast_without_defaults_or_leaks"
                "[bad_utf8-[fields]\\n\\xff\\xfe\\n]",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_task_5_6_malformed_configured_mapping_fails_fast_without_defaults_or_leaks"
                "[broken_ini-SECRET_MAPPING_LINE_XYZ = bad\\n[fields]\\nWordSource\\n]",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_task_5_6_malformed_configured_mapping_fails_fast_without_defaults_or_leaks"
                "[dup_fields-[fields]\\nWordSource\\nwordsource\\n]",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_task_5_6_malformed_extra_fields_fails_fast_without_losing_bytes[invalid-nested-json]",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_task_5_6_malformed_extra_fields_fails_fast_without_losing_bytes[invalid-outer-json]",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_task_5_6_malformed_extra_fields_fails_fast_without_losing_bytes[non-dict-nested]",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_task_5_6_malformed_extra_fields_fails_fast_without_losing_bytes[non-dict-outer]",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_task_6_3_controller_occurrence_metadata_and_recovery_reject_malformed_extra_fields",
            ],
        ),
        "e2e": (
            ("E4", "canonical:pytest"),
            [
                "tests/e2e/test_e2e_06_retext_failover_and_retry.py::"
                "test_e2e_06_task_5_5_real_92col_retext_and_retry_dual_destinations_and_late_edit[chromium]",
                "tests/e2e/test_e2e_08_export_and_toolbar_outcomes.py::"
                "test_e2e_08_f6_post_toast_outcomes_failed_projection_contraction_and_late_remount[chromium]",
                "tests/e2e/test_e2e_08_export_and_toolbar_outcomes.py::"
                "test_e2e_08_f6_update_and_f5_reject_incomplete_malformed_vanished_and_stale_evidence[chromium-button]",
                "tests/e2e/test_e2e_08_export_and_toolbar_outcomes.py::"
                "test_e2e_08_f6_update_and_f5_reject_incomplete_malformed_vanished_and_stale_evidence[chromium-f5]",
                "tests/e2e/test_e2e_08_export_and_toolbar_outcomes.py::"
                "test_e2e_08_task_5_6_failed_sentence_read_settles_skeletons_without_provider_dispatch[chromium]",
                "tests/e2e/test_e2e_12_admin_projects_and_auth.py::"
                "test_e2e_12_f1_debounce_modal_invalidation_same_filter_paging_and_stale_409[chromium]",
                "tests/e2e/test_e2e_12_admin_projects_and_auth.py::"
                "test_e2e_12_f1_failed_broadening_fences_banner_keyboard_and_batch_mutations[chromium]",
                "tests/e2e/test_e2e_12_admin_projects_and_auth.py::"
                "test_e2e_12_f4_f5_download_browser_drop_unicode_separators_and_metadata_roundtrip[chromium]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_interaction_matrix_pair_coverage_and_ignored_setting_controls",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_matrix_concurrent_save_and_edge_cases[chromium]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix[chromium-multi-argos-active_subtoken-white-browser_tts]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix[chromium-multi-google-same_lemma-light-anki_tts_cli]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix"
                "[chromium-multi-intellifiller-hover_highlight-compact-stateless_gtts]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix[chromium-multi-offline-active_subtoken-dark-anki_tts_cli]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix[chromium-overview-argos-same_lemma-dark-stateless_gtts]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix"
                "[chromium-overview-google-active_subtoken-compact-anki_tts_cli]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix"
                "[chromium-overview-intellifiller-hover_highlight-light-browser_tts]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix[chromium-overview-offline-hover_highlight-white-stateless_gtts]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix"
                "[chromium-sentences-argos-hover_highlight-compact-anki_tts_cli]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix[chromium-sentences-google-same_lemma-white-stateless_gtts]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix"
                "[chromium-sentences-intellifiller-active_subtoken-dark-browser_tts]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix[chromium-sentences-offline-hover_highlight-light-stateless_gtts]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix[chromium-single-argos-active_subtoken-light-stateless_gtts]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix[chromium-single-google-hover_highlight-dark-browser_tts]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix[chromium-single-intellifiller-same_lemma-white-anki_tts_cli]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix[chromium-single-offline-same_lemma-compact-browser_tts]",
            ],
        ),
    }

    for group_name, (tiers, group_ids) in unpinned_groups.items():
        group_set = set(group_ids)
        assert group_set.issubset(set(all_nodes)), f"{group_name} IDs missing from inventory"
        for drop_label, drop_set in (("whole", group_set), ("single", {group_ids[0]})):
            reduced_nodes = [n for n in all_nodes if n not in drop_set]
            reduced_markers = {k: v for k, v in all_markers.items() if k not in drop_set}
            for tier_name in tiers:
                _, _, _, err = rqg._partition_discovered_nodes(
                    rqg._TIER_SPECS[tier_name],
                    {"selected": reduced_nodes, "item_markers": reduced_markers},
                    inventory=inv,
                )
                assert err is not None and "MISSING" in err, (group_name, drop_label, tier_name)

    # Extra unreviewed ID, count-preserving swap, duplicate ID, and re-marked ID all fail
    e1_spec = rqg._TIER_SPECS["E1"]
    extra_id = "tests/unit/test_contracts_and_config_invariants.py::test_unreviewed_extra_control"
    extra_markers = copy.deepcopy(all_markers)
    extra_markers[extra_id] = ["unit"]
    _, _, _, err_extra = rqg._partition_discovered_nodes(
        e1_spec, {"selected": [*all_nodes, extra_id], "item_markers": extra_markers}, inventory=inv
    )
    assert err_extra is not None and "EXTRA" in err_extra

    swap_victim = unpinned_groups["unit"][1][0]
    swap_nodes = [extra_id if n == swap_victim else n for n in all_nodes]
    swap_markers = {k: v for k, v in extra_markers.items() if k != swap_victim}
    _, _, _, err_swap = rqg._partition_discovered_nodes(
        e1_spec, {"selected": swap_nodes, "item_markers": swap_markers}, inventory=inv
    )
    assert err_swap is not None and "MISSING" in err_swap and "EXTRA" in err_swap

    _, _, _, err_dup = rqg._partition_discovered_nodes(
        e1_spec, {"selected": [*all_nodes, swap_victim], "item_markers": all_markers}, inventory=inv
    )
    assert err_dup is not None and "duplicate" in err_dup.lower()

    remarked_markers = copy.deepcopy(all_markers)
    remarked_markers[swap_victim] = ["integration"]
    _, _, _, err_rem = rqg._partition_discovered_nodes(
        e1_spec, {"selected": all_nodes, "item_markers": remarked_markers}, inventory=inv
    )
    assert err_rem is not None and "REMARKED" in err_rem


def test_step719_e1_unit_suite_static_purity_guard(ast_cache: AstParseCache, repo_root: Path) -> None:
    """Step 7.19 Phase 5 Task 5.9 (G7): E1 unit modules must be 100% pure (zero I/O, subprocess, DB, socket, mocks)."""
    unit_dir = repo_root / "tests" / "unit"
    forbidden_fixtures = frozenset({
        "tmp_path", "tmpdir", "tmp_path_factory", "tmpdir_factory",
        "monkeypatch", "capfd", "capsys", "capfdbinary", "capsysbinary", "mocker",
    })
    forbidden_imports = frozenset({"subprocess", "sqlite3", "socket", "tempfile", "unittest.mock"})
    forbidden_calls = frozenset({
        "open", "Popen", "chdir", "mkdtemp", "TemporaryDirectory",
        "write_text", "write_bytes", "read_text", "read_bytes",
        "mkdir", "unlink", "rmdir", "rmtree", "KardenwortDB", "load_config",
        "Mock", "MagicMock", "patch",
    })
    violations: list[str] = []
    for path in sorted(unit_dir.glob("test_*.py")):
        rel = path.relative_to(repo_root).as_posix()
        tree = ast_cache.parse(path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in forbidden_imports:
                        violations.append(f"{rel}:{node.lineno}: forbidden import '{alias.name}'")
            elif isinstance(node, ast.ImportFrom) and node.module:
                mod = node.module
                if mod in forbidden_imports or mod.split(".")[0] in forbidden_imports:
                    violations.append(f"{rel}:{node.lineno}: forbidden from-import '{mod}'")
        for fn in tree.body:
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for arg in fn.args.args:
                if arg.arg in forbidden_fixtures:
                    violations.append(f"{rel}:{fn.lineno} ({fn.name}): forbidden fixture '{arg.arg}'")
            for child in ast.walk(fn):
                if isinstance(child, ast.Call):
                    if isinstance(child.func, ast.Name) and child.func.id in forbidden_calls:
                        violations.append(f"{rel}:{child.lineno} ({fn.name}): forbidden call '{child.func.id}()'")
                    elif isinstance(child.func, ast.Attribute) and child.func.attr in forbidden_calls:
                        # Allow in-memory wave.open(io.BytesIO(), ...)
                        if child.func.attr == "open" and isinstance(child.func.value, ast.Name):
                            if child.func.value.id == "wave":
                                continue
                        violations.append(f"{rel}:{child.lineno} ({fn.name}): forbidden call '.{child.func.attr}()'")
    assert not violations, format_violation(
        rule="E1 unit modules under tests/unit/ MUST remain strictly pure (zero I/O, subprocess, SQLite, mocks).",
        because=f"Found {len(violations)} E1 purity violation(s): {violations[:15]}",
        fix="Move boundary/subprocess/filesystem/SQLite/mock controls to tests/integration/ or tests/static/.",
    )


_FROZEN_BASELINE_TOP_KEYS = frozenset({
    "schema_version",
    "reviewed_revision",
    "total_files",
    "untouched_count",
    "approved_historical_exceptions",
    "assertion_supersessions",
    "files",
})
_FROZEN_FILE_META_KEYS = frozenset({"sha256", "bytes", "ast_asserts", "test_defs"})
_FROZEN_EXCEPTION_KEYS = frozenset({"owner_decisions", "reason", "approved_sha256"})
_FROZEN_SUPERSESSION_KEYS = frozenset({
    "id",
    "owner_decision",
    "frozen_legacy_files_modified",
    "canonical_files",
    "summary",
})


def _measure_python_test_file_identity(path: Path) -> dict[str, object]:
    import hashlib

    raw = path.read_bytes()
    tree = ast.parse(raw.decode("utf-8"), filename=path.name)
    asserts = 0
    test_defs = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            asserts += 1
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "raises":
            asserts += 1
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            test_defs += 1
    return {
        "sha256": hashlib.sha256(raw).hexdigest(),
        "bytes": len(raw),
        "ast_asserts": asserts,
        "test_defs": test_defs,
    }


def _validate_frozen_legacy_baseline(
    baseline: Mapping[str, object],
    tests_dir: Path,
    expected_names: frozenset[str],
    *,
    approved_exception_names: frozenset[str] = frozenset({"test_config.py"}),
    verify_ast_on_hash_match: bool = True,
) -> list[str]:
    errors: list[str] = []
    if set(baseline.keys()) != _FROZEN_BASELINE_TOP_KEYS:
        return [f"frozen baseline top-level key mismatch: {sorted(baseline.keys())}"]
    if baseline.get("schema_version") != 1 or isinstance(baseline.get("schema_version"), bool):
        errors.append("frozen baseline schema_version must be integer 1")
    files_map = baseline.get("files")
    if not isinstance(files_map, Mapping):
        return [*errors, "frozen baseline 'files' must be a mapping"]
    if baseline.get("total_files") != len(expected_names) or set(files_map.keys()) != expected_names:
        errors.append("frozen baseline file population mismatches FROZEN_LEGACY_TEST_FILES")
    exceptions = baseline.get("approved_historical_exceptions")
    if not isinstance(exceptions, Mapping) or set(exceptions.keys()) != approved_exception_names:
        errors.append("approved_historical_exceptions must preserve exact approved exception set")
    else:
        if baseline.get("untouched_count") != len(expected_names) - len(exceptions):
            errors.append("untouched_count does not equal total_files - len(approved_historical_exceptions)")
        for exc_name, exc_meta in exceptions.items():
            if not isinstance(exc_meta, Mapping) or set(exc_meta.keys()) != _FROZEN_EXCEPTION_KEYS:
                errors.append(f"malformed historical exception metadata for {exc_name}")
                continue
            decisions = exc_meta.get("owner_decisions")
            if (
                not isinstance(decisions, list)
                or not decisions
                or not all(isinstance(d, str) and d.strip() for d in decisions)
            ):
                errors.append(f"historical exception {exc_name} requires non-empty owner_decisions")
            if not isinstance(exc_meta.get("reason"), str) or not str(exc_meta["reason"]).strip():
                errors.append(f"historical exception {exc_name} requires non-empty reason")
            file_entry = files_map.get(exc_name)
            if not isinstance(file_entry, Mapping) or exc_meta.get("approved_sha256") != file_entry.get("sha256"):
                errors.append(f"historical exception {exc_name} approved_sha256 mismatches files entry")
    supersessions = baseline.get("assertion_supersessions")
    if not isinstance(supersessions, list) or not supersessions:
        errors.append("assertion_supersessions must be a non-empty list tracked separately from file identity")
    else:
        for idx, item in enumerate(supersessions):
            if not isinstance(item, Mapping) or set(item.keys()) != _FROZEN_SUPERSESSION_KEYS:
                errors.append(f"assertion_supersessions[{idx}] schema key mismatch")
                continue
            mod_val = item.get("frozen_legacy_files_modified")
            if mod_val != 0 or isinstance(mod_val, bool):
                errors.append(f"assertion_supersessions[{idx}] must record frozen_legacy_files_modified == 0")
    disk_names = {p.name for p in tests_dir.glob("test_*.py")}
    if disk_names != expected_names:
        errors.append(
            f"disk test_*.py mismatch (missing={sorted(expected_names - disk_names)[:5]}, "
            f"extra={sorted(disk_names - expected_names)[:5]})"
        )
    import hashlib

    for name in sorted(expected_names & set(files_map.keys())):
        meta = files_map[name]
        if not isinstance(meta, Mapping) or set(meta.keys()) != _FROZEN_FILE_META_KEYS:
            errors.append(f"{name}: malformed file metadata keys")
            continue
        fp = tests_dir / name
        if not fp.is_file():
            errors.append(f"{name}: missing on disk")
            continue
        raw = fp.read_bytes()
        obs_sha = hashlib.sha256(raw).hexdigest()
        obs_bytes = len(raw)
        if not verify_ast_on_hash_match and obs_sha == meta["sha256"] and obs_bytes == meta["bytes"]:
            if (
                type(meta["ast_asserts"]) is int
                and meta["ast_asserts"] >= 0
                and type(meta["test_defs"]) is int
                and meta["test_defs"] >= 0
            ):
                continue
        obs = _measure_python_test_file_identity(fp)
        for field in ("sha256", "bytes", "ast_asserts", "test_defs"):
            if obs[field] != meta[field]:
                errors.append(f"{name}: {field} mismatch (observed={obs[field]!r}, baseline={meta[field]!r})")
                break
    return errors


def test_step719_frozen_legacy_content_baseline_and_supersession_governance(
    repo_root: Path,
    tmp_path: Path,
) -> None:
    """Step 7.19 Phase 6 Task 6.2: Verify 299 frozen legacy files by content hash, exception & supersession."""
    import copy

    from scripts import run_quality_gate as rqg

    baseline_path = repo_root / "scripts" / "frozen_legacy_baseline.json"
    assert baseline_path.is_file(), format_violation(
        rule="scripts/frozen_legacy_baseline.json MUST exist and pin all 299 frozen legacy tests/test_*.py files.",
        because=f"Missing baseline file: {baseline_path}",
        fix="Generate and review scripts/frozen_legacy_baseline.json.",
    )
    baseline = rqg._strict_json_loads(baseline_path.read_text(encoding="utf-8"), label=baseline_path.name)
    live_errors = _validate_frozen_legacy_baseline(
        baseline, repo_root / "tests", FROZEN_LEGACY_TEST_FILES, verify_ast_on_hash_match=False
    )
    assert not live_errors, format_violation(
        rule="All 299 frozen legacy tests/test_*.py files MUST match approved content identities and exception rules.",
        because=f"Frozen baseline drift ({len(live_errors)} issue(s)): {live_errors[:10]}",
        fix=(
            "Restore unauthorized edits or record an owner-approved exception before updating "
            "frozen_legacy_baseline.json."
        ),
    )

    # Negative controls: matching filename + count cannot hide removed assertion, same-size edit, or bad exception
    syn_dir = tmp_path / "syn_legacy"
    syn_dir.mkdir()
    src_a = "def test_alpha():\n    assert 1 == 1\n    assert 2 == 2\n"
    src_b = "def test_config_ex():\n    assert True\n"
    (syn_dir / "test_alpha.py").write_text(src_a, encoding="utf-8")
    (syn_dir / "test_config.py").write_text(src_b, encoding="utf-8")
    id_a = _measure_python_test_file_identity(syn_dir / "test_alpha.py")
    id_b = _measure_python_test_file_identity(syn_dir / "test_config.py")
    syn_names = frozenset({"test_alpha.py", "test_config.py"})
    syn_base = {
        "schema_version": 1,
        "reviewed_revision": "syn",
        "total_files": 2,
        "untouched_count": 1,
        "approved_historical_exceptions": {
            "test_config.py": {
                "owner_decisions": ["Decision 1A"],
                "reason": "Historical owner-approved exception.",
                "approved_sha256": id_b["sha256"],
            }
        },
        "assertion_supersessions": [
            {
                "id": "sup-1",
                "owner_decision": "Decision 2",
                "frozen_legacy_files_modified": 0,
                "canonical_files": ["tests/unit/test_contracts_and_config_invariants.py"],
                "summary": "Canonical v2->v3 transfer tracked separately.",
            }
        ],
        "files": {"test_alpha.py": id_a, "test_config.py": id_b},
    }
    assert _validate_frozen_legacy_baseline(syn_base, syn_dir, syn_names) == []

    # 1. Removing one assertion while preserving filename and total file count MUST fail
    (syn_dir / "test_alpha.py").write_text("def test_alpha():\n    assert 1 == 1\n", encoding="utf-8")
    errs_removed = _validate_frozen_legacy_baseline(syn_base, syn_dir, syn_names)
    assert any("test_alpha.py" in e for e in errs_removed)

    # 2. Same-byte-size 1-character assertion weakening MUST fail
    (syn_dir / "test_alpha.py").write_text(src_a, encoding="utf-8")
    assert _validate_frozen_legacy_baseline(syn_base, syn_dir, syn_names) == []
    weakened = "def test_alpha():\n    assert 1 == 1\n    assert 3 == 3\n"
    (syn_dir / "test_alpha.py").write_text(weakened, encoding="utf-8")
    errs_samesize = _validate_frozen_legacy_baseline(syn_base, syn_dir, syn_names)
    assert any("sha256 mismatch" in e for e in errs_samesize)
    (syn_dir / "test_alpha.py").write_text(src_a, encoding="utf-8")

    # 3. Unapproved extra exception or missing owner decision MUST fail
    bad_exc = copy.deepcopy(syn_base)
    bad_exc["approved_historical_exceptions"]["test_alpha.py"] = {
        "owner_decisions": [],
        "reason": "unauthorized",
        "approved_sha256": id_a["sha256"],
    }
    assert _validate_frozen_legacy_baseline(bad_exc, syn_dir, syn_names) != []


_PHASE2_OVERVIEW_RATCHET_FUNCS: dict[str, tuple[str, ...]] = {
    "kardenwort_desk.py": (
        "update_word_selection",
        "export_favorites",
        "core_export",
        "_apply_sqlite_export_selection_in_tx",
        "_plan_sqlite_save_delta",
        "_resolve_deletion_records",
        "persist_word_deletion",
        "core_edit_save",
        "_plan_tsv_save_delta",
    ),
    "kardenwort_controller.py": (
        "_handle_export_request",
    ),
}


def _is_overview_lookup_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
        if node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "overview":
            return True
    if isinstance(node, ast.Subscript):
        sl = node.slice
        if isinstance(sl, ast.Constant) and sl.value == "overview":
            return True
    return False


def _expr_references_raw_overview(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id == "overview":
            return True
        if _is_overview_lookup_expr(child):
            return True
    return False


def _scan_overview_coercion_violations(tree: ast.AST, func_names: Sequence[str], label: str) -> list[str]:
    targets = set(func_names)
    found: set[str] = set()
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.name not in targets:
            continue
        found.add(node.name)
        for child in ast.walk(node):
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Name) and child.func.id == "bool":
                if any(_expr_references_raw_overview(arg) for arg in child.args):
                    violations.append(f"{label}:{node.name}:{child.lineno}: forbidden bool(...) coercion on overview")
            elif isinstance(child, (ast.If, ast.IfExp, ast.While)):
                if _expr_references_raw_overview(child.test):
                    violations.append(f"{label}:{node.name}:{child.lineno}: forbidden implicit truthiness on overview")
            elif isinstance(child, ast.BoolOp):
                if any(_expr_references_raw_overview(val) for val in child.values):
                    violations.append(f"{label}:{node.name}:{child.lineno}: forbidden BoolOp truthiness on overview")
            elif isinstance(child, ast.UnaryOp) and isinstance(child.op, ast.Not):
                if _expr_references_raw_overview(child.operand):
                    violations.append(f"{label}:{node.name}:{child.lineno}: forbidden `not` truthiness on overview")
    for missing in sorted(targets - found):
        violations.append(f"{label}: expected governed function '{missing}' not found")
    return violations


def test_step723_phase2_no_bool_or_truthy_overview_coercion(
    ast_cache: AstParseCache,
    repo_root: Path,
) -> None:
    """Step 7.23 Phase 2 Ratchet: Forbid bool(...) and implicit truthiness coercion of overview across Save/Export."""
    live_violations: list[str] = []
    for rel_path, fn_names in _PHASE2_OVERVIEW_RATCHET_FUNCS.items():
        tree = ast_cache.parse(repo_root / rel_path)
        live_violations.extend(_scan_overview_coercion_violations(tree, fn_names, rel_path))
    assert not live_violations, format_violation(
        rule="Save and Export entry points MUST parse `overview` strictly as bool, never via bool(...) or truthiness.",
        because=f"Found {len(live_violations)} overview coercion violation(s): {live_violations}",
        fix="Validate `overview` via bundle_contracts.parse_optional_bool_flag or resolve_effective_sentence_selector.",
    )

    # Synthetic violation controls proving every forbidden coercion form is caught
    synthetic_cases = (
        ("bool_delta_get", 'def f(delta):\n    return bool(delta.get("overview"))\n'),
        ("bool_body_get", 'def f(body):\n    return bool(body.get("overview"))\n'),
        ("bool_param", "def f(overview=False):\n    return bool(overview)\n"),
        ("if_delta_get", 'def f(delta):\n    if delta.get("overview"):\n        return 1\n    return 0\n'),
        ("if_body_get", 'def f(body):\n    if body.get("overview"):\n        return 1\n    return 0\n'),
        ("if_param", "def f(overview=False):\n    return 1 if overview else 0\n"),
        ("boolop_param", "def f(overview=False, s=1):\n    return overview or s == 0\n"),
        ("not_param", "def f(overview=False):\n    return not overview\n"),
    )
    for case_label, src in synthetic_cases:
        syn_tree = ast.parse(src, filename=f"<synthetic:{case_label}>")
        syn_violations = _scan_overview_coercion_violations(syn_tree, ("f",), case_label)
        assert syn_violations, f"Synthetic violation control '{case_label}' was not caught!"

    # Clean strict-parsed control passes cleanly
    clean_src = (
        "def f(delta, overview=False):\n"
        "    ov_flag = parse_flag(delta.get('overview'))\n"
        "    ov_param = parse_flag(overview)\n"
        "    return 1 if (ov_flag or ov_param) else 0\n"
    )
    assert _scan_overview_coercion_violations(ast.parse(clean_src), ("f",), "clean") == []


_PHASE3_NON_EXPORT_WRITER_ALLOWLIST: dict[str, frozenset[str]] = {
    "kardenwort_desk.py": frozenset({
        "TsvStorageAdapter.save_tsv_rows_safely",
        "_stage_operation_detached_copy",
        "write_update_js",
        "_run_headless_intellifiller_impl",
    }),
    "kardenwort_controller.py": frozenset(),
}
_PHASE3_FORBIDDEN_EXPORT_PRODUCERS: frozenset[str] = frozenset({
    "SqliteStorageAdapter.export_favorites",
    "aggregate_project_materials",
    "execute_export",
})
_PHASE3_DIRECT_REPLACE_OR_COPY_CALLS: frozenset[tuple[str, str]] = frozenset({
    ("os", "replace"),
    ("os", "link"),
    ("shutil", "copy"),
    ("shutil", "copy2"),
    ("shutil", "copyfile"),
    ("shutil", "move"),
})
_PHASE3_EXPORT_PRODUCER_EXTRA_CALLS: frozenset[tuple[str, str]] = frozenset({
    ("os", "rename"),
})


def _iter_qualified_functions(tree: ast.AST):
    for node in getattr(tree, "body", ()):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node.name, node
        elif isinstance(node, ast.ClassDef):
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    yield f"{node.name}.{child.name}", child


def _call_mod_attr(call: ast.Call) -> tuple[str, str] | None:
    if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name):
        return (call.func.value.id, call.func.attr)
    return None


def _scan_direct_export_writer_violations(
    tree: ast.AST,
    *,
    label: str,
    allowlist: frozenset[str],
    required_producers: frozenset[str] = frozenset(),
) -> list[str]:
    violations: list[str] = []
    seen_funcs: set[str] = set()
    for qual_name, fn in _iter_qualified_functions(tree):
        seen_funcs.add(qual_name)
        for child in ast.walk(fn):
            if not isinstance(child, ast.Call):
                continue
            pair = _call_mod_attr(child)
            if pair in _PHASE3_DIRECT_REPLACE_OR_COPY_CALLS and qual_name not in allowlist:
                violations.append(
                    f"{label}:{qual_name}:{child.lineno}: forbidden direct {pair[0]}.{pair[1]}(...) outside allowlist"
                )
            if qual_name in required_producers:
                if pair in _PHASE3_EXPORT_PRODUCER_EXTRA_CALLS:
                    violations.append(
                        f"{label}:{qual_name}:{child.lineno}: forbidden {pair[0]}.{pair[1]}(...) in export producer"
                    )
                if isinstance(child.func, ast.Attribute) and child.func.attr in ("write_bytes", "write_text"):
                    violations.append(
                        f"{label}:{qual_name}:{child.lineno}: forbidden .{child.func.attr}(...) in export producer"
                    )
    for missing in sorted(required_producers - seen_funcs):
        violations.append(f"{label}: expected export producer '{missing}' not found")
    return violations


def test_step723_phase3_export_destinations_written_only_via_publication_module(
    ast_cache: AstParseCache,
    repo_root: Path,
) -> None:
    """Step 7.23 Phase 3 Ratchet: Export destinations MUST be written ONLY through kardenwort_export_publication.py."""
    live_violations: list[str] = []
    for rel_path, allowlist in _PHASE3_NON_EXPORT_WRITER_ALLOWLIST.items():
        tree = ast_cache.parse(repo_root / rel_path)
        req_prods = _PHASE3_FORBIDDEN_EXPORT_PRODUCERS if rel_path == "kardenwort_desk.py" else frozenset()
        live_violations.extend(
            _scan_direct_export_writer_violations(
                tree, label=rel_path, allowlist=allowlist, required_producers=req_prods
            )
        )

    # Also verify TsvStorageAdapter.save_tsv_rows_safely routes study purpose through export_publication
    desk_tree = ast_cache.parse(repo_root / "kardenwort_desk.py")
    save_fn = dict(_iter_qualified_functions(desk_tree)).get("TsvStorageAdapter.save_tsv_rows_safely")
    assert save_fn is not None, "TsvStorageAdapter.save_tsv_rows_safely not found"
    calls_pub = any(
        isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "export_publication"
        for n in ast.walk(save_fn)
    )
    if not calls_pub:
        live_violations.append("kardenwort_desk.py:TsvStorageAdapter.save_tsv_rows_safely: missing export_publication")

    assert not live_violations, format_violation(
        rule="Export destinations MUST be written exclusively via kardenwort_export_publication.py.",
        because=f"Found {len(live_violations)} direct export writer violation(s): {live_violations}",
        fix=(
            "Route export writes through kardenwort_export_publication.py; "
            "keep allowlist strictly to non-export paths."
        ),
    )

    # Synthetic violation controls proving every forbidden direct export write is caught
    synthetic_bad = (
        (
            "export_favorites_replace",
            "class SqliteStorageAdapter:\n    def export_favorites(self):\n        os.replace(a, b)\n",
        ),
        ("aggregate_replace", "def aggregate_project_materials():\n    os.replace(a, b)\n"),
        ("execute_export_copy2", "def execute_export():\n    shutil.copy2(a, b)\n"),
        ("unallowlisted_link", "def sneaky_export():\n    os.link(a, b)\n"),
        ("controller_move", "def handle_export():\n    shutil.move(a, b)\n"),
        ("producer_write_bytes", "def execute_export():\n    dest.write_bytes(b'x')\n"),
    )
    for case_label, src in synthetic_bad:
        syn_tree = ast.parse(src, filename=f"<synthetic:{case_label}>")
        req = (
            frozenset({"execute_export"})
            if "execute_export" in case_label or "producer_write" in case_label
            else frozenset()
        )
        syn_v = _scan_direct_export_writer_violations(
            syn_tree,
            label=case_label,
            allowlist=_PHASE3_NON_EXPORT_WRITER_ALLOWLIST["kardenwort_desk.py"],
            required_producers=req,
        )
        assert syn_v, f"Synthetic violation control '{case_label}' was not caught!"

    # Clean allowlisted non-export control passes cleanly
    clean_src = (
        "def _stage_operation_detached_copy():\n"
        "    os.replace(staged, det_path)\n"
        "def write_update_js():\n"
        "    os.replace(tmp, target)\n"
        "def execute_export():\n"
        "    return export_publication.publish_export_set()\n"
    )
    assert _scan_direct_export_writer_violations(
        ast.parse(clean_src),
        label="clean",
        allowlist=_PHASE3_NON_EXPORT_WRITER_ALLOWLIST["kardenwort_desk.py"],
        required_producers=frozenset({"execute_export"}),
    ) == []


_PHASE5_OVERVIEW_REPLACE_RE = re.compile(
    r"\b(?:INSERT\s+OR\s+REPLACE\s+INTO|REPLACE\s+INTO)\s+"
    r"(?:main\.)?(?:overview_selections|overview_selection_members)\b",
    re.IGNORECASE,
)
_PHASE5_OVERVIEW_DML_WRITE_RE = re.compile(
    r"\b(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|UPDATE(?:\s+OR\s+\w+)?|DELETE\s+FROM|REPLACE\s+INTO)\s+"
    r"(?:main\.)?(?:overview_selections|overview_selection_members)\b",
    re.IGNORECASE,
)


def _scan_overview_membership_write_violations(
    tree: ast.AST,
    *,
    label: str,
    allow_non_replace_writes: bool = False,
) -> list[str]:
    violations: list[str] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        collapsed = " ".join(node.value.split())
        if _PHASE5_OVERVIEW_REPLACE_RE.search(collapsed):
            violations.append(
                f"{label}:{getattr(node, 'lineno', '?')}: forbidden INSERT OR REPLACE / REPLACE INTO on overview table"
            )
            continue
        if not allow_non_replace_writes and _PHASE5_OVERVIEW_DML_WRITE_RE.search(collapsed):
            violations.append(
                f"{label}:{getattr(node, 'lineno', '?')}: "
                "raw overview table write outside kardenwort_overview_membership.py"
            )
    return violations


def test_step723_phase5_overview_membership_single_writer_and_no_replace(
    ast_cache: AstParseCache,
    repo_root: Path,
) -> None:
    """Step 7.23 Phase 5 Ratchet: Single-owner Overview writers and zero INSERT OR REPLACE on overview tables."""
    live_violations: list[str] = []
    for py_path in sorted(repo_root.glob("kardenwort_*.py")):
        tree = ast_cache.parse(py_path)
        live_violations.extend(
            _scan_overview_membership_write_violations(
                tree,
                label=py_path.name,
                allow_non_replace_writes=(py_path.name == "kardenwort_overview_membership.py"),
            )
        )
    for sql_path in sorted((repo_root / "schemas" / "migrations").glob("*.sql")):
        collapsed = " ".join(sql_path.read_text(encoding="utf-8").split())
        if _PHASE5_OVERVIEW_REPLACE_RE.search(collapsed):
            live_violations.append(
                f"schemas/migrations/{sql_path.name}: forbidden INSERT OR REPLACE / REPLACE INTO on overview table"
            )
    assert not live_violations, format_violation(
        rule=(
            "Only kardenwort_overview_membership.py and schemas/migrations/ may write overview tables; "
            "zero INSERT OR REPLACE."
        ),
        because=f"Found {len(live_violations)} violation(s): {live_violations}",
        fix=(
            "Route all overview_selections / overview_selection_members DML through "
            "kardenwort_overview_membership.py with ON CONFLICT DO UPDATE."
        ),
    )

    # Synthetic violation controls proving raw writers and INSERT OR REPLACE are always caught
    bad_outside = (
        ("raw_insert_parent", 'def f(c):\n    c.execute("INSERT INTO overview_selections VALUES (1)")\n'),
        ("raw_delete_parent", 'def f(c):\n    c.execute("DELETE FROM overview_selections WHERE session_zid = ?")\n'),
        ("raw_update_parent", 'def f(c):\n    c.execute("UPDATE overview_selections SET selected = 1")\n'),
        ("raw_insert_child", 'def f(c):\n    c.execute("INSERT INTO overview_selection_members VALUES (1)")\n'),
    )
    for case_label, src in bad_outside:
        assert _scan_overview_membership_write_violations(
            ast.parse(src), label=case_label, allow_non_replace_writes=False
        ), f"Synthetic violation '{case_label}' was not caught!"

    bad_replace = (
        (
            "insert_or_replace_parent",
            'def f(c):\n    c.execute("INSERT OR REPLACE INTO overview_selections VALUES (1)")\n',
        ),
        (
            "replace_into_child",
            'def f(c):\n    c.execute("REPLACE INTO overview_selection_members VALUES (1)")\n',
        ),
    )
    for case_label, src in bad_replace:
        assert _scan_overview_membership_write_violations(
            ast.parse(src), label=case_label, allow_non_replace_writes=True
        ), f"Synthetic replace violation '{case_label}' was not caught!"

    # Clean controls pass cleanly
    clean_outside = 'def f(c):\n    c.execute("SELECT sentence_index, token_order FROM overview_selections")\n'
    clean_owner = (
        "def f(c):\n"
        '    c.execute("INSERT INTO overview_selections '
        "(session_zid, sentence_index, token_order, selected, member_count) "
        "VALUES (?, ?, ?, ?, ?) "
        'ON CONFLICT(session_zid, sentence_index, token_order) DO UPDATE SET selected = excluded.selected")\n'
    )
    assert _scan_overview_membership_write_violations(
        ast.parse(clean_outside), label="clean_read", allow_non_replace_writes=False
    ) == []
    assert _scan_overview_membership_write_violations(
        ast.parse(clean_owner), label="clean_owner", allow_non_replace_writes=True
    ) == []


_PHASE6_VERSION_CONSTANTS: frozenset[str] = frozenset({
    "DESK_TSV_META_VERSION_V3",
    "DESK_TSV_META_VERSION_V4",
})
_PHASE6_ALLOWED_DISPATCH_FUNCS: dict[str, frozenset[str]] = {
    "kardenwort_tsv_contracts.py": frozenset({
        "is_exact_transfer_version",
        "is_v4_transfer_version",
        "_transfer_quality_for_version",
    }),
}


def _expr_refs_transfer_version_const(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and sub.id in _PHASE6_VERSION_CONSTANTS:
            return True
        if isinstance(sub, ast.Attribute) and sub.attr in _PHASE6_VERSION_CONSTANTS:
            return True
    return False


def _scan_transfer_version_compare_violations(tree: ast.AST, *, label: str) -> list[str]:
    allowed = _PHASE6_ALLOWED_DISPATCH_FUNCS.get(label, frozenset())
    violations: list[str] = []

    def _visit(node: ast.AST, fn_name: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.iter_child_nodes(node):
                _visit(child, node.name)
            return
        if isinstance(node, ast.Compare) and _expr_refs_transfer_version_const(node):
            if fn_name not in allowed:
                violations.append(
                    f"{label}:{getattr(node, 'lineno', 0)} in {fn_name or '<module>'}: "
                    "direct DESK_TSV_META_VERSION_V3/V4 comparison outside named version-dispatch helpers"
                )
        for child in ast.iter_child_nodes(node):
            _visit(child, fn_name)

    _visit(tree, "")
    return violations


_PHASE6_BARE_EXACT_V3_JS_RE = re.compile(r"['\"]exact_v3['\"]")


def _scan_admin_js_bare_exact_v3_violations(source: str, *, label: str) -> list[str]:
    stripped = _strip_js_comments(source)
    violations: list[str] = []
    for lineno, line in enumerate(stripped.splitlines(), start=1):
        if _PHASE6_BARE_EXACT_V3_JS_RE.search(line) and "exact_v4" not in line:
            violations.append(f"{label}:{lineno}: bare 'exact_v3' check without 'exact_v4'")
    return violations


def test_step723_phase6_transfer_version_dispatch_only_in_named_helpers(
    ast_cache: AstParseCache,
    repo_root: Path,
) -> None:
    """Step 7.23 Phase 6 Ratchet: Transfer version comparisons occur only in named version-dispatch helpers."""
    live_violations: list[str] = []
    for rel_name in ("kardenwort_tsv_contracts.py", "kardenwort_desk.py", "kardenwort_controller.py"):
        tree = ast_cache.parse(repo_root / rel_name)
        live_violations.extend(_scan_transfer_version_compare_violations(tree, label=rel_name))
    admin_js_src = (repo_root / "assets" / "admin.js").read_text(encoding="utf-8")
    live_violations.extend(_scan_admin_js_bare_exact_v3_violations(admin_js_src, label="assets/admin.js"))
    assert not live_violations, format_violation(
        rule=(
            "DESK_TSV_META_VERSION_V3/V4 comparisons MUST occur only in named version-dispatch helpers "
            "in kardenwort_tsv_contracts.py, and assets/admin.js MUST treat exact_v3 and exact_v4 symmetrically."
        ),
        because=f"Found {len(live_violations)} violation(s): {live_violations}",
        fix=(
            "Delegate version checks to is_exact_transfer_version/is_v4_transfer_version and "
            "delegate admin.js quality checks to _isExactTransferQuality."
        ),
    )

    # Synthetic violation controls proving raw v3/v4 checks are always caught
    bad_py_cases = (
        ("desk_eq_v3", "kardenwort_desk.py", "def f(v):\n    return v == tsv_contracts.DESK_TSV_META_VERSION_V3\n"),
        ("desk_neq_v3", "kardenwort_desk.py", "def f(v):\n    return v != DESK_TSV_META_VERSION_V3\n"),
        (
            "contracts_raw_v4",
            "kardenwort_tsv_contracts.py",
            "def parse_other(v):\n    return v == DESK_TSV_META_VERSION_V4\n",
        ),
        (
            "controller_in_v3",
            "kardenwort_controller.py",
            "def g(v):\n    return v in (tsv_contracts.DESK_TSV_META_VERSION_V3,)\n",
        ),
    )
    for case_name, target_label, src in bad_py_cases:
        assert _scan_transfer_version_compare_violations(ast.parse(src), label=target_label), (
            f"Synthetic violation '{case_name}' was not caught!"
        )
    assert _scan_admin_js_bare_exact_v3_violations(
        "function format(q) { if (q && q !== 'exact_v3') return q; }",
        label="bad_admin.js",
    ), "Synthetic bare exact_v3 JS violation was not caught!"

    # Clean controls pass cleanly
    clean_py = "def f(v):\n    return tsv_contracts.is_exact_transfer_version(v)\n"
    clean_dispatch = (
        "def is_exact_transfer_version(v):\n"
        "    return v in (DESK_TSV_META_VERSION_V3, DESK_TSV_META_VERSION_V4)\n"
    )
    clean_js = "function _isExactTransferQuality(q) { return q === 'exact_v3' || q === 'exact_v4'; }\n"
    assert _scan_transfer_version_compare_violations(ast.parse(clean_py), label="kardenwort_desk.py") == []
    assert _scan_transfer_version_compare_violations(
        ast.parse(clean_dispatch), label="kardenwort_tsv_contracts.py"
    ) == []
    assert _scan_admin_js_bare_exact_v3_violations(clean_js, label="clean_admin.js") == []


_CONTROLLER_STARTUP_NEW_HELPERS: dict[str, tuple[str, ...]] = {
    "kardenwort_controller.py": (
        "start_background",
        "_background_startup_loop",
        "_spawn_services_parallel",
        "_spawn_service_worker",
        "_join_startup",
        "_take_stop_threads",
        "_begin_stop",
        "_stop_services",
        "stop",
        "run_controller",
        "_initialize_controller",
    ),
    "kardenwort_controller_lifetime.py": (
        "server_bind",
    ),
}


def _is_supervisor_method_call(node: ast.AST, method_name: str) -> bool:
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    if node.func.attr != method_name:
        return False
    receiver = node.func.value
    if isinstance(receiver, ast.Name) and receiver.id == "supervisor":
        return True
    return isinstance(receiver, ast.Attribute) and receiver.attr == "supervisor"


def _scan_controller_startup_supervision_violations(tree: ast.AST, *, label: str) -> list[str]:
    funcs = dict(_iter_qualified_functions(tree))
    violations: list[str] = []
    for required_fn in ("_initialize_controller", "run_controller"):
        if required_fn not in funcs:
            violations.append(f"{label}: missing expected function '{required_fn}'")
    if violations:
        return violations

    for fn_name in ("_initialize_controller", "run_controller"):
        for node in ast.walk(funcs[fn_name]):
            if _is_supervisor_method_call(node, "start"):
                violations.append(
                    f"{label}:{fn_name}:{getattr(node, 'lineno', 0)}: "
                    "forbidden synchronous supervisor.start() during controller startup"
                )

    run_fn = funcs["run_controller"]
    bg_lines = [
        getattr(n, "lineno", 0)
        for n in ast.walk(run_fn)
        if _is_supervisor_method_call(n, "start_background")
    ]
    serve_lines = [
        getattr(n, "lineno", 0)
        for n in ast.walk(run_fn)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "serve_forever"
    ]
    if not bg_lines:
        violations.append(f"{label}:run_controller: missing supervisor.start_background() call")
    if not serve_lines:
        violations.append(f"{label}:run_controller: missing server.serve_forever() call")
    if bg_lines and serve_lines and min(bg_lines) >= min(serve_lines):
        violations.append(f"{label}:run_controller: start_background() must be invoked before serve_forever()")
    return violations


def _scan_server_bind_getfqdn_violations(tree: ast.AST, *, label: str) -> list[str]:
    funcs = dict(_iter_qualified_functions(tree))
    bind_fn = funcs.get("ControllerHTTPServer.server_bind")
    if bind_fn is None:
        return [f"{label}: missing ControllerHTTPServer.server_bind override"]
    violations: list[str] = []
    for node in ast.walk(bind_fn):
        if not isinstance(node, ast.Call):
            continue
        is_direct = isinstance(node.func, ast.Name) and node.func.id == "getfqdn"
        is_attr = isinstance(node.func, ast.Attribute) and node.func.attr == "getfqdn"
        if is_direct or is_attr:
            violations.append(
                f"{label}:ControllerHTTPServer.server_bind:{getattr(node, 'lineno', 0)}: "
                "forbidden reverse-DNS getfqdn() call in loopback server_bind"
            )
    return violations


def test_controller_startup_nonblocking_supervision_and_helper_bounds(
    ast_cache: AstParseCache,
    repo_root: Path,
) -> None:
    """Ratchet: Non-blocking controller startup, loopback server_bind, and CC <= 7 / LOC <= 50 helper bounds."""
    ctrl_tree = ast_cache.parse(repo_root / "kardenwort_controller.py")
    life_tree = ast_cache.parse(repo_root / "kardenwort_controller_lifetime.py")

    violations = _scan_controller_startup_supervision_violations(ctrl_tree, label="kardenwort_controller.py")
    violations.extend(_scan_server_bind_getfqdn_violations(life_tree, label="kardenwort_controller_lifetime.py"))

    for filename, helper_names in _CONTROLLER_STARTUP_NEW_HELPERS.items():
        tree = ast_cache.parse(repo_root / filename)
        by_name = {fn.name: fn for fn in _module_functions(tree)}
        for name in helper_names:
            fn = by_name.get(name)
            if fn is None:
                violations.append(f"{filename}: missing governed helper '{name}'")
                continue
            cc = _cyclomatic_complexity(fn)
            loc = (fn.end_lineno or fn.lineno) - fn.lineno + 1
            if cc > 7:
                violations.append(f"{filename}:{name}: CC={cc} exceeds ceiling 7")
            if loc > 50:
                violations.append(f"{filename}:{name}: LOC={loc} exceeds ceiling 50")

    assert not violations, format_violation(
        rule=(
            "Controller startup MUST use start_background() without synchronous supervisor.start(), "
            "ControllerHTTPServer.server_bind() MUST bypass getfqdn(), and all governed helpers MUST stay "
            "within CC <= 7 and <= 50 LOC."
        ),
        because=f"Found {len(violations)} violation(s): {violations}",
        fix="Keep sidecar startup asynchronous via start_background() and decompose any oversized helper.",
    )

    # Synthetic negative controls proving regressions are caught deterministically
    bad_init_src = (
        "def _initialize_controller(server):\n"
        "    server.supervisor.start()\n"
        "def run_controller():\n"
        "    server.supervisor.start_background()\n"
        "    server.serve_forever()\n"
    )
    bad_run_src = (
        "def _initialize_controller(server):\n"
        "    pass\n"
        "def run_controller():\n"
        "    server.supervisor.start()\n"
        "    server.serve_forever()\n"
    )
    bad_order_src = (
        "def _initialize_controller(server):\n"
        "    pass\n"
        "def run_controller():\n"
        "    server.serve_forever()\n"
        "    server.supervisor.start_background()\n"
    )
    for case_name, src in (
        ("sync_in_init", bad_init_src),
        ("sync_in_run", bad_run_src),
        ("bg_after_serve", bad_order_src),
    ):
        assert _scan_controller_startup_supervision_violations(ast.parse(src), label=case_name), (
            f"Synthetic violation '{case_name}' was not caught!"
        )

    bad_bind_src = (
        "class ControllerHTTPServer:\n"
        "    def server_bind(self):\n"
        "        self.server_name = socket.getfqdn(host)\n"
    )
    assert _scan_server_bind_getfqdn_violations(ast.parse(bad_bind_src), label="bad_bind")

    clean_ctrl_src = (
        "def _initialize_controller(server):\n"
        "    server.supervisor = ProcessSupervisor()\n"
        "def run_controller():\n"
        "    server.supervisor.start_background()\n"
        "    server.serve_forever()\n"
    )
    clean_bind_src = (
        "class ControllerHTTPServer:\n"
        "    def server_bind(self):\n"
        "        self.server_name = str(host)\n"
    )
    assert _scan_controller_startup_supervision_violations(ast.parse(clean_ctrl_src), label="clean") == []
    assert _scan_server_bind_getfqdn_violations(ast.parse(clean_bind_src), label="clean_bind") == []


_FORBIDDEN_PUBLIC_DIR_SEGMENTS = frozenset({
    ".codex",
    ".agent",
    ".claude",
    ".gemini",
    "wiki",
    "openspec",
    "roles",
    "skills",
    "acceptance",
    ".venvs",
})
_FORBIDDEN_PUBLIC_FILENAMES = frozenset({
    "agents.md",
    "claude.md",
    ".gitmodules",
})
_LEGACY_PRE_MONOREPO_DESK_CODEX_SKILLS = frozenset({
    ".codex/skills/openspec-apply-change/SKILL.md",
    ".codex/skills/openspec-archive-change/SKILL.md",
    ".codex/skills/openspec-explore/SKILL.md",
    ".codex/skills/openspec-note/SKILL.md",
    ".codex/skills/openspec-propose/SKILL.md",
})
_HARDCODED_SIBLING_REPO_RE = re.compile(
    r"(?:\.\.[\\/]+20\d{12}-[A-Za-z0-9_.-]+|"
    r"20241223170748-kardenwort|"
    r"20241122093311-deep-translator|"
    r"20260209094544-deep-translator|"
    r"20251206123938-intellifiller-ai-addon-for-anki)"
)


def _list_tracked_repo_files(git_root: Path) -> tuple[list[str], list[str]]:
    proc = subprocess.run(
        ["git", "ls-files", "--stage"],
        cwd=git_root,
        capture_output=True,
        text=True,
        check=True,
    )
    tracked_paths: list[str] = []
    gitlink_paths: list[str] = []
    for raw_line in proc.stdout.splitlines():
        if "\t" not in raw_line:
            continue
        meta, rel = raw_line.split("\t", 1)
        cleaned = rel.strip().replace("\\", "/")
        if not cleaned:
            continue
        tracked_paths.append(cleaned)
        if meta.split(" ", 1)[0] == "160000":
            gitlink_paths.append(cleaned)
    return tracked_paths, gitlink_paths


def _find_tracked_ip_boundary_violations(
    tracked_paths: Sequence[str],
    *,
    allowed_legacy_paths: frozenset[str] = frozenset(),
) -> list[str]:
    violations: list[str] = []
    for raw in tracked_paths:
        rel = raw.strip().replace("\\", "/")
        if not rel or rel in allowed_legacy_paths:
            continue
        parts = [seg.lower() for seg in rel.split("/") if seg]
        if not parts:
            continue
        if parts[-1] in _FORBIDDEN_PUBLIC_FILENAMES:
            violations.append(f"{rel} (forbidden filename)")
            continue
        bad_dirs = [seg for seg in parts[:-1] if seg in _FORBIDDEN_PUBLIC_DIR_SEGMENTS]
        if bad_dirs:
            violations.append(f"{rel} (forbidden directory: {bad_dirs[0]})")
    return violations


def _find_sibling_repo_escapes(source_text: str, label: str) -> list[str]:
    return [
        f"{label}:{lineno}: {line.strip()[:120]}"
        for lineno, line in enumerate(source_text.splitlines(), 1)
        if _HARDCODED_SIBLING_REPO_RE.search(line)
    ]


def test_public_repo_ip_boundary_and_no_submodules(ast_cache: AstParseCache, repo_root: Path) -> None:
    """Step 8 Task 1.3: Reject tracked AI Brain artifacts, .venvs, submodules, and governed sibling escapes."""
    git_root = _resolve_git_toplevel(repo_root)
    is_monorepo = git_root != repo_root.resolve() or (git_root / "apps" / "desk").is_dir()
    allowed_legacy = frozenset() if is_monorepo else _LEGACY_PRE_MONOREPO_DESK_CODEX_SKILLS
    tracked_paths, gitlink_paths = _list_tracked_repo_files(git_root)
    assert len(tracked_paths) >= 10, format_violation(
        rule="Static E0 IP-boundary guard MUST enumerate tracked repository files via git ls-files --stage.",
        because=f"Unexpectedly small tracked file list ({len(tracked_paths)}) under {git_root}.",
        fix="Run static verification inside a valid Git working tree.",
    )
    assert not gitlink_paths, format_violation(
        rule="Public Kardenwort repositories MUST NOT use Git submodules (160000 gitlink entries).",
        because=f"Detected tracked gitlink submodule entries: {gitlink_paths}.",
        fix="Remove Git submodules and consolidate source trees directly via clean baseline import.",
    )
    ip_violations = _find_tracked_ip_boundary_violations(tracked_paths, allowed_legacy_paths=allowed_legacy)
    assert not ip_violations, format_violation(
        rule=(
            "Public code git MUST NOT track AI Brain artifacts (**/.codex/**, **/.agent/**, **/.claude/**, "
            "**/.gemini/**, **/AGENTS.md, **/CLAUDE.md, **/wiki/**, **/openspec/**, **/roles/**, **/skills/**, "
            "**/acceptance/**), .venvs/**, or .gitmodules."
        ),
        because=f"Found {len(ip_violations)} forbidden tracked path(s) under {git_root}: {ip_violations[:20]}.",
        fix=(
            "Keep AI Brain files inside U:\\voothi.vault, exclude local bridges/venvs via .git/info/exclude, "
            "and untrack forbidden paths from public code git."
        ),
    )

    governed_escape_hits: list[str] = []
    for mod_name in ("kardenwort_workspace_paths.py", "kardenwort_controller.py"):
        governed_escape_hits.extend(_find_sibling_repo_escapes(ast_cache.source(repo_root / mod_name), mod_name))
    assert not governed_escape_hits, format_violation(
        rule="Governed workspace path helpers and controller sidecars MUST NOT hardcode sibling ../20* repo escapes.",
        because=f"Found hardcoded sibling repo escape(s): {governed_escape_hits}.",
        fix="Route component and sidecar paths through kardenwort_workspace_paths.py.",
    )

    # Synthetic negative controls (strict monorepo zero-exemption mode)
    forbidden_samples = (
        ".codex/skills/openspec-apply-change/SKILL.md",
        "apps/desk/.codex/skills/openspec-apply-change/SKILL.md",
        ".agent/workflows/opsx.md",
        "apps/desk/.agent/rules.md",
        ".claude/settings.json",
        ".gemini/config.json",
        "AGENTS.md",
        "apps/desk/AGENTS.md",
        "CLAUDE.md",
        "wiki/index.md",
        "docs/wiki/notes.md",
        "openspec/config.yaml",
        "apps/ahk-host/openspec/specs/sample.md",
        "roles/developer.md",
        "skills/custom/SKILL.md",
        "acceptance/test_holdout.py",
        ".venvs/desk-313/pyvenv.cfg",
        ".gitmodules",
    )
    caught = _find_tracked_ip_boundary_violations(forbidden_samples, allowed_legacy_paths=frozenset())
    assert len(caught) == len(forbidden_samples), f"Missed synthetic IP-boundary sample(s): {caught}"
    clean_samples = (
        "apps/desk/kardenwort_workspace_paths.py",
        "packages/core-nlp/src/kardenwort/core/kardenwort.py",
        "vendor/deep-translator/server/translate_server.py",
        "vendor/deep-translator/lib/deep_translator/google.py",
    )
    assert _find_tracked_ip_boundary_violations(clean_samples, allowed_legacy_paths=frozenset()) == []
    assert _find_sibling_repo_escapes("x = '../20241223170748-kardenwort'", "probe.py")
    assert _find_sibling_repo_escapes("x = 'packages/core-nlp'", "probe.py") == []
