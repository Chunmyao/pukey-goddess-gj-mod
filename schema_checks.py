"""Test-only checks for the pinned GameJack schema, using only the stdlib.

The SDK's optional validator is a no-op without its dev extras. Implement the
precise subset used by this schema and reject unknown keywords on SDK upgrades.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from importlib.resources import files
from pathlib import Path

from gamejack import GameJackServer, validate_v10_frame

PROTOCOL = Path(__file__).resolve().parent.parent / "gamejack-protocol"
SPEC = PROTOCOL / "spec/gamejack-1.0.schema.json"
BUNDLED = files("gamejack").joinpath("schemas/gamejack-1.0.schema.json").read_bytes()
if SPEC.is_file() and SPEC.read_bytes() != BUNDLED:
    raise AssertionError("GameJack SDK and sibling spec must be identical")
SCHEMA = json.loads(SPEC.read_bytes() if SPEC.is_file() else BUNDLED)
TYPES = {"string": (str,), "array": (list,), "object": (dict,), "null": (type(None),),
         "boolean": (bool,), "integer": (int,), "number": (int, float)}
KEYWORDS = set("""
    $schema $id title description default $ref $defs type properties required
    additionalProperties minLength maxLength pattern enum const minimum items
    minItems uniqueItems allOf oneOf anyOf not if then
""".split())


def _check_keywords(schema):
    if isinstance(schema, bool):
        return
    unknown = schema.keys() - KEYWORDS
    if unknown:
        raise AssertionError(f"Update the offline validator for {unknown}")
    for k in ("$defs", "properties"):
        for child in schema.get(k, {}).values():
            _check_keywords(child)
    for k in ("additionalProperties", "items", "not", "if", "then"):
        if k in schema:
            _check_keywords(schema[k])
    for k in ("anyOf", "allOf", "oneOf"):
        for child in schema.get(k, []):
            _check_keywords(child)


_check_keywords(SCHEMA)


def _matches(x, rule):
    if type(rule) is bool:
        return rule
    if "$ref" in rule:
        ref = rule["$ref"]
        if not ref.startswith("#/$defs/"):
            raise AssertionError("Unexpected external schema reference")
        if not _matches(x, SCHEMA["$defs"][ref.split("/")[-1]]):
            return False
    if "const" in rule and x != rule["const"]:
        return False
    if "type" in rule:
        types = rule["type"]
        if not any(type(x) in TYPES[t] for t in ([types] if isinstance(types, str) else types)):
            return False
    if "enum" in rule and x not in rule["enum"]:
        return False
    if type(x) is dict:
        if any(k not in x for k in rule.get("required", [])):
            return False
        props = rule.get("properties", {})
        extra = rule.get("additionalProperties", True)
        if not all(_matches(v, props.get(k, extra)) for k, v in x.items()):
            return False
    if type(x) is list:
        if len(x) < rule.get("minItems", 0):
            return False
        if rule.get("uniqueItems"):
            # The only uniqueItems schema here is for scalar enum values.
            keys = {(type(v) is bool, v) for v in x if type(v) in (str, int, float, bool)}
            if len(keys) != len(x):
                return False
        if "items" in rule and not all(_matches(v, rule["items"]) for v in x):
            return False
    if type(x) is str:
        if not rule.get("minLength", 0) <= len(x) <= rule.get("maxLength", len(x)):
            return False
        if "pattern" in rule and not re.search(rule["pattern"], x):
            return False
    if type(x) in (int, float) and "minimum" in rule and x < rule["minimum"]:
        return False
    if "not" in rule and _matches(x, rule["not"]):
        return False
    if "if" in rule and _matches(x, rule["if"]) and not _matches(x, rule["then"]):
        return False
    if "oneOf" in rule and sum(_matches(x, r) for r in rule["oneOf"]) != 1:
        return False
    if "anyOf" in rule and not any(_matches(x, r) for r in rule["anyOf"]):
        return False
    return all(_matches(x, r) for r in rule.get("allOf", []))


counts = Counter()
failures = []


def _check_player_or_public(value):
    if type(value) is list:
        for item in value:
            _check_player_or_public(item)
    if type(value) is dict:
        for key, item in value.items():
            if (key in {"seed", "thought", "thoughts", "intent", "intents", "token", "rules",
                        "god_view", "true_drink", "true_soul_id", "revealed", "bartender_drink", "api_key"}
                    or key.startswith(("debug_", "omniscient_", "_internal_")) or key.endswith("_token")):
                raise AssertionError(f"Forbidden live field: {key}")
            _check_player_or_public(item)


def validate(message, kind=None, *, public_notes=False):
    payload = json.loads(json.dumps(message, allow_nan=False))
    actual = payload.get("type")
    if (kind and actual != kind) or not _matches(payload, SCHEMA):
        raise AssertionError(f"Schema mismatch: {actual!r} (expected {kind or 'v1.0 message'})")
    if actual == "frame":
        validate_v10_frame(payload)
        if payload.get("role") != "spectator":
            _check_player_or_public(payload)
        elif payload.get("view", "public") == "public":
            # Only the two SDK-defined top-level maps may be made public.
            # Validate the original, unmodified frame against the schema above.
            allowed = {"thoughts", "intents"} if public_notes else set()
            _check_player_or_public({k: v for k, v in payload.items() if k not in allowed})
    elif actual == "replay":
        for entry in payload["history"]:
            if entry.get("type") == "frame":
                validate(entry, "frame", public_notes=public_notes)
    counts[actual] += 1
    return message


def install_wire_checks():
    """Check every SDK send, including replies not consumed by a particular test."""
    original = GameJackServer._send_json
    if getattr(original, "checked", False):
        return

    async def checked(server, ws, payload):
        try:
            validate(payload, public_notes=server.expose_thoughts == "public")
        except Exception as exc:
            # SDK fanout gathers exceptions. Fail the suite even for discarded sends.
            failures.append(str(exc))
            raise
        return await original(server, ws, payload)

    checked.checked = True
    GameJackServer._send_json = checked
