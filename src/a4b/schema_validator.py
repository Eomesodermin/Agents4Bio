"""Strict JSON Schema (Draft 2020-12 subset) validator for all Agents-for-Biology YAML/JSON records."""

from __future__ import annotations

import json
import math
from pathlib import Path
import re
from typing import Any, Callable


def _matches_type(val: Any, expected: str) -> bool:
    if expected == "null":
        return val is None
    if expected == "boolean":
        return isinstance(val, bool)
    if expected == "integer":
        return isinstance(val, int) and not isinstance(val, bool)
    if expected == "number":
        return isinstance(val, (int, float)) and not isinstance(val, bool)
    if expected == "string":
        return isinstance(val, str)
    if expected == "array":
        return isinstance(val, list)
    if expected == "object":
        return isinstance(val, dict)
    return True


def validate_against_schema(instance: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """Recursively validate a parsed YAML/JSON object against a schema/v0.1/*.schema.json definition."""
    errors: list[str] = []

    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: expected constant {schema['const']!r}, got {instance!r}")
        return errors

    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: value {instance!r} not in allowed enum {schema['enum']}")
        return errors

    if "type" in schema:
        allowed_types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_matches_type(instance, t) for t in allowed_types):
            errors.append(f"{path}: value {instance!r} does not match expected type(s) {allowed_types}")
            return errors

    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            errors.append(f"{path}: string shorter than minLength={schema['minLength']}")
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            errors.append(f"{path}: string exceeds maxLength={schema['maxLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], instance):
            errors.append(f"{path}: string {instance!r} does not match pattern {schema['pattern']!r}")

    elif isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            errors.append(f"{path}: {instance} < minimum {schema['minimum']}")
        if "maximum" in schema and instance > schema["maximum"]:
            errors.append(f"{path}: {instance} > maximum {schema['maximum']}")

    elif isinstance(instance, list):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            errors.append(f"{path}: array has {len(instance)} items, minItems={schema['minItems']}")
        if "items" in schema:
            item_schema = schema["items"]
            for idx, elem in enumerate(instance):
                errors.extend(validate_against_schema(elem, item_schema, f"{path}[{idx}]"))

    elif isinstance(instance, dict):
        req = schema.get("required", [])
        for rkey in req:
            if rkey not in instance:
                errors.append(f"{path}: missing required property '{rkey}'")

        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            extra = set(instance.keys()) - set(props.keys())
            if extra:
                errors.append(f"{path}: disallowed additional properties {sorted(extra)}")

        for key, val in instance.items():
            if key in props:
                errors.extend(validate_against_schema(val, props[key], f"{path}.{key}"))

    if "allOf" in schema:
        for sub_schema in schema["allOf"]:
            errors.extend(validate_against_schema(instance, sub_schema, path))

    if "not" in schema:
        if not validate_against_schema(instance, schema["not"], path):
            errors.append(f"{path}: value must not match disallowed subschema")

    if "if" in schema:
        if not validate_against_schema(instance, schema["if"], path):
            if "then" in schema:
                errors.extend(validate_against_schema(instance, schema["then"], path))
        elif "else" in schema:
            errors.extend(validate_against_schema(instance, schema["else"], path))

    return errors


def load_and_validate(data: Any, schema_filename: str, repo_root: Path) -> list[str]:
    schema_path = repo_root / "schema" / "v0.1" / schema_filename
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    return validate_against_schema(data, schema)


_FAST_SUPPORTED_KEYWORDS = frozenset({
    "$schema", "$id", "$defs", "title", "description", "default", "x-reason",
    "$ref", "type", "const", "enum", "required", "properties", "additionalProperties",
    "dependentRequired", "minProperties", "maxProperties",
    "items", "minItems", "maxItems", "uniqueItems",
    "minLength", "maxLength", "pattern",
    "minimum", "maximum",
    "allOf", "anyOf", "oneOf", "not", "if", "then", "else",
})


def _json_equal(a: Any, b: Any) -> bool:
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    if type(a) is not type(b) and not (isinstance(a, (int, float)) and isinstance(b, (int, float))):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_json_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_json_equal(a[k], b[k]) for k in a)
    return a == b


def compile_fast_schema_check(validator: Any, *, finite_numbers: bool = False) -> Callable[[Any], bool]:
    """Compile a Draft 2020-12 ``jsonschema`` validator into a fast boolean predicate.

    Unsupported keywords (e.g. ``unevaluatedProperties``) delegate that subschema node to
    ``validator.evolve(schema=...).is_valid``. Callers use this as a valid-fast-path and fall
    back to ``validator.iter_errors(doc)`` when it returns ``False``.
    """
    from referencing import Resource
    from referencing.jsonschema import DRAFT202012

    cache: dict[tuple[int, str], Callable[[Any], bool]] = {}
    exact_cache: dict[tuple[int, str], bool] = {}

    def _is_exact_subschema(schema: Any, resolver: Any, seen: set[tuple[int, str]] | None = None) -> bool:
        if schema is True or schema is False:
            return True
        if not isinstance(schema, dict) or not set(schema).issubset(_FAST_SUPPORTED_KEYWORDS):
            return False
        if "$id" in schema:
            resolver = resolver.in_subresource(
                Resource.from_contents(schema, default_specification=DRAFT202012)
            )
        key = (id(schema), getattr(resolver, "_base_uri", ""))
        cached = exact_cache.get(key)
        if cached is not None:
            return cached
        if seen is None:
            seen = set()
        if key in seen:
            return True
        seen.add(key)
        res_ok = True
        if "minimum" in schema or "maximum" in schema or "uniqueItems" in schema:
            res_ok = False
        if res_ok and "const" in schema:
            cv = schema["const"]
            if not (cv is None or isinstance(cv, (str, bool, int))):
                res_ok = False
        if res_ok and "enum" in schema:
            if not all(ev is None or isinstance(ev, (str, bool, int)) for ev in schema["enum"]):
                res_ok = False
        if res_ok and "type" in schema:
            tv = schema["type"]
            tlist = tv if isinstance(tv, list) else [tv]
            if any(t in ("integer", "number") for t in tlist):
                res_ok = False
        if res_ok and "$ref" in schema:
            target = resolver.lookup(schema["$ref"])
            if not _is_exact_subschema(target.contents, target.resolver, seen):
                res_ok = False
        if res_ok:
            for subk in ("items", "additionalProperties", "not", "if", "then", "else"):
                if subk in schema and not isinstance(schema[subk], bool):
                    if not _is_exact_subschema(schema[subk], resolver, seen):
                        res_ok = False
                        break
        if res_ok and "properties" in schema:
            for sub in schema["properties"].values():
                if not _is_exact_subschema(sub, resolver, seen):
                    res_ok = False
                    break
        if res_ok:
            for listk in ("allOf", "anyOf", "oneOf"):
                if listk in schema:
                    if not all(_is_exact_subschema(sub, resolver, seen) for sub in schema[listk]):
                        res_ok = False
                        break
        seen.remove(key)
        exact_cache[key] = res_ok
        return res_ok

    def _compile_node(schema: Any, resolver: Any) -> Callable[[Any], bool]:
        if schema is True:
            return lambda _x: True
        if schema is False:
            return lambda _x: False
        if not isinstance(schema, dict) or not set(schema).issubset(_FAST_SUPPORTED_KEYWORDS):
            sub_v = validator.evolve(schema=schema)
            return sub_v.is_valid
        if "$id" in schema:
            resolver = resolver.in_subresource(
                Resource.from_contents(schema, default_specification=DRAFT202012)
            )
        key = (id(schema), getattr(resolver, "_base_uri", ""))
        if key in cache:
            return cache[key]
        holder: list[Callable[[Any], bool] | None] = [None]
        cache[key] = lambda x, h=holder: h[0](x)  # type: ignore[misc]

        checks: list[Callable[[Any], bool]] = []
        if "$ref" in schema:
            res = resolver.lookup(schema["$ref"])
            checks.append(_compile_node(res.contents, res.resolver))
        if "const" in schema:
            cval = schema["const"]
            if isinstance(cval, str):
                checks.append(lambda x, c=cval: type(x) is str and x == c)
            elif isinstance(cval, bool):
                checks.append(lambda x, c=cval: x is c)
            else:
                checks.append(lambda x, c=cval: _json_equal(x, c))
        if "enum" in schema:
            evals = schema["enum"]
            if all(isinstance(v, str) for v in evals):
                eset = frozenset(evals)
                checks.append(lambda x, s=eset: isinstance(x, str) and x in s)
            else:
                checks.append(lambda x, es=evals: any(_json_equal(x, e) for e in es))
        if "type" in schema:
            tval = schema["type"]
            tlist = tval if isinstance(tval, list) else [tval]
            if tlist == ["string"]:
                checks.append(lambda x: isinstance(x, str))
            elif tlist == ["object"]:
                checks.append(lambda x: isinstance(x, dict))
            elif tlist == ["array"]:
                checks.append(lambda x: isinstance(x, list))
            elif tlist == ["boolean"]:
                checks.append(lambda x: isinstance(x, bool))
            elif tlist == ["integer"]:
                checks.append(
                    lambda x: (isinstance(x, int) and not isinstance(x, bool))
                    or (isinstance(x, float) and x.is_integer())
                )
            elif tlist == ["number"]:
                if finite_numbers:
                    checks.append(
                        lambda x: isinstance(x, (int, float))
                        and not isinstance(x, bool)
                        and (not isinstance(x, float) or math.isfinite(x))
                    )
                else:
                    checks.append(lambda x: isinstance(x, (int, float)) and not isinstance(x, bool))
            else:
                tset = frozenset(tlist)

                def _check_type(x: Any, ts: frozenset[str] = tset, fin: bool = finite_numbers) -> bool:
                    if x is None:
                        return "null" in ts
                    if isinstance(x, bool):
                        return "boolean" in ts
                    if isinstance(x, int):
                        return "integer" in ts or "number" in ts
                    if isinstance(x, float):
                        if "number" in ts:
                            return not fin or math.isfinite(x)
                        return "integer" in ts and x.is_integer()
                    if isinstance(x, str):
                        return "string" in ts
                    if isinstance(x, list):
                        return "array" in ts
                    if isinstance(x, dict):
                        return "object" in ts
                    return False

                checks.append(_check_type)

        if "minLength" in schema or "maxLength" in schema or "pattern" in schema:
            min_l = schema.get("minLength")
            max_l = schema.get("maxLength")
            pat = re.compile(schema["pattern"]) if "pattern" in schema else None

            def _check_str(x: Any, lo: int | None = min_l, hi: int | None = max_l, p: re.Pattern[str] | None = pat) -> bool:
                if not isinstance(x, str):
                    return True
                if lo is not None and len(x) < lo:
                    return False
                if hi is not None and len(x) > hi:
                    return False
                if p is not None and p.search(x) is None:
                    return False
                return True

            checks.append(_check_str)

        if "minimum" in schema or "maximum" in schema:
            lo = schema.get("minimum")
            hi = schema.get("maximum")

            def _check_num(x: Any, lo_v: Any = lo, hi_v: Any = hi) -> bool:
                if isinstance(x, bool) or not isinstance(x, (int, float)):
                    return True
                if isinstance(x, float) and math.isnan(x):
                    return True
                if lo_v is not None and not (x >= lo_v):
                    return False
                if hi_v is not None and not (x <= hi_v):
                    return False
                return True

            checks.append(_check_num)

        if "minItems" in schema or "maxItems" in schema or "uniqueItems" in schema or "items" in schema:
            lo_i = schema.get("minItems")
            hi_i = schema.get("maxItems")
            uniq = schema.get("uniqueItems") is True
            it_fn = _compile_node(schema["items"], resolver) if "items" in schema else None

            def _check_arr(
                x: Any,
                lo: int | None = lo_i,
                hi: int | None = hi_i,
                u: bool = uniq,
                it: Callable[[Any], bool] | None = it_fn,
            ) -> bool:
                if not isinstance(x, list):
                    return True
                n = len(x)
                if lo is not None and n < lo:
                    return False
                if hi is not None and n > hi:
                    return False
                if u and n > 1:
                    seen_s: set[tuple[Any, Any]] = set()
                    for i, a in enumerate(x):
                        if a is None:
                            k: tuple[Any, Any] = ("null", None)
                        elif isinstance(a, bool):
                            k = ("bool", a)
                        elif isinstance(a, str):
                            k = ("str", a)
                        elif isinstance(a, int):
                            k = ("num", a)
                        elif isinstance(a, float) and not math.isnan(a):
                            k = ("num", a)
                        else:
                            for b in x[:i]:
                                if _json_equal(a, b):
                                    return False
                            continue
                        if k in seen_s:
                            return False
                        seen_s.add(k)
                if it is not None:
                    for el in x:
                        if not it(el):
                            return False
                return True

            checks.append(_check_arr)

        if any(
            k in schema
            for k in ("required", "properties", "additionalProperties", "dependentRequired", "minProperties", "maxProperties")
        ):
            req = tuple(schema.get("required", ()))
            props = {k: _compile_node(v, resolver) for k, v in schema.get("properties", {}).items()}
            addp = schema.get("additionalProperties", True)
            addp_fn = None if isinstance(addp, bool) else _compile_node(addp, resolver)
            addp_false = addp is False
            dep_req = {k: tuple(v) for k, v in schema.get("dependentRequired", {}).items()}
            min_p = schema.get("minProperties")
            max_p = schema.get("maxProperties")

            def _check_obj(
                x: Any,
                req_k: tuple[str, ...] = req,
                prop_m: dict[str, Callable[[Any], bool]] = props,
                ap_false: bool = addp_false,
                ap_fn: Callable[[Any], bool] | None = addp_fn,
                dep_m: dict[str, tuple[str, ...]] = dep_req,
                min_n: int | None = min_p,
                max_n: int | None = max_p,
            ) -> bool:
                if not isinstance(x, dict):
                    return True
                if min_n is not None and len(x) < min_n:
                    return False
                if max_n is not None and len(x) > max_n:
                    return False
                for r in req_k:
                    if r not in x:
                        return False
                if dep_m:
                    for k, reqs in dep_m.items():
                        if k in x:
                            for r in reqs:
                                if r not in x:
                                    return False
                for k, v in x.items():
                    fn = prop_m.get(k)
                    if fn is not None:
                        if not fn(v):
                            return False
                    elif ap_false:
                        return False
                    elif ap_fn is not None:
                        if not ap_fn(v):
                            return False
                return True

            checks.append(_check_obj)

        if "allOf" in schema:
            fns = tuple(_compile_node(s, resolver) for s in schema["allOf"])
            checks.append(lambda x, fs=fns: all(f(x) for f in fs))
        if "anyOf" in schema:
            fns = tuple(_compile_node(s, resolver) for s in schema["anyOf"])
            checks.append(lambda x, fs=fns: any(f(x) for f in fs))
        if "oneOf" in schema:
            if not all(_is_exact_subschema(s, resolver) for s in schema["oneOf"]):
                sub_v = validator.evolve(schema={"oneOf": schema["oneOf"]}, _resolver=resolver)
                checks.append(sub_v.is_valid)
            else:
                fns = tuple(_compile_node(s, resolver) for s in schema["oneOf"])

                def _check_one(x: Any, fs: tuple[Callable[[Any], bool], ...] = fns) -> bool:
                    hits = 0
                    for f in fs:
                        if f(x):
                            hits += 1
                            if hits > 1:
                                return False
                    return hits == 1

                checks.append(_check_one)
        if "not" in schema:
            if not _is_exact_subschema(schema["not"], resolver):
                sub_v = validator.evolve(schema={"not": schema["not"]}, _resolver=resolver)
                checks.append(sub_v.is_valid)
            else:
                nf = _compile_node(schema["not"], resolver)
                checks.append(lambda x, f=nf: not f(x))
        if "if" in schema and ("then" in schema or "else" in schema):
            if_fn = (
                _compile_node(schema["if"], resolver)
                if _is_exact_subschema(schema["if"], resolver)
                else validator.evolve(schema=schema["if"], _resolver=resolver).is_valid
            )
            then_fn = _compile_node(schema["then"], resolver) if "then" in schema else None
            else_fn = _compile_node(schema["else"], resolver) if "else" in schema else None

            def _check_if(
                x: Any,
                i: Callable[[Any], bool] = if_fn,
                t: Callable[[Any], bool] | None = then_fn,
                e: Callable[[Any], bool] | None = else_fn,
            ) -> bool:
                if i(x):
                    return True if t is None else t(x)
                return True if e is None else e(x)

            checks.append(_check_if)

        if not checks:
            fn: Callable[[Any], bool] = lambda _x: True
        elif len(checks) == 1:
            fn = checks[0]
        else:
            cs = tuple(checks)
            fn = lambda x, c=cs: all(chk(x) for chk in c)
        holder[0] = fn
        cache[key] = fn
        return fn

    return _compile_node(validator.schema, validator._resolver)
