"""
Schema validation utilities for Kardenwort configuration domain models.

Loads JSON Schema (Draft 2020-12) specification files from the schemas/config/
directory and provides programmatic validation helpers for runtime configuration
dictionaries. Used exclusively during test execution and validation runs —
not loaded in production processing pipelines.
"""
from __future__ import annotations

import dataclasses
import json
import pathlib
from typing import Any

import jsonschema
import jsonschema.validators

# Root of the project (one level above this tests/ directory)
_PROJECT_ROOT = pathlib.Path(__file__).parent.parent.resolve()
_SCHEMAS_DIR = _PROJECT_ROOT / "schemas" / "config"

# Registry: config class name → schema filename
_SCHEMA_FILES: dict[str, str] = {
    "RuntimeTokenConfig": "runtime_token_config.json",
    "BatchMergeConfig": "batch_merge_config.json",
    "DeGCSConfig": "de_gcs_config.json",
    "SentenceBoundaryConfig": "sentence_boundary_config.json",
    "SentencesModeConfig": "sentences_mode_config.json",
    "HoverHighlightConfig": "hover_highlight_config.json",
    "SecretsConfig": "secrets_config.json",
    "TestingIsolationConfig": "testing_isolation_config.json",
}

# Explicit per-class allowlist of computed/derived runtime fields intentionally
# omitted from JSON Schema contracts. All other dataclass fields are preserved
# during serialization so Draft 2020-12 additionalProperties:false fails fast.
COMPUTED_FIELD_ALLOWLIST: dict[str, frozenset[str]] = {
    "SentenceBoundaryConfig": frozenset({"abbrev_set"}),
}


def load_schema(schema_name: str) -> dict[str, Any]:
    """
    Load a JSON Schema specification by config class name.

    Args:
        schema_name: The name of the config class (e.g. 'RuntimeTokenConfig').

    Returns:
        The parsed JSON Schema as a dict.

    Raises:
        KeyError: If no schema is registered for the given class name.
        FileNotFoundError: If the schema file does not exist on disk.
        json.JSONDecodeError: If the schema file contains invalid JSON.
    """
    filename = _SCHEMA_FILES[schema_name]
    schema_path = _SCHEMAS_DIR / filename
    return json.loads(schema_path.read_text(encoding="utf-8"))


def validate_config_dict(config_dict: dict[str, Any], schema_name: str) -> None:
    """
    Validate a configuration dictionary against its JSON Schema contract.

    Uses the jsonschema Draft202012Validator which implements JSON Schema
    Draft 2020-12 semantics.

    Args:
        config_dict: A plain dict representation of the configuration.
        schema_name: The config class name identifying which schema to use.

    Raises:
        jsonschema.ValidationError: If the dict does not conform to the schema.
        KeyError: If no schema is registered for the given class name.
        FileNotFoundError: If the schema file does not exist on disk.
    """
    schema = load_schema(schema_name)
    validator_cls = jsonschema.validators.validator_for(schema)
    validator_cls.check_schema(schema)
    validator = validator_cls(schema)
    validator.validate(config_dict)


def dataclass_to_schema_dict(instance: Any) -> dict[str, Any]:
    """
    Convert a frozen dataclass instance to a plain dict for JSON Schema validation.

    Only fields explicitly listed in ``COMPUTED_FIELD_ALLOWLIST`` for the
    config class (such as derived runtime field ``abbrev_set`` on
    ``SentenceBoundaryConfig``) are excluded. Any undeclared persisted field
    is preserved so Draft 2020-12 ``additionalProperties: false`` fails fast.

    Args:
        instance: A frozen dataclass instance (e.g. RuntimeTokenConfig).

    Returns:
        A dict containing all non-computed fields of the dataclass instance.

    Raises:
        KeyError: If no schema is registered for the instance's class name.
    """
    schema_name = type(instance).__name__
    if schema_name not in _SCHEMA_FILES:
        raise KeyError(schema_name)
    excluded = COMPUTED_FIELD_ALLOWLIST.get(schema_name, frozenset())
    raw = dataclasses.asdict(instance)
    return {
        key: (list(value) if isinstance(value, tuple) else value)
        for key, value in raw.items()
        if key not in excluded
    }


def assert_dataclass_schema_parity(dataclass_cls: type) -> None:
    """
    Assert strict 1-to-1 field parity between a config dataclass and its JSON Schema,
    accounting only for fields explicitly declared in ``COMPUTED_FIELD_ALLOWLIST``.
    """
    schema_name = dataclass_cls.__name__
    schema = load_schema(schema_name)
    allowlisted = COMPUTED_FIELD_ALLOWLIST.get(schema_name, frozenset())
    dataclass_fields = {field.name for field in dataclasses.fields(dataclass_cls)}
    schema_properties = set(schema.get("properties", {}).keys())
    schema_required = set(schema.get("required", []))

    stale_allowlist = allowlisted - dataclass_fields
    assert not stale_allowlist, (
        f"{schema_name} COMPUTED_FIELD_ALLOWLIST contains fields absent from dataclass: "
        f"{sorted(stale_allowlist)}"
    )
    duplicated_computed = allowlisted & schema_properties
    assert not duplicated_computed, (
        f"{schema_name} computed allowlist fields must not appear in schema properties: "
        f"{sorted(duplicated_computed)}"
    )

    persisted_fields = dataclass_fields - allowlisted
    missing_from_schema = persisted_fields - schema_properties
    extra_in_schema = schema_properties - persisted_fields
    assert persisted_fields == schema_properties, (
        f"{schema_name} dataclass/schema field mismatch. "
        f"Missing from schema: {sorted(missing_from_schema)}; "
        f"Extra in schema: {sorted(extra_in_schema)}"
    )
    assert schema_required == schema_properties, (
        f"{schema_name} schema required set diverges from properties: "
        f"missing required={sorted(schema_properties - schema_required)}, "
        f"extra required={sorted(schema_required - schema_properties)}"
    )


def validate_dataclass(instance: Any) -> None:
    """
    Convenience helper: convert a dataclass instance to a schema-compatible dict
    and validate it against its registered JSON Schema.

    Args:
        instance: A frozen dataclass instance whose class name is registered in
                  the schema registry (e.g. RuntimeTokenConfig()).

    Raises:
        jsonschema.ValidationError: If the instance does not conform to its schema.
        KeyError: If no schema is registered for the instance's class name.
    """
    schema_name = type(instance).__name__
    config_dict = dataclass_to_schema_dict(instance)
    validate_config_dict(config_dict, schema_name)
