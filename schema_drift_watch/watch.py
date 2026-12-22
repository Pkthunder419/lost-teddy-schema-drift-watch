"""Compare a bounded subset of OpenAPI 3 JSON contracts without network access."""
from __future__ import annotations

import argparse
import json
import math
import re
from pathlib import Path
from urllib.parse import unquote

MAX_DOC = 4 * 1024 * 1024
MAX_DEPTH = 48
MAX_NODES = 200_000
MAX_COMPARISONS = 12_000
MAX_FINDINGS = 1000
MAX_MEDIA = 256
MAX_PARAMETERS = 1000
MAX_PROPERTIES = 4000
MAX_ENUM = 4000
METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
TYPES = {"null", "boolean", "integer", "number", "string", "array", "object"}
COMPLEX = {"allOf", "anyOf", "oneOf", "not", "if", "then", "else", "dependentSchemas", "dependentRequired", "contains", "prefixItems", "unevaluatedProperties", "patternProperties", "$dynamicRef", "$recursiveRef", "$id", "$anchor", "$schema", "const"}
CONSTRAINTS = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "minLength", "maxLength", "pattern", "format", "minItems", "maxItems", "uniqueItems", "minProperties", "maxProperties", "additionalProperties", "propertyNames"}
MISSING = object()


class InputError(ValueError):
    pass


class Unknown(ValueError):
    pass


def unique(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise InputError("Duplicate JSON property")
        out[k] = v
    return out


def canonical(value):
    # Typed JSON values: Python equality otherwise conflates true and 1.
    if isinstance(value, bool):
        return ("boolean", value)
    if value is None:
        return ("null",)
    if isinstance(value, (int, float)):
        return ("number", value)
    if isinstance(value, str):
        return ("string", value)
    if isinstance(value, list):
        return ("array", tuple(canonical(v) for v in value))
    return ("object", tuple(sorted((k, canonical(v)) for k, v in value.items())))


def read_document(path):
    try:
        with path.open("rb") as f:
            raw = f.read(MAX_DOC + 1)
        if len(raw) > MAX_DOC:
            raise InputError("Document too large")
        doc = json.loads(raw, object_pairs_hook=unique, parse_constant=lambda _: (_ for _ in ()).throw(InputError("Nonfinite number")))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError, OverflowError) as e:
        raise InputError("Unreadable or invalid JSON document") from e
    stack = [(doc, 0)]
    nodes = 0
    while stack:
        value, depth = stack.pop()
        nodes += 1
        if depth > MAX_DEPTH or nodes > MAX_NODES:
            raise InputError("Document exceeds structure limits")
        if isinstance(value, float) and not math.isfinite(value):
            raise InputError("Nonfinite number")
        if isinstance(value, dict):
            stack.extend((v, depth + 1) for v in value.values())
        elif isinstance(value, list):
            stack.extend((v, depth + 1) for v in value)
    if not isinstance(doc, dict) or not isinstance(doc.get("openapi"), str) or not re.fullmatch(r"3\.[01]\.\d+", doc["openapi"]):
        raise InputError("Expected OpenAPI 3.0.x or 3.1.x")
    if not isinstance(doc.get("paths"), dict):
        raise InputError("Expected a paths object")
    return doc


def resolve(doc, node):
    """Resolve local JSON pointers only; references with siblings are unknown."""
    seen = set()
    for _ in range(MAX_DEPTH):
        if not isinstance(node, dict):
            raise Unknown("Expected object or unsupported boolean schema")
        if "$ref" not in node:
            return node
        if set(node) != {"$ref"}:
            raise Unknown("Reference siblings require manual review")
        ref = node["$ref"]
        if not isinstance(ref, str) or not ref.startswith("#/") or ref in seen:
            raise Unknown("External, cyclic or malformed reference")
        seen.add(ref)
        cur = doc
        try:
            decoded = unquote(ref[1:], errors="strict")
            if not decoded.startswith("/"):
                raise Unknown("Invalid JSON pointer")
            for p in decoded[1:].split("/"):
                if re.search(r"~(?![01])", p):
                    raise Unknown("Invalid JSON pointer escape")
                key = p.replace("~1", "/").replace("~0", "~")
                if isinstance(cur, dict):
                    cur = cur[key]
                elif isinstance(cur, list) and re.fullmatch(r"0|[1-9]\d{0,6}", key):
                    cur = cur[int(key)]
                else:
                    raise Unknown("Invalid JSON pointer target")
        except (KeyError, IndexError, UnicodeError):
            raise Unknown("Unresolved local reference") from None
        node = cur
    raise Unknown("Reference chain exceeds limit")


def types(schema):
    raw = schema.get("type", MISSING)
    if raw is MISSING:
        return None
    vals = [raw] if isinstance(raw, str) else raw
    if not isinstance(vals, list) or not vals or any(not isinstance(v, str) or v not in TYPES for v in vals):
        raise Unknown("Unsupported schema type")
    result = set(vals)
    if "number" in result:
        result.add("integer")
    if "nullable" in schema:
        if type(schema["nullable"]) is not bool:
            raise Unknown("Invalid nullable flag")
        if schema["nullable"]:
            result.add("null")
    return result


def enumeration(schema):
    if "enum" not in schema:
        return None
    enum = schema["enum"]
    if not isinstance(enum, list) or not enum or len(enum) > MAX_ENUM:
        raise Unknown("Invalid enum")
    return set(map(canonical, enum))


def required(doc, schema, props, direction):
    raw = schema.get("required", [])
    if not isinstance(raw, list) or any(not isinstance(n, str) for n in raw):
        raise Unknown("Unsupported required list")
    # A read-only field is not required of request clients; write-only has no
    # response guarantee. Directional annotations on unresolved refs are unknown.
    result = set(raw)
    key = "readOnly" if direction == "input" else "writeOnly"
    filtered = set()
    for name in result:
        if name in props and resolve(doc, props[name]).get(key) is True:
            continue
        filtered.add(name)
    return filtered


def enum_limits_scalar_domain(allowed_types, permitted):
    if not allowed_types or permitted is None:
        return None
    if allowed_types & {"number", "integer", "string"}:
        return True  # Each has more values than any finite JSON enumeration.
    if allowed_types & {"object", "array"}:
        return None
    domain = set()
    if "boolean" in allowed_types:
        domain.update({("boolean", True), ("boolean", False)})
    if "null" in allowed_types:
        domain.add(("null",))
    return not domain <= permitted


def route_shape(path):
    return re.sub(r"\{[^/{}]+\}", "{}", path)


def media_match(pattern, specific):
    # Exact comparisons or possible wildcard coverage only. Do not infer wildcard
    # parameter semantics, case folding of parameters, or vendor subtype aliases.
    pattern = pattern.lower().split(";", 1)[0].strip()
    specific = specific.lower().split(";", 1)[0].strip()
    if pattern == specific or pattern == "*/*":
        return True
    return pattern.endswith("/*") and pattern.split("/", 1)[0] == specific.split("/", 1)[0]


class Report:
    def __init__(self):
        self.findings = []
        self.counts = {"breaking": 0, "unknown": 0, "info": 0}
        self.truncated = False
        self.comparisons = 0

    def add(self, level, code, location, message):
        self.counts[level] += 1
        if len(self.findings) >= MAX_FINDINGS:
            self.truncated = True
            return
        self.findings.append({"severity": level, "code": code, "location": location[:500], "message": message})

    def unknown(self, location, message):
        self.add("unknown", "manual_review", location, message)

    def tick(self):
        self.comparisons += 1
        if self.comparisons > MAX_COMPARISONS:
            raise Unknown("Comparison budget exceeded; remaining evidence unexamined")

    def result(self, strict):
        passed = not (self.counts["breaking"] or (strict and self.counts["unknown"]))
        return {"schema_version": 1, "passed": passed, "counts": self.counts,
                "findings_truncated": self.truncated, "findings": self.findings,
                "limitations": "Conservative comparison of a subset of explicit OpenAPI contracts, not exhaustive compatibility proof."}


def compare_schema(old_doc, new_doc, old, new, direction, loc, report, stack=frozenset()):
    report.tick()
    if len(stack) >= MAX_DEPTH:
        report.unknown(loc, "Schema recursion limit reached")
        return
    try:
        a, b = resolve(old_doc, old), resolve(new_doc, new)
        pair = (id(a), id(b), direction)
        if pair in stack:
            report.unknown(loc, "Recursive schema comparison requires manual review")
            return
        stack = stack | {pair}
        if a.keys() & COMPLEX or b.keys() & COMPLEX:
            report.unknown(loc, "Composition or advanced JSON Schema keyword requires manual review")
            return
        ta, tb = types(a), types(b)
        ea, eb = enumeration(a), enumeration(b)
        # Do not assert type/enum effects in the presence of unmodeled constraints.
        active_constraints = (a.keys() | b.keys()) & (CONSTRAINTS - {"additionalProperties"})
        changed_constraints = any(canonical(a[k]) != canonical(b[k]) if k in a and k in b else True for k in active_constraints)
        constrained = bool(active_constraints and (ta != tb or ea != eb))
        if changed_constraints or constrained:
            report.unknown(loc, "Additional schema constraints may affect compatibility")
        elif ta is not None and tb is not None:
            incompatible = not (ta <= tb if direction == "input" else tb <= ta)
            if incompatible:
                if ea is not None or eb is not None:
                    report.unknown(loc, "Type changed alongside enum; feasible values require manual review")
                else:
                    report.add("breaking", f"{direction}_type_changed", loc, "Declared type contract is no longer direction-compatible")
        elif ta != tb:
            report.unknown(loc, "Explicit type added or removed; unconstrained schema not proven")
        if not constrained:
            if ea is not None and eb is not None:
                incompatible = not (ea <= eb if direction == "input" else eb <= ea)
                if incompatible:
                    report.add("breaking", f"{direction}_enum_changed", loc, "Declared enum no longer guarantees direction-compatible values")
            elif ea != eb:
                if (direction == "input" and eb is not None) or (direction == "output" and ea is not None):
                    unrestricted_type, finite_enum = (ta, eb) if direction == "input" else (tb, ea)
                    restricted = enum_limits_scalar_domain(unrestricted_type, finite_enum)
                    if restricted is True:
                        report.add("breaking", f"{direction}_enum_changed", loc, "Finite enum changes a previously unrestricted scalar value contract")
                    elif restricted is None:
                        report.unknown(loc, "Enum constraint added or removed; prior feasible values cannot be proven")
        ap, bp = a.get("properties", {}), b.get("properties", {})
        if not isinstance(ap, dict) or not isinstance(bp, dict) or len(ap) > MAX_PROPERTIES or len(bp) > MAX_PROPERTIES:
            raise Unknown("Invalid or oversized properties map")
        ar, br = required(old_doc, a, ap, direction), required(new_doc, b, bp, direction)
        # Requiredness only proven where both explicitly model objects.
        if ta is not None and tb is not None and "object" in ta and "object" in tb:
            for key in sorted(br - ar if direction == "input" else ar - br):
                p = bp.get(key) if direction == "input" else ap.get(key)
                try:
                    if p is not None:
                        resolved = resolve(new_doc if direction == "input" else old_doc, p)
                        if resolved.get("readOnly" if direction == "input" else "writeOnly") is True:
                            continue
                except Unknown:
                    report.unknown(loc + "." + key, "Directional reference must be resolved before requiredness can be compared")
                    continue
                report.add("breaking", f"{direction}_required_changed", loc + "." + key,
                           "Request property newly required" if direction == "input" else "Previously required response property no longer guaranteed")
        elif ar != br:
            report.unknown(loc, "Requiredness changed without explicit object types")
        for key in sorted(set(ap) & set(bp)):
            # Avoid comparing fields ignored in this direction.
            try:
                av, bv = resolve(old_doc, ap[key]), resolve(new_doc, bp[key])
                annotation = "readOnly" if direction == "input" else "writeOnly"
                if av.get(annotation) is True or bv.get(annotation) is True:
                    if av.get(annotation) != bv.get(annotation):
                        report.unknown(loc + "." + key, "Directional field annotation changed")
                    continue
            except Unknown as e:
                report.unknown(loc + "." + key, str(e))
                continue
            compare_schema(old_doc, new_doc, ap[key], bp[key], direction, loc + "." + key, report, stack)
        if direction == "output":
            for key in sorted(set(ap) - set(bp)):
                if key not in ar:
                    report.add("info", "optional_response_property_removed", loc + "." + key, "Optional response property removed from declared properties; actual output not proven")
                elif key in br:
                    report.unknown(loc + "." + key, "Required response property still required but its declared schema was removed")
        elif set(ap) - set(bp):
            if b.get("additionalProperties") is False and ta is not None and tb is not None and "object" in ta & tb:
                for key in sorted(set(ap) - set(bp)):
                    prop = resolve(old_doc, ap[key])
                    if prop.get("readOnly") is not True:
                        report.add("breaking", "input_property_rejected", loc + "." + key, "Formerly declared request property no longer allowed")
            else:
                report.unknown(loc, "Request property removed; acceptance of undeclared properties not proven")
        if a.get("additionalProperties", True) != b.get("additionalProperties", True):
            report.unknown(loc, "Additional-properties policy changed")
        if "items" in a and "items" in b:
            compare_schema(old_doc, new_doc, a["items"], b["items"], direction, loc + "[]", report, stack)
        elif "items" in a or "items" in b:
            report.unknown(loc, "Array item schema added or removed")
    except Unknown as e:
        report.unknown(loc, str(e))


def compare_content(old_doc, new_doc, a, b, direction, loc, report):
    if not isinstance(a, dict) or not isinstance(b, dict) or len(a) > MAX_MEDIA or len(b) > MAX_MEDIA:
        report.unknown(loc, "Malformed or oversized content map")
        return
    for media in sorted(set(a) - set(b)):
        report.tick()
        if any(media_match(candidate, media) for candidate in b):
            report.unknown(loc + " " + media, "Exact media key removed; possible wildcard/case/parameter coverage")
        else:
            report.add("breaking", f"{direction}_media_removed", loc + " " + media, "Previously declared media type no longer documented")
    for media in sorted(set(a) & set(b)):
        report.tick()
        x, y = a[media], b[media]
        if not isinstance(x, dict) or not isinstance(y, dict):
            report.unknown(loc + " " + media, "Malformed media type object")
            continue
        if "schema" in x and "schema" in y:
            compare_schema(old_doc, new_doc, x["schema"], y["schema"], direction, loc + " " + media, report)
        elif "schema" in x or "schema" in y:
            report.unknown(loc + " " + media, "Body schema added or removed")


def parameters(doc, path, op):
    output = {}
    for source in (path, op):
        raw = source.get("parameters", [])
        if not isinstance(raw, list) or len(raw) > MAX_PARAMETERS:
            raise Unknown("Invalid or oversized parameter list")
        here = {}
        for item in raw:
            p = resolve(doc, item)
            where, name = p.get("in"), p.get("name")
            if where not in ("path", "query", "header", "cookie") or not isinstance(name, str):
                raise Unknown("Malformed parameter")
            key = (where, name.lower() if where == "header" else name)
            if key in here or ("required" in p and type(p["required"]) is not bool):
                raise Unknown("Duplicate or malformed parameter")
            here[key] = p
        output.update(here)
    return output


def compare_operation(od, nd, opath, npath, a, b, loc, report):
    report.tick()
    try:
        a, b = resolve(od, a), resolve(nd, b)
    except Unknown as e:
        report.unknown(loc, str(e))
        return
    try:
        ap, bp = parameters(od, opath, a), parameters(nd, npath, b)
        for key in sorted(bp):
            new = bp[key]
            old = ap.get(key)
            pos = loc + f" parameter {key[0]}:{key[1]}"
            if new.get("required") is True and (old is None or old.get("required") is not True):
                report.add("breaking", "parameter_newly_required", pos, "Parameter newly required for request")
            if old is not None:
                if "schema" in old and "schema" in new:
                    compare_schema(od, nd, old["schema"], new["schema"], "input", pos, report)
                elif "content" in old and "content" in new:
                    compare_content(od, nd, old["content"], new["content"], "input", pos, report)
                elif any(k in old or k in new for k in ("schema", "content")):
                    report.unknown(pos, "Parameter schema/content form changed")
                if any(old.get(k, MISSING) != new.get(k, MISSING) for k in ("style", "explode", "allowReserved", "allowEmptyValue")):
                    report.unknown(pos, "Parameter serialization changed")
        for key in sorted(set(ap) - set(bp)):
            report.add("info", "parameter_removed", loc + f" parameter {key[0]}:{key[1]}", "Previously declared parameter removed; server behavior not proven")
    except Unknown as e:
        report.unknown(loc, str(e))
    try:
        old_body = resolve(od, a["requestBody"]) if "requestBody" in a else {}
        new_body = resolve(nd, b["requestBody"]) if "requestBody" in b else {}
        if any("required" in x and type(x["required"]) is not bool for x in (old_body, new_body)):
            raise Unknown("Malformed request-body required flag")
        if new_body.get("required") is True and old_body.get("required") is not True:
            report.add("breaking", "request_body_newly_required", loc, "Request body newly required")
        if old_body and new_body:
            compare_content(od, nd, old_body.get("content", {}), new_body.get("content", {}), "input", loc + " request", report)
        elif old_body:
            report.unknown(loc, "Request body removed; request handling not proven")
    except Unknown as e:
        report.unknown(loc, str(e))
    ar, br = a.get("responses"), b.get("responses")
    if not isinstance(ar, dict) or not isinstance(br, dict):
        report.unknown(loc, "Malformed response map")
        return
    for status in sorted(k for k in ar if re.fullmatch(r"2\d\d|2XX", k)):
        pos = loc + " response " + status
        if status not in br:
            if "default" in br or ("2XX" in br and status != "2XX") or (status == "2XX" and any(re.fullmatch(r"2\d\d", k) for k in br)):
                report.unknown(pos, "Explicit success status removed; possible fallback or replacement semantics")
            else:
                report.add("breaking", "success_status_removed", pos, "Previously declared success response status removed")
            continue
        try:
            x, y = resolve(od, ar[status]), resolve(nd, br[status])
            compare_content(od, nd, x.get("content", {}), y.get("content", {}), "output", pos, report)
        except Unknown as e:
            report.unknown(pos, str(e))
    if "default" in ar or "default" in br:
        report.unknown(loc, "Default response compatibility is not compared")
    if any(a.get(k, MISSING) != b.get(k, MISSING) for k in ("security", "servers", "callbacks")):
        report.unknown(loc, "Operation security/server/callback metadata changed")


def compare(old_doc, new_doc, strict=False):
    report = Report()
    if old_doc["openapi"].split(".")[:2] != new_doc["openapi"].split(".")[:2]:
        report.unknown("document", "OpenAPI minor version changed; dialect semantics may differ")
    if any(old_doc.get(k, MISSING) != new_doc.get(k, MISSING) for k in ("security", "servers", "webhooks", "jsonSchemaDialect")):
        report.unknown("document", "Global security/server/webhook/schema dialect metadata changed")
    old_paths, new_paths = old_doc["paths"], new_doc["paths"]
    shaped = {}
    old_shapes = {route_shape(p) for p in old_paths if p.startswith("/")}
    for path in new_paths:
        if path.startswith("/"):
            shaped.setdefault(route_shape(path), []).append(path)
    try:
        for path in sorted(old_paths):
            if not path.startswith("/"):
                if not path.startswith("x-"):
                    report.unknown("document", "Unexpected path key")
                continue
            report.tick()
            if path not in new_paths:
                if route_shape(path) in shaped:
                    report.unknown(path, "Path template changed but route shape may be equivalent")
                else:
                    report.add("breaking", "path_removed", path, "Previously declared path removed")
                continue
            try:
                ap, bp = resolve(old_doc, old_paths[path]), resolve(new_doc, new_paths[path])
            except Unknown as e:
                report.unknown(path, str(e))
                continue
            for method in METHODS:
                if method not in ap:
                    continue
                loc = method.upper() + " " + path
                if method not in bp:
                    report.add("breaking", "operation_removed", loc, "Previously declared HTTP operation removed")
                else:
                    compare_operation(old_doc, new_doc, ap, bp, ap[method], bp[method], loc, report)
        for path in sorted(set(new_paths) - set(old_paths)):
            if path.startswith("/") and route_shape(path) not in old_shapes:
                report.add("info", "path_added", path, "New declared path")
    except Unknown as e:
        report.unknown("document", str(e))
    return report.result(strict)


def main(argv=None):
    p = argparse.ArgumentParser(description="Compare two local OpenAPI 3 JSON documents")
    p.add_argument("old", type=Path)
    p.add_argument("new", type=Path)
    p.add_argument("--fail-on-unknown", action="store_true")
    args = p.parse_args(argv)
    try:
        result = compare(read_document(args.old), read_document(args.new), args.fail_on_unknown)
    except InputError:
        report = Report()
        report.add("unknown", "invalid_document", "document", "Input failed validation or resource limits; no compatibility verdict")
        result = report.result(True)
        print(json.dumps(result, indent=2, ensure_ascii=True))
        return 3
    print(json.dumps(result, indent=2, ensure_ascii=True))
    return 0 if result["passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
