"""JSON schema of the judge's answer, ready for structured output (`output_config.format`)."""

from typing import Any

from contracts.models import JudgeVerdict


def _build() -> dict[str, Any]:
    schema = JudgeVerdict.model_json_schema()
    schema.pop("description", None)
    for definition in schema.get("$defs", {}).values():
        definition.pop("description", None)
    return schema


VERDICT_JSON_SCHEMA: dict[str, Any] = _build()
