# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Runtime JSON Schema validation and key-stripping driven by bundled contracts.

Hook boundaries (`eval/_served_evals.py`, `deployments/_served_traces.py`) must both
validate hook payloads against the `contracts/proposed-cli/` JSON Schemas and
strip unknown properties where a schema declares `additionalProperties: false`.
Standard `jsonschema` validators reject extra keys instead of stripping them and
`jsonschema` is a dev-only direct dependency, so this module walks the bundled
schemas directly.

`format` is treated as an annotation (matching `Draft202012Validator` default).
"""

from __future__ import annotations

import functools
import importlib.resources
import json
import math
import re
from collections.abc import Mapping
from typing import Any

# Every keyword enforced by `clean_against_schema`; a unit test fails if any
# bundled schema adds a keyword outside these sets.
SUPPORTED_KEYWORDS = frozenset(
    {
        "$ref",
        "type",
        "const",
        "enum",
        "minLength",
        "maxLength",
        "pattern",
        "minimum",
        "maximum",
        "items",
        "minItems",
        "maxItems",
        "uniqueItems",
        "required",
        "properties",
        "propertyNames",
        "maxProperties",
        "additionalProperties",
        "allOf",
        "anyOf",
        "oneOf",
        "not",
        "if",
        "then",
        "else",
    }
)
METADATA_KEYWORDS = frozenset({"$schema", "$id", "$defs", "title", "description"})
# `format` and `default` are annotations under Draft 2020-12 unless opted in.
IGNORED_ANNOTATION_KEYWORDS = frozenset({"format", "default"})


class SchemaValidationError(ValueError):
    """Raised when a value breaks its contract JSON Schema, carrying its path."""

    def __init__(
        self,
        path: str,
        *,
        keyword: str | None = None,
        unknown_keys: tuple[str, ...] = (),
    ) -> None:
        super().__init__(path)
        self.path = path
        self.keyword = keyword
        self.unknown_keys = unknown_keys


@functools.lru_cache(maxsize=32)
def load_contract_schema(name: str) -> dict[str, Any]:
    """Load a bundled contract JSON Schema by filename (cached)."""
    raw = (
        importlib.resources.files("google.agents.cli._contract_schemas")
        .joinpath(name)
        .read_text(encoding="utf-8")
    )
    return json.loads(raw)


def _ecma_dollar_to_python(pattern: str) -> str:
    """Translate unescaped `$` outside `[...]` to `\\Z` so trailing `\\n` never matches."""
    out: list[str] = []
    in_class = False
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\" and i + 1 < len(pattern):
            out.append(pattern[i : i + 2])
            i += 2
            continue
        if ch == "[" and not in_class:
            in_class = True
            out.append(ch)
        elif ch == "]" and in_class:
            in_class = False
            out.append(ch)
        elif ch == "$" and not in_class:
            out.append(r"\Z")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


@functools.lru_cache(maxsize=128)
def _compile_regex(pattern: str) -> re.Pattern[str]:
    # re.ASCII matches ECMA-262 `\d`/`\w`/`\s` semantics (ASCII digits/word chars only).
    return re.compile(_ecma_dollar_to_python(pattern), re.ASCII)


def resolve_pointer(root: Mapping[str, Any], pointer: str) -> Mapping[str, Any]:
    """Resolve an internal JSON Pointer (`#/...`) against `root`."""
    if not pointer.startswith("#"):
        raise ValueError(f"Unsupported JSON Pointer: {pointer!r}")
    node: Any = root
    body = pointer[1:]
    if not body or body == "/":
        if isinstance(node, Mapping):
            return node
        raise ValueError(f"Pointer {pointer!r} did not resolve to a schema object")
    for raw_part in body.lstrip("/").split("/"):
        part = raw_part.replace("~1", "/").replace("~0", "~")
        if not isinstance(node, Mapping) or part not in node:
            raise KeyError(f"Pointer {pointer!r} not found at {part!r}")
        node = node[part]
    if not isinstance(node, Mapping):
        raise ValueError(f"Pointer {pointer!r} did not resolve to a schema object")
    return node


def _resolve_ref(
    ref: str, root: Mapping[str, Any]
) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    """Resolve a local (`#/...`) or sibling-file (`file.schema.json#/...`) `$ref`."""
    if ref.startswith("#"):
        return resolve_pointer(root, ref), root
    file_part, _, fragment = ref.partition("#")
    target_root = load_contract_schema(file_part)
    if not fragment:
        return target_root, target_root
    return resolve_pointer(target_root, f"#{fragment}"), target_root


def _json_equal(a: Any, b: Any) -> bool:
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(
            _json_equal(x, y) for x, y in zip(a, b, strict=True)
        )
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        return set(a) == set(b) and all(_json_equal(a[k], b[k]) for k in a)
    return bool(a == b)


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        if isinstance(value, bool):
            return False
        if isinstance(value, int):
            return True
        return isinstance(value, float) and math.isfinite(value) and value.is_integer()
    if expected == "number":
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and (not isinstance(value, float) or math.isfinite(value))
        )
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, Mapping)
    return False


def clean_against_schema(
    value: Any,
    schema: Mapping[str, Any],
    *,
    root: Mapping[str, Any] | None = None,
    path: str = "value",
    strip_additional: bool = True,
) -> Any:
    """Validate `value` against `schema` and strip (or reject when `strip_additional=False`) disallowed keys."""
    active_root = schema if root is None else root
    if "$ref" in schema:
        target, target_root = _resolve_ref(schema["$ref"], active_root)
        return clean_against_schema(
            value,
            target,
            root=target_root,
            path=path,
            strip_additional=strip_additional,
        )

    allowed_types: tuple[str, ...] = ()
    if "type" in schema:
        allowed = schema["type"]
        allowed_types = (allowed,) if isinstance(allowed, str) else tuple(allowed)
        if not any(_matches_type(value, t) for t in allowed_types):
            raise SchemaValidationError(path, keyword="type")

    if "const" in schema and not _json_equal(value, schema["const"]):
        raise SchemaValidationError(path, keyword="const")

    if "enum" in schema and not any(_json_equal(value, item) for item in schema["enum"]):
        raise SchemaValidationError(path, keyword="enum")

    cleaned: Any = value
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            raise SchemaValidationError(path, keyword="minLength")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise SchemaValidationError(path, keyword="maxLength")
        if (
            "pattern" in schema
            and _compile_regex(schema["pattern"]).search(value) is None
        ):
            raise SchemaValidationError(path, keyword="pattern")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            raise SchemaValidationError(path, keyword="type")
        if "minimum" in schema and value < schema["minimum"]:
            raise SchemaValidationError(path, keyword="minimum")
        if "maximum" in schema and value > schema["maximum"]:
            raise SchemaValidationError(path, keyword="maximum")
        if (
            isinstance(value, float)
            and "integer" in allowed_types
            and "number" not in allowed_types
            and value.is_integer()
        ):
            cleaned = int(value)
    elif isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            raise SchemaValidationError(path, keyword="minItems")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise SchemaValidationError(path, keyword="maxItems")
        if schema.get("uniqueItems") is True:
            for i in range(len(value)):
                for j in range(i + 1, len(value)):
                    if _json_equal(value[i], value[j]):
                        raise SchemaValidationError(path, keyword="uniqueItems")
        item_schema = schema.get("items")
        if isinstance(item_schema, Mapping):
            cleaned = [
                clean_against_schema(
                    item,
                    item_schema,
                    root=active_root,
                    path=f"{path}[{i}]",
                    strip_additional=strip_additional,
                )
                for i, item in enumerate(value)
            ]
        else:
            cleaned = list(value)
    elif isinstance(value, Mapping):
        props = schema.get("properties")
        props_map = props if isinstance(props, Mapping) else {}
        additional = schema.get("additionalProperties", True)
        if additional is False and not strip_additional:
            unknown = sorted(str(k) for k in value if k not in props_map)
            if unknown:
                raise SchemaValidationError(
                    path,
                    keyword="additionalProperties",
                    unknown_keys=tuple(unknown),
                )
        if "maxProperties" in schema and len(value) > schema["maxProperties"]:
            raise SchemaValidationError(path, keyword="maxProperties")
        prop_names = schema.get("propertyNames")
        if isinstance(prop_names, Mapping):
            for key in value:
                clean_against_schema(
                    str(key),
                    prop_names,
                    root=active_root,
                    path=f"{path}.{key}",
                    strip_additional=strip_additional,
                )
        for req in schema.get("required", ()):
            if req not in value:
                raise SchemaValidationError(f"{path}.{req}", keyword="required")
        out: dict[str, Any] = {}
        for key, sub_schema in props_map.items():
            if key in value:
                out[key] = clean_against_schema(
                    value[key],
                    sub_schema,
                    root=active_root,
                    path=f"{path}.{key}",
                    strip_additional=strip_additional,
                )
        for key, item in value.items():
            if key in props_map:
                continue
            if additional is False:
                # Hook cleaning contract: strip extra properties rather than rejecting.
                continue
            if isinstance(additional, Mapping):
                out[str(key)] = clean_against_schema(
                    item,
                    additional,
                    root=active_root,
                    path=f"{path}.{key}",
                    strip_additional=strip_additional,
                )
            else:
                out[key] = item
        cleaned = out

    if "not" in schema:
        try:
            clean_against_schema(
                value,
                schema["not"],
                root=active_root,
                path=path,
                strip_additional=False,
            )
        except SchemaValidationError:
            pass
        else:
            raise SchemaValidationError(path, keyword="not")

    if "anyOf" in schema:
        for branch in schema["anyOf"]:
            try:
                cleaned = clean_against_schema(
                    cleaned,
                    branch,
                    root=active_root,
                    path=path,
                    strip_additional=strip_additional,
                )
                break
            except SchemaValidationError:
                continue
        else:
            raise SchemaValidationError(path, keyword="anyOf")

    if "oneOf" in schema:
        matching_branches: list[Mapping[str, Any]] = []
        for branch in schema["oneOf"]:
            try:
                clean_against_schema(
                    value,
                    branch,
                    root=active_root,
                    path=path,
                    strip_additional=False,
                )
            except SchemaValidationError:
                continue
            matching_branches.append(branch)
        if len(matching_branches) != 1:
            raise SchemaValidationError(path, keyword="oneOf")
        cleaned = clean_against_schema(
            cleaned,
            matching_branches[0],
            root=active_root,
            path=path,
            strip_additional=strip_additional,
        )

    if "allOf" in schema:
        for sub in schema["allOf"]:
            cleaned = clean_against_schema(
                cleaned,
                sub,
                root=active_root,
                path=path,
                strip_additional=strip_additional,
            )

    if "if" in schema:
        try:
            clean_against_schema(
                value,
                schema["if"],
                root=active_root,
                path=path,
                strip_additional=False,
            )
        except SchemaValidationError:
            if "else" in schema:
                cleaned = clean_against_schema(
                    cleaned,
                    schema["else"],
                    root=active_root,
                    path=path,
                    strip_additional=strip_additional,
                )
        else:
            if "then" in schema:
                cleaned = clean_against_schema(
                    cleaned,
                    schema["then"],
                    root=active_root,
                    path=path,
                    strip_additional=strip_additional,
                )

    return cleaned
