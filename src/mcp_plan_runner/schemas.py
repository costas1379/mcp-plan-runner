"""Output schemas learned from real results, for tools that do not declare one.

A learned schema holds JSON types and confirmed field names, never values:

- A key becomes a field name only when it is seen in MIN_SEEN different results. A result
  that is the same as a recent one (in this runner process) does not count again. Until then
  the cache keeps only a hash of the key and a count. Real field names repeat in every
  result; most data used as keys does not. Stable names used as keys (users, categories)
  do repeat, and are then stored like field names.
- An object is stored as a map (no key names at all) when a key does not look like a field
  name (emails, dates, long or sentence-like keys, two or more digits), or when three or
  more keys hold objects of the same shape (for example customer names as keys), or when
  more than MAX_PENDING different keys are waiting to be confirmed.
- The hash hides a pending key from someone who reads the file, not from someone who
  guesses the key and hashes it.

Field names still come from tool results, which can hold untrusted text: a hostile source
that repeats the same short key in MIN_SEEN results can get it into the schema.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
from typing import Any

log = logging.getLogger(__name__)

MIN_SEEN = 3  # different results a key must appear in before its name is stored
RECENT = 50  # fingerprints of recent results per tool: the same result again does not count
FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_\-]{0,31}")
MAX_PENDING = 50  # more unconfirmed keys in one object: it is a map (keys are data)
MAX_SEPARATORS = 3  # '_' and '-' in one key; more looks like a sentence
MAX_DEPTH = 8  # deeper values are stored as {} (any)
MAX_FIELDS = 200  # an object with more keys is stored as a map
MAX_ITEMS = 50  # array items (and map values) looked at per result
MAX_SCHEMA_BYTES = 20_000  # a larger learned schema is cut to fewer levels


def default_path() -> str:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(base, "mcp-plan-runner", "schemas.json")


# --- one result -> a "fresh" schema; its objects keep their key names in "new" (memory only) ---

def infer(value: Any, depth: int = 0) -> dict[str, Any]:
    if depth >= MAX_DEPTH:
        return {}
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "boolean"}
    if isinstance(value, int):
        return {"type": "integer"}
    if isinstance(value, float):
        return {"type": "number"}
    if isinstance(value, str):
        return {"type": "string"}
    if isinstance(value, list):
        items: dict[str, Any] = {}
        for v in value[:MAX_ITEMS]:
            items = _union(items, infer(v, depth + 1))
        return {"type": "array", "items": items}
    if isinstance(value, dict):
        if len(value) > MAX_FIELDS or not all(_field_like(k) for k in value):
            return _map([infer(v, depth + 1) for v in list(value.values())[:MAX_ITEMS]])
        new = {k: infer(v, depth + 1) for k, v in value.items()}
        shapes = list(new.values())
        if len(shapes) >= 3 and shapes[0].get("type") == "object" and all(s == shapes[0] for s in shapes):
            return _map(shapes)
        return {"type": "object", "new": new}
    return {}


def _field_like(k: Any) -> bool:
    return (isinstance(k, str) and FIELD.fullmatch(k) is not None
            and sum(c.isdigit() for c in k) < 2 and sum(c in "_-" for c in k) <= MAX_SEPARATORS)


def _map(values: list[dict[str, Any]]) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    for v in values:
        extra = _union(extra, v)
    return {"type": "object", "additionalProperties": extra}


def _alts(s: dict[str, Any]) -> list[dict[str, Any]]:
    return list(s["anyOf"]) if "anyOf" in s else [s]


def _union(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """Two fresh schemas from the same result (array items, map values): no counting."""
    if not a:
        return b
    if not b or a == b:
        return a
    out: list[dict[str, Any]] = []
    for alt in _alts(a) + _alts(b):
        for i, have in enumerate(out):
            if have.get("type") == alt.get("type"):
                out[i] = _union_same(have, alt)
                break
        else:
            out.append(alt)
    return out[0] if len(out) == 1 else {"anyOf": out}


def _union_same(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    if a.get("type") == "array":
        return {"type": "array", "items": _union(a.get("items", {}), b.get("items", {}))}
    if a.get("type") != "object":
        return a
    if "additionalProperties" in a or "additionalProperties" in b:  # a map wins over fields
        extra: dict[str, Any] = {}
        for x in (a, b):
            for v in [x.get("additionalProperties", {}), *x.get("new", {}).values()]:
                extra = _union(extra, v)
        return {"type": "object", "additionalProperties": extra}
    na, nb = a.get("new", {}), b.get("new", {})
    return {"type": "object", "new": {k: _union(na.get(k, {}), nb.get(k, {})) for k in {**na, **nb}}}


# --- stored schema + one fresh result -> stored schema; this is where keys are counted ---
# A stored schema never holds a fresh "new" part: every key name in it is confirmed.

def _learn(stored: dict[str, Any], fresh: dict[str, Any]) -> dict[str, Any]:
    if not fresh:
        return stored
    alts = _alts(stored) if stored else []
    for f in _alts(fresh):
        for i, s in enumerate(alts):
            if s.get("type") == f.get("type"):
                alts[i] = _learn_same(s, f)
                break
        else:
            alts.append(_learn_same({"type": f["type"]} if "type" in f else {}, f))
    return alts[0] if len(alts) == 1 else {"anyOf": alts}


def _learn_same(s: dict[str, Any], f: dict[str, Any]) -> dict[str, Any]:
    t = s.get("type")
    if t == "array":
        return {"type": "array", "items": _learn(s.get("items", {}), f.get("items", {}))}
    if t != "object":
        return {"type": t} if t else {}
    if "additionalProperties" in s or "additionalProperties" in f:  # a map wins over fields
        fresh_values = _map([f.get("additionalProperties", {}), *f.get("new", {}).values()])
        base = s.get("additionalProperties", {})
        return {"type": "object", "additionalProperties": _learn(base, fresh_values["additionalProperties"])}
    props = dict(s.get("properties", {}))
    pending = {h: dict(p) for h, p in s.get("pending", {}).items()}
    for key, child in f.get("new", {}).items():
        if key in props:
            props[key] = _learn(props[key], child)
            continue
        h = _hash(key)
        old = pending.get(h, {"n": 0, "schema": {}})
        p = {"n": old["n"] + 1, "schema": _learn(old["schema"], child)}
        if p["n"] >= MIN_SEEN:
            props[key] = p["schema"]
            pending.pop(h, None)
        else:
            pending[h] = p
    if len(pending) > MAX_PENDING:
        return {"type": "object", "additionalProperties": {}}
    out: dict[str, Any] = {"type": "object", "properties": props}
    if pending:
        out["pending"] = pending
    return out


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:16]


# --- what the model sees, and size limits ---

def public(stored: dict[str, Any]) -> dict[str, Any]:
    """The stored schema without the pending (unconfirmed) keys."""
    if "anyOf" in stored:
        return {"anyOf": [public(a) for a in stored["anyOf"]]}
    out = {k: v for k, v in stored.items() if k != "pending"}
    if "properties" in stored:
        out["properties"] = {k: public(v) for k, v in stored["properties"].items()}
    for key in ("items", "additionalProperties"):
        if key in stored:
            out[key] = public(stored[key])
    return out


def _cut(schema: dict[str, Any], levels: int) -> dict[str, Any]:
    """The schema with everything below `levels` nesting levels replaced by its type only."""
    if "anyOf" in schema:
        return {"anyOf": [_cut(a, levels) for a in schema["anyOf"]]}
    if levels <= 0:
        return {"type": schema["type"]} if "type" in schema else {}
    out = dict(schema)
    if "properties" in schema:
        out["properties"] = {k: _cut(v, levels - 1) for k, v in schema["properties"].items()}
    if "pending" in schema:
        out["pending"] = {h: {"n": p["n"], "schema": _cut(p["schema"], levels - 1)}
                          for h, p in schema["pending"].items()}
    for key in ("items", "additionalProperties"):
        if key in schema:
            out[key] = _cut(schema[key], levels - 1)
    return out


def _fit(schema: dict[str, Any]) -> dict[str, Any]:
    for levels in range(MAX_DEPTH, -1, -1):
        cut = _cut(schema, levels)
        if len(json.dumps(cut)) <= MAX_SCHEMA_BYTES:
            return cut
    return {}


def input_hash(input_schema: Any) -> str:
    """Changes when the tool's input schema changes; an old learned schema is then dropped."""
    return hashlib.sha256(json.dumps(input_schema, sort_keys=True).encode()).hexdigest()[:16]


class SchemaCache:
    """Learned output schemas, keyed by 'server.tool', kept in one JSON file (mode 0600)."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.entries = self._read()
        self.recent: dict[str, list[str]] = {}  # per tool, in memory only

    def _read(self) -> dict[str, dict[str, Any]]:
        try:
            with open(self.path) as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, RecursionError) as e:  # a broken cache must not stop the runner
            log.warning("schema cache %s not read: %s", self.path, e)
            return {}
        if not isinstance(data, dict):
            return {}
        return {k: v for k, v in data.items() if isinstance(v, dict) and isinstance(v.get("schema"), dict)}

    def _stored(self, full_name: str, input_schema: Any) -> dict[str, Any]:
        e = self.entries.get(full_name)
        return e["schema"] if e and e.get("input") == input_hash(input_schema) else {}

    def get(self, full_name: str, input_schema: Any) -> dict[str, Any] | None:
        """The learned schema as the model sees it, or None when nothing is confirmed yet."""
        try:
            shown = public(self._stored(full_name, input_schema))
        except (KeyError, TypeError, AttributeError, RecursionError):  # a damaged entry
            return None
        return shown or None

    def observe(self, full_name: str, input_schema: Any, value: Any) -> None:
        """Count one result into the tool's schema; write the file only when it changed."""
        try:
            fingerprint = hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()
        except (ValueError, TypeError, RecursionError):
            return
        recent = self.recent.setdefault(full_name, [])
        if fingerprint in recent:
            return
        recent.append(fingerprint)
        del recent[:-RECENT]
        old = self._stored(full_name, input_schema)
        fresh = infer(value)
        try:
            new = _fit(_learn(old, fresh))
        except (KeyError, TypeError, AttributeError, RecursionError):  # a damaged or old entry: start again
            new = _fit(_learn({}, fresh))
        if new == old:
            return
        self.entries[full_name] = {"input": input_hash(input_schema), "schema": new}
        # Another runner process may have written since we read: keep its other tools.
        for name, e in self._read().items():
            self.entries.setdefault(name, e)
        self._save()

    def _save(self) -> None:
        tmp = None
        try:
            folder = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(folder, mode=0o700, exist_ok=True)
            os.chmod(folder, 0o700)  # also a folder made before with a looser mode
            fd, tmp = tempfile.mkstemp(dir=folder, prefix=".schemas-")  # mkstemp makes it 0600
            with os.fdopen(fd, "w") as f:
                json.dump(self.entries, f, indent=1, sort_keys=True)
            os.replace(tmp, self.path)
            tmp = None
        except (OSError, ValueError, TypeError, RecursionError) as e:
            log.warning("schema cache %s not written: %s", self.path, e)
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
