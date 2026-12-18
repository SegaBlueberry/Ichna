#!/usr/bin/env python3
"""Dependency-free validator for Ichna's published JSON Schemas.

The supported keyword subset is small and audited: ``audit()`` fails if a schema
uses a keyword this module does not implement, so a contract cannot silently
outgrow its validator. Only local ``#/$defs/...`` references are resolved;
remote ``$ref`` requires network access and is refused. The subset covers the
shipped schemas and configuration files using only the standard library.

API:
    Invalid                      -- a contract violation, message names the path
    validate(value, schema, root, path='$')
    audit(schema)                -- raise AssertionError on unsupported keywords
    load_schema(path)            -- parse a schema document
"""
import json
import re

ANNOTATIONS = {"$schema", "$id", "title", "description", "$comment", "default"}
VALIDATION = {
    "$defs", "$ref", "type", "const", "enum", "required", "properties",
    "additionalProperties", "items", "minItems", "maxItems", "minLength",
    "maxLength", "pattern", "minimum", "maximum", "oneOf", "allOf", "if", "then",
}
SUPPORTED = ANNOTATIONS | VALIDATION
CONTAINERS = {"items", "if", "then", "additionalProperties"}
TYPES = {"object", "array", "string", "integer", "number", "boolean", "null"}


class Invalid(AssertionError):
    """A contract violation; the message names the failing path."""


def _type_ok(value, name):
    if name == "object":
        return isinstance(value, dict)
    if name == "array":
        return isinstance(value, list)
    if name == "string":
        return isinstance(value, str)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "null":
        return value is None
    raise AssertionError("unsupported type " + name)


def resolve_ref(schema, root):
    ref = schema["$ref"]
    if not ref.startswith("#/$defs/"):
        raise AssertionError("only local $defs refs are supported: " + ref)
    name = ref[len("#/$defs/"):]
    if name not in root.get("$defs", {}):
        raise AssertionError("unresolved $ref: " + ref)
    return root["$defs"][name]


def validate(value, schema, root, path="$"):
    """Raise Invalid when value does not satisfy schema."""
    if "$ref" in schema:
        validate(value, resolve_ref(schema, root), root, path)
    if "type" in schema:
        names = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_type_ok(value, name) for name in names):
            raise Invalid(f"{path}: expected {names}, got {type(value).__name__}")
    if "const" in schema and value != schema["const"]:
        raise Invalid(f"{path}: expected {schema['const']!r}, got {value!r}")
    if "enum" in schema and value not in schema["enum"]:
        raise Invalid(f"{path}: {value!r} is not one of {schema['enum']}")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            raise Invalid(f"{path}: shorter than minLength")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise Invalid(f"{path}: longer than maxLength")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            raise Invalid(f"{path}: {value!r} does not match {schema['pattern']}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise Invalid(f"{path}: below minimum")
        if "maximum" in schema and value > schema["maximum"]:
            raise Invalid(f"{path}: above maximum")
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                raise Invalid(f"{path}: missing required {key!r}")
        properties = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            extra = sorted(set(value) - set(properties))
            if extra:
                raise Invalid(f"{path}: unexpected properties {extra}")
        for key, subschema in properties.items():
            if key in value:
                validate(value[key], subschema, root, f"{path}.{key}")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            raise Invalid(f"{path}: fewer than minItems")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise Invalid(f"{path}: more than maxItems")
        if "items" in schema:
            for index, item in enumerate(value):
                validate(item, schema["items"], root, f"{path}[{index}]")
    if "oneOf" in schema:
        matches = 0
        for subschema in schema["oneOf"]:
            try:
                validate(value, subschema, root, path)
            except Invalid:
                continue
            matches += 1
        if matches != 1:
            raise Invalid(f"{path}: matched {matches} oneOf branches, expected 1")
    for subschema in schema.get("allOf", []):
        validate(value, subschema, root, path)
    if "if" in schema:
        try:
            validate(value, schema["if"], root, path)
        except Invalid:
            pass
        else:
            if "then" in schema:
                validate(value, schema["then"], root, path)


def walk(schema, visit):
    """Call visit() on every schema object (not on property-name maps)."""
    visit(schema)
    for key, value in schema.items():
        if key in ("properties", "$defs"):
            for subschema in value.values():
                walk(subschema, visit)
        elif key in CONTAINERS and isinstance(value, dict):
            walk(value, visit)
        elif key in ("oneOf", "allOf", "anyOf"):
            for subschema in value:
                walk(subschema, visit)


def audit(schema):
    """Raise AssertionError if the schema uses unsupported or broken constructs."""
    def check(node):
        unknown = set(node) - SUPPORTED
        if unknown:
            raise AssertionError(f"unsupported keywords: {sorted(unknown)}")
        if "type" in node:
            names = node["type"] if isinstance(node["type"], list) else [node["type"]]
            for name in names:
                if name not in TYPES:
                    raise AssertionError(f"unsupported type: {name}")
        if "$ref" in node:
            resolve_ref(node, schema)

    walk(schema, check)
    return schema


def load_schema(path):
    with open(path, encoding="utf-8") as stream:
        return audit(json.load(stream))
