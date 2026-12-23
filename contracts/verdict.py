"""JSON schemas for structured output (`output_config.format`)."""

from typing import Any

from contracts.models import JudgeVerdict, Model, WatchSpec

# JSON Schema keywords that structured output refuses. The models still check them afterwards.
_REFUSED = frozenset(
    {"default", "description", "format", "pattern", "minLength", "maxLength", "minItems",
     "maxItems", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"}
)  # fmt: skip


def strict_schema(model: type[Model]) -> dict[str, Any]:
    """The model's schema with every field required and no refused keyword."""

    def clean(node: Any) -> Any:
        if isinstance(node, list):
            return [clean(x) for x in node]
        if not isinstance(node, dict):
            return node
        # Under these two keys the names are ours, not keywords.
        ours = ("properties", "$defs")
        kept = {k: clean(v) for k, v in node.items() if k not in _REFUSED and k not in ours}
        named = {k: {n: clean(x) for n, x in node[k].items()} for k in ours if k in node}
        if "properties" in named:
            kept["required"] = list(named["properties"])
        return kept | named

    schema: dict[str, Any] = clean(model.model_json_schema())
    return schema


VERDICT_JSON_SCHEMA = strict_schema(JudgeVerdict)
WATCH_JSON_SCHEMA = strict_schema(WatchSpec)
