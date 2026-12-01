"""Plex library filters for tracks.

The server describes which filter fields and operators it supports in the
``Meta`` block of ``/library/sections/{key}/all?includeMeta=1``. This module
parses that description and compiles a rule tree such as::

    {"match": "all", "rules": [
        {"field": "album.genre", "operator": "=", "values": ["123"]},
        {"match": "any", "rules": [
            {"field": "album.year", "operator": ">>=", "values": ["1990"]},
            {"field": "track.userRating", "operator": ">>=", "values": ["8"]},
        ]},
    ]}

into the ordered query parameters Plex uses for advanced filters:
``push=1``, ``and=1`` / ``or=1`` between rules, and ``pop=1``. Each rule becomes
``<field><operator without its final "=">=<comma-separated values>``.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from typing import Any

SUPPORTED_TYPES = {"string", "integer", "date", "boolean", "tag"}
MAX_RULES = 50
MAX_DEPTH = 4
MAX_VALUES = 50

FilterParams = list[tuple[str, str]]

# Track fields Plex accepts but does not list in its Meta block (the same set
# python-plexapi adds). Label values come from the section's label list.
HIDDEN_TRACK_FIELDS = (
    ("track.duration", "Duration", "integer"),
    ("track.index", "Track Number", "integer"),
    ("track.ratingCount", "Rating Count", "integer"),
    ("track.lastRatedAt", "Track Last Rated", "date"),
    ("track.label", "Track Label", "tag"),
)
_SECTION_PATH = re.compile(r"(/library/sections/[0-9]+)/")

_RELATIVE_DATE = re.compile(r"-?\d+(mon|[smhdwy])")
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_NUMBER = re.compile(r"-?\d+(\.\d+)?")


class FilterError(ValueError):
    """A filter rule is malformed or not supported by this server."""


@dataclass(frozen=True, slots=True)
class FilterField:
    key: str
    title: str
    type: str
    sub_type: str | None
    choices_path: str | None


@dataclass(frozen=True, slots=True)
class FilterOperator:
    key: str
    title: str


@dataclass(frozen=True, slots=True)
class FilterSchema:
    fields: tuple[FilterField, ...]
    operators: dict[str, tuple[FilterOperator, ...]]

    def field(self, key: str) -> FilterField | None:
        return next((f for f in self.fields if f.key == key), None)

    def public(self) -> dict[str, Any]:
        """JSON for the page. Choice paths stay on the server."""
        used = {f.type for f in self.fields}
        return {
            "fields": [
                {"key": f.key, "title": f.title, "type": f.type, "sub_type": f.sub_type}
                for f in self.fields
            ],
            "operators": {
                t: [{"key": o.key, "title": o.title} for o in ops]
                for t, ops in self.operators.items()
                if t in used
            },
        }


def parse_filter_schema(root: ET.Element) -> FilterSchema:
    """Read the track filter fields and operators from a Plex ``Meta`` block."""
    meta = root.find("Meta")
    if meta is None:
        raise FilterError("This Plex server did not describe its library filters")

    types = {t.attrib.get("type"): t for t in meta.findall("Type")}
    track_type = types.get("track")
    if track_type is None:
        raise FilterError("This library does not support track filters")

    choice_paths = {
        (type_name, f.attrib["filter"]): f.attrib["key"]
        for type_name, type_node in types.items()
        for f in type_node.findall("Filter")
        if f.attrib.get("filter") and f.attrib.get("key", "").startswith("/library/sections/")
    }
    operators = {
        ft.attrib["type"]: tuple(
            FilterOperator(o.attrib["key"], o.attrib.get("title", o.attrib["key"]))
            for o in ft.findall("Operator")
            if o.attrib.get("key", "").endswith("=")
        )
        for ft in meta.findall("FieldType")
        if ft.attrib.get("type") in SUPPORTED_TYPES
    }

    fields: list[FilterField] = []
    for node in track_type.findall("Field"):
        key, field_type = node.attrib.get("key"), node.attrib.get("type")
        if not key or field_type not in operators or not operators[field_type]:
            continue
        choices_path = None
        if field_type == "tag":
            prefix, _, name = key.rpartition(".")
            choices_path = choice_paths.get((prefix or "track", name))
            if choices_path is None:
                continue  # no way to offer values for this tag field
        fields.append(
            FilterField(
                key=key,
                title=node.attrib.get("title", key),
                type=field_type,
                sub_type=node.attrib.get("subType"),
                choices_path=choices_path,
            )
        )
    section = _SECTION_PATH.match(track_type.attrib.get("key", ""))
    known = {f.key for f in fields}
    for key, title, field_type in HIDDEN_TRACK_FIELDS:
        if key in known or not operators.get(field_type):
            continue
        choices_path = None
        if field_type == "tag":
            if section is None:
                continue
            choices_path = f"{section[1]}/{key.split('.')[1]}?type=10"
        fields.append(FilterField(key, title, field_type, None, choices_path))
    return FilterSchema(fields=tuple(fields), operators=operators)


def compile_filters(tree: dict[str, Any] | None, schema: FilterSchema) -> FilterParams:
    """Validate a rule tree and return Plex query parameters, in order.

    ``None`` or a group without rules means "no filter".
    """
    if tree is None or not tree.get("rules"):
        return []
    counter = [0]
    return _compile_group(tree, schema, depth=1, counter=counter)


def _compile_group(
    group: Any, schema: FilterSchema, *, depth: int, counter: list[int]
) -> FilterParams:
    if depth > MAX_DEPTH:
        raise FilterError(f"Groups can be nested at most {MAX_DEPTH} levels deep")
    if not isinstance(group, dict) or group.get("match") not in {"all", "any"}:
        raise FilterError("Each group needs match set to 'all' or 'any'")
    rules = group.get("rules")
    if not isinstance(rules, list) or not rules:
        raise FilterError("Each group needs at least one rule")

    joiner = "and" if group["match"] == "all" else "or"
    params: FilterParams = [("push", "1")]
    for index, rule in enumerate(rules):
        if index:
            params.append((joiner, "1"))
        if isinstance(rule, dict) and "rules" in rule:
            params.extend(_compile_group(rule, schema, depth=depth + 1, counter=counter))
        else:
            counter[0] += 1
            if counter[0] > MAX_RULES:
                raise FilterError(f"Use at most {MAX_RULES} rules")
            params.append(_compile_rule(rule, schema))
    params.append(("pop", "1"))
    return params


def _compile_rule(rule: Any, schema: FilterSchema) -> tuple[str, str]:
    if not isinstance(rule, dict):
        raise FilterError("Each rule needs a field, an operator and a value")
    field = schema.field(str(rule.get("field", "")))
    if field is None:
        raise FilterError(f"Unknown filter field: {rule.get('field')!r}")
    operator = str(rule.get("operator", ""))
    if operator not in {o.key for o in schema.operators[field.type]}:
        raise FilterError(f"Operator {operator!r} is not available for {field.title}")
    values = rule.get("values")
    if not isinstance(values, list) or not values or len(values) > MAX_VALUES:
        raise FilterError(f"{field.title} needs a value")
    cleaned = [_clean_value(field, str(value).strip()) for value in values]
    return field.key + operator[:-1], ",".join(cleaned)


def _clean_value(field: FilterField, value: str) -> str:
    if not value or len(value) > 200:
        raise FilterError(f"{field.title} needs a value")
    if field.type == "integer" and not _NUMBER.fullmatch(value):
        raise FilterError(f"{field.title} must be a number")
    if field.type == "boolean" and value not in {"0", "1"}:
        raise FilterError(f"{field.title} must be yes or no")
    if field.type == "date":
        if _RELATIVE_DATE.fullmatch(value):
            return "-" + value.lstrip("-")
        if _ISO_DATE.fullmatch(value):
            try:
                return str(int(datetime.strptime(value, "%Y-%m-%d").timestamp()))
            except ValueError as exc:
                raise FilterError(f"{field.title}: {value} is not a valid date") from exc
        raise FilterError(f"{field.title} must be a date like 2024-05-31 or a period like 30d")
    return value
