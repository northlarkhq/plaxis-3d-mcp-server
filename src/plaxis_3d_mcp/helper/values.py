"""Turning PLAXIS objects and values into plain JSON, and dotted paths back into objects."""

import inspect as _inspect
import math
import re

from .errors import HelperError

_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TOKEN = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)|\[(-?\d+)\]|(\.)")


def member(obj, name):
    """(present, value) for one member; the value is unwrapped from PLAXIS's property proxy."""

    try:
        value = getattr(obj, name)
    except Exception:
        return False, None
    if hasattr(value, "value"):
        try:
            return True, value.value
        except Exception:
            return True, None
    return True, value


def refresh(obj):
    """Make plxscripting fetch the object's member list again. It reads the list once per object and keeps it, so
    members that appear later stay invisible, and a handle can go stale after a save-as."""

    try:
        if isinstance(getattr(obj, "__dict__", {}).get("_attr_cache"), dict):
            obj.__dict__["_attr_cache"] = {}
            return True
    except Exception:
        pass
    return False


def get(obj, name, default=None):
    present, value = member(obj, name)
    return value if present else default


def shown(obj, name, default=None):
    """A property as text/number for showing: enumerations by their PLAXIS text ("Hardening soil")."""

    try:
        raw = getattr(obj, name)
    except Exception:
        return default
    return plain(raw)


def name_of(obj):
    """The object's PLAXIS name when it can be used as a reference, else None."""

    if obj is None or isinstance(obj, (str, bool, int, float)):
        return None
    name = get(obj, "Name")
    if hasattr(name, "value"):
        name = name.value
    return name if isinstance(name, str) and _NAME.match(name) else None


_ENUM_TABLES = {}  # enumeration property guid -> {code: text}, asked of PLAXIS when the cached class lacks a code


def _fresh_enum_text(value):
    """The text of an enumerated value from PLAXIS's own table for this property. plxscripting caches enumeration
    classes by name ("enum.Conditions"), so a class first made for another object can lack a code (seen live in
    PLAXIS 3D: water conditions' "dry" = 5 read back as "Invalid enum value '5'")."""

    guid = getattr(value, "_guid", None)
    server = getattr(value, "_server", None)
    try:
        code = value.value
    except Exception:
        return None
    if guid is None or server is None or not isinstance(code, int):
        return None
    table = _ENUM_TABLES.get(guid)
    if table is None:
        try:
            reply = server.connection.request_enumeration(guid)["queries"][guid]
            table = dict((number, text) for text, number in (reply.get("enumvalues") or {}).items())
        except Exception:
            return None
        if len(_ENUM_TABLES) > 5000:
            _ENUM_TABLES.clear()
        _ENUM_TABLES[guid] = table
    return table.get(code)


def enum_text(value):
    """The text of an enumerated value (e.g. "dry" for water conditions), or None."""

    # PLAXIS's own table for this property first: plxscripting's class cached by name ("enum.Conditions") may
    # have been made for another object and give wrong texts without any error (seen live in PLAXIS 3D: water
    # conditions' customlevel = 1 read back as "hydrostatic", the flow boundaries' meaning of 1)
    text = _fresh_enum_text(value)
    if isinstance(text, str):
        return text
    try:
        text = getattr(value, "strvalue", None)
        text = text() if callable(text) else text
    except Exception:
        return None
    return text if isinstance(text, str) else None


def plain(value, depth=0):
    """A JSON-safe value: numbers, text, booleans, {"ref": name} for objects, lists."""

    if depth > 4:
        return "..."
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    text = enum_text(value)
    if text is not None:
        return text
    if isinstance(value, (list, tuple)):
        return [plain(v, depth + 1) for v in value[:2000]]
    name = name_of(value)
    if name is not None:
        return {"ref": name}
    if hasattr(value, "value"):
        try:
            return plain(value.value, depth + 1)
        except Exception:
            return None
    try:
        items = list(value)
    except Exception:
        return str(value)[:200]
    return [plain(v, depth + 1) for v in items[:2000]]


def parse_path(path):
    """"Phase_12.Deform.MaxSteps" or "Soils[3].Material" -> tokens (names and indices)."""

    if not isinstance(path, str) or not path.strip():
        raise HelperError("INVALID_PATH", "A path such as \"Phase_12.Deform.MaxSteps\" is required.")
    tokens, position = [], 0
    path = path.strip()
    while position < len(path):
        match = _TOKEN.match(path, position)
        if not match:
            raise HelperError("INVALID_PATH", "Cannot read %r at %r." % (path, path[position:]))
        if match.group(1):
            tokens.append(match.group(1))
        elif match.group(2):
            tokens.append(int(match.group(2)))
        position = match.end()
    if not tokens:
        raise HelperError("INVALID_PATH", "Empty path.")
    return tokens


def resolve(root, path, label=None):
    """The object at a dotted path below the PLAXIS global object."""

    current = root
    walked = []
    for token in parse_path(path):
        try:
            if isinstance(token, int):
                current = list(current)[token]
            else:
                if token.startswith("_"):
                    raise HelperError("INVALID_PATH", "Private members are not reachable: %r." % token)
                current = getattr(current, token)
        except HelperError:
            raise
        except Exception:
            # PLAXIS's own spelling varies (E50Ref, EOedRef, EURRef, cRef): a member equal but for case is taken
            names = members(current) if isinstance(token, str) else []
            same = [m for m in names if m.lower() == token.lower()]
            if len(same) == 1 and not is_command(getattr(current, same[0], None)):
                try:
                    current = getattr(current, same[0])
                    walked.append(same[0])
                    continue
                except Exception:
                    pass
            where = ".".join(str(w) for w in walked) or label or "The model"
            prefix = ".".join(str(w) for w in walked)
            close = ["%s.%s" % (prefix, m) if prefix else m for m in names
                     if token.lower()[:3] in m.lower()][:8] if (walked or label) else []
            raise HelperError("NOT_FOUND", "%s has no %r%s." % (
                where, token, ("; similar: " + ", ".join(close)) if close else ""))
        walked.append(token)
        if isinstance(token, str) and is_command(current):
            # g.Echo, g.Activate: PLAXIS commands, not objects
            raise HelperError("NOT_FOUND", "%s has no object %r (%r is a PLAXIS command)." % (
                ".".join(str(w) for w in walked[:-1]) or label or "The model", token, token))
    return current


def resolve_argument(root, value):
    """A tool argument as PLAXIS expects it: {"ref": path} -> object, lists element-wise."""

    if isinstance(value, dict) and set(value) == {"ref"}:
        return resolve(root, value["ref"])
    if isinstance(value, list):
        return [resolve_argument(root, v) for v in value]
    if isinstance(value, tuple):
        return tuple(resolve_argument(root, v) for v in value)
    return value


def members(obj):
    """Public member names (attributes and commands) of a PLAXIS object."""

    try:
        names = dir(obj)
    except Exception:
        return []
    return sorted(n for n in names if isinstance(n, str) and n and not n.startswith("_"))


_SKIP_MEMBERS = frozenset(("attr_cache", "commands", "dump", "echo", "get_cmd_line_repr", "get_equivalent",
                           "info", "multiply", "observers", "plx_type", "rename", "set", "setproperties",
                           "getmetadata", "setmetadata", "ITER_CACHE_COUNT", "Metadata", "UserFeatures",
                           "Comments"))
STAGED_NOTE = ("Staged properties have a value per phase: read them with read_values(paths=[object], "
               "properties=[...], phases=[...]). The value shown without a phase is not any phase's value.")


def is_command(raw):
    """A PLAXIS command (plxscripting's method proxy, or a plain Python callable), not a property."""

    return type(raw).__name__ == "PlxProxyObjectMethod" or _inspect.isroutine(raw)


def is_staged(raw):
    """A phase-dependent property proxy (read it as prop[phase])."""

    return type(raw).__name__ == "PlxProxyIPStaged"


def split_members(obj):
    """(properties, commands, staged) of an object. PLAXIS has lower-case properties too (h_start, qx_start,
    x_end ...), so the kind is told by what the member is, not by its first letter. A member that cannot be
    read counts as a command, as before."""

    properties, commands, staged = [], [], []
    for name in members(obj):
        try:
            raw = getattr(obj, name)
        except Exception:
            (properties if name[:1].isupper() else commands).append(name)
            continue
        if is_command(raw):
            commands.append(name)
            continue
        properties.append(name)
        if is_staged(raw):
            staged.append(name)
    return properties, commands, staged


def describe(obj, limit=80):
    """A short description of an object: its name, type and readable property values (lower-case properties
    such as h_start included); staged properties are also listed by name, since their value needs a phase."""

    out = {"ref": name_of(obj), "type": plain(get(obj, "TypeName"))}
    properties, skipped, staged = {}, [], []
    for name in members(obj):
        if name in _SKIP_MEMBERS:
            continue
        try:
            raw = getattr(obj, name)
        except Exception:
            continue
        if is_command(raw):
            continue
        if len(properties) >= limit:
            skipped.append(name)
            continue
        if is_staged(raw):
            staged.append(name)
        shown = plain(raw)
        if isinstance(shown, list) and len(shown) > 20:
            shown = {"count": len(shown), "first": shown[:5]}
        properties[name] = shown
    out["properties"] = properties
    if staged:
        out["staged"] = staged
        out["staged_note"] = STAGED_NOTE
    if skipped:
        out["not_shown"] = skipped
    return out


def describe_value(raw):
    """What inspect shows for a path that ends at a property rather than an object (e.g. "GWFlowBaseBC_3.h_start"):
    its value, or for a staged property how to read it per phase."""

    if is_staged(raw):
        return {"staged": True, "note": STAGED_NOTE}
    return {"value": plain(raw)}


# plxscripting caches enumeration classes by property name ("enum.BoundaryXMin"), so Deformations and
# GroundwaterFlow boundaries share one class and show each other's texts: these codes are translated here (seen live
# in PLAXIS 3D 2025.1: "Allowed values are: free, normallyfixed, horizontallyfixed, verticallyfixed, fullyfixed").
MODEL_BOUNDARY_TEXT = {"Deformations": ("free", "normallyfixed", "horizontallyfixed", "verticallyfixed", "fullyfixed"),
                       "GroundwaterFlow": ("closed", "open")}


def staged_plain(obj, prop_name, raw):
    """plain() of a staged value, with the model boundaries' codes given as their own texts."""

    texts = MODEL_BOUNDARY_TEXT.get(name_of(obj) or "") if prop_name.startswith("Boundary") else None
    if texts is not None and raw is not None:
        code = getattr(raw, "value", raw)
        if isinstance(code, int) and not isinstance(code, bool) and 0 <= code < len(texts):
            return texts[code]
    return plain(raw)


def staged_value(obj, prop_name, phase):
    """The value of a phase-dependent (staged) property at one phase; None when unset there."""

    try:
        prop = getattr(obj, prop_name)
    except Exception:
        raise HelperError("NOT_FOUND", "%s has no property %r." % (name_of(obj) or "The object", prop_name))
    try:
        return staged_plain(obj, prop_name, prop[phase])
    except Exception as exc:
        # never fall back to the property's non-staged value: it would look like the phase's value
        from .errors import plaxis_text
        text = plaxis_text(exc)
        detail = "" if "subscriptable" in text else " (%s)" % text  # Python's own words mean nothing to a user
        raise HelperError("NOT_STAGED", "%s.%s has no value per phase%s; read it without phases."
                          % (name_of(obj) or "The object", prop_name, detail))
