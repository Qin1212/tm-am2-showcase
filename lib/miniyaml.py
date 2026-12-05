"""Tiny YAML-subset loader/dumper (no dependencies).

Supports what TM-AM2 config/queue files use: nested block maps, block lists,
lists of maps, flow maps {a: 1, b: x}, flow lists [a, b], quoted strings,
'|' block scalars, comments, ints/floats/bools/null.  Not a full YAML parser:
keep config files in this simple style.
"""
import json
import re

_NUM = re.compile(r"^-?\d+(\.\d+)?$")


def _strip_comment(s):
    out, q = [], None
    for i, c in enumerate(s):
        if q:
            if c == q and (q == "'" or s[i - 1] != "\\"):
                q = None
        elif c in "\"'" and (i == 0 or s[i - 1] in " :[{,-"):
            q = c
        elif c == "#" and (i == 0 or s[i - 1] in " \t"):
            break
        out.append(c)
    return "".join(out).rstrip()


def _split_flow(s):
    parts, depth, q, cur = [], 0, None, []
    for i, c in enumerate(s):
        if q:
            if c == q and s[i - 1] != "\\":
                q = None
        elif c in "\"'":
            q = c
        elif c in "[{":
            depth += 1
        elif c in "]}":
            depth -= 1
        elif c == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
            continue
        cur.append(c)
    if "".join(cur).strip():
        parts.append("".join(cur))
    return parts


def _key_split(s):
    """Split 'key: value' at the first ': ' (or trailing ':') outside quotes."""
    q = None
    for i, c in enumerate(s):
        if q:
            if c == q:
                q = None
        elif c in "\"'":
            q = c
        elif c == ":" and (i + 1 == len(s) or s[i + 1] == " "):
            k = s[:i].strip()
            if k[:1] in "\"'":
                k = k[1:-1]
            return k, s[i + 1:].strip()
    return None, None


def scalar(s):
    s = s.strip()
    if s == "" or s in ("~", "null", "Null", "NULL"):
        return None
    if s[0] == '"':
        return json.loads(s)
    if s[0] == "'":
        return s[1:-1].replace("''", "'")
    if s[0] == "{" and s[-1] == "}":
        d = {}
        for part in _split_flow(s[1:-1]):
            k, v = _key_split(part.strip())
            if k is None:
                raise ValueError("bad flow map item: %r" % part)
            d[k] = scalar(v)
        return d
    if s[0] == "[" and s[-1] == "]":
        return [scalar(p) for p in _split_flow(s[1:-1])]
    low = s.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if _NUM.match(s):
        return float(s) if "." in s else int(s)
    return s


def loads(text):
    raw = text.splitlines()
    lines = []  # (indent, text, rawline)
    for r in raw:
        if not r.strip() or r.lstrip().startswith("#"):
            lines.append((None, "", r))
            continue
        ind = len(r) - len(r.lstrip(" "))
        lines.append((ind, _strip_comment(r[ind:]), r))
    pos = [0]

    def skip():
        while pos[0] < len(lines) and lines[pos[0]][0] is None:
            pos[0] += 1

    def peek():
        skip()
        return lines[pos[0]] if pos[0] < len(lines) else None

    def block_scalar(parent_indent):
        buf, ind0 = [], None
        while pos[0] < len(lines):
            ind, _, rawl = lines[pos[0]]
            if ind is not None and ind <= parent_indent:
                break
            if ind is None:
                buf.append("")
            else:
                if ind0 is None:
                    ind0 = ind
                buf.append(rawl[ind0:])
            pos[0] += 1
        while buf and buf[-1] == "":
            buf.pop()
        return "\n".join(buf) + "\n"

    def value_after_key(rest, indent):
        if rest in ("|", "|-", ">"):
            v = block_scalar(indent)
            return v.rstrip("\n") if rest == "|-" else v
        if rest != "":
            return scalar(rest)
        nxt = peek()
        if nxt is None:
            return None
        if nxt[0] > indent:
            return parse(nxt[0])
        if nxt[0] == indent and nxt[1].startswith("- "):
            return parse(indent)
        return None

    def parse(indent):
        first = peek()
        if first is None:
            return None
        if first[1].startswith("- ") or first[1] == "-":
            out = []
            while True:
                ln = peek()
                if ln is None or ln[0] != indent or not (ln[1].startswith("- ") or ln[1] == "-"):
                    break
                item = ln[1][2:].strip() if ln[1] != "-" else ""
                if item == "":
                    pos[0] += 1
                    nxt = peek()
                    out.append(parse(nxt[0]) if nxt and nxt[0] > indent else None)
                    continue
                k, _ = _key_split(item)
                if k is not None and item[0] not in "{[\"'":
                    # list item that is a block map: re-read line at deeper indent
                    lines[pos[0]] = (indent + 2, item, " " * (indent + 2) + item)
                    out.append(parse(indent + 2))
                else:
                    pos[0] += 1
                    out.append(scalar(item))
            return out
        out = {}
        while True:
            ln = peek()
            if ln is None or ln[0] != indent or ln[1].startswith("- "):
                break
            k, rest = _key_split(ln[1])
            if k is None:
                raise ValueError("expected 'key: value' at line: %r" % ln[2])
            pos[0] += 1
            out[k] = value_after_key(rest, indent)
        return out

    first = peek()
    return parse(first[0]) if first else None


def load(path):
    with open(path, encoding="utf-8") as f:
        return loads(f.read())


_PLAIN = re.compile(r"^[A-Za-z_./@][\w ./@+()\-]*$")


def _fmt(v):
    if v is None:
        return "null"
    if v is True:
        return "true"
    if v is False:
        return "false"
    if isinstance(v, (int, float)):
        return str(v)
    s = str(v)
    if _PLAIN.match(s) and s.lower() not in ("true", "false", "yes", "no", "null") and not s.endswith(" "):
        return s
    return json.dumps(s, ensure_ascii=False)


def dumps(obj, indent=0):
    pad = " " * indent
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, (dict, list)) and v:
                out.append("%s%s:" % (pad, k))
                out.append(dumps(v, indent + 2))
            elif isinstance(v, str) and "\n" in v:
                out.append("%s%s: |" % (pad, k))
                out.extend(pad + "  " + l if l else "" for l in v.rstrip("\n").split("\n"))
            else:
                out.append("%s%s: %s" % (pad, k, "[]" if v == [] else "{}" if v == {} else _fmt(v)))
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, dict) and v:
                sub = dumps(v, indent + 2).split("\n")
                out.append(pad + "- " + sub[0].lstrip())
                out.extend(sub[1:])
            elif isinstance(v, list) and v:
                out.append(pad + "-")
                out.append(dumps(v, indent + 2))
            else:
                out.append(pad + "- " + _fmt(v))
    return "\n".join(out)


def dump(obj, path, header=""):
    with open(path, "w", encoding="utf-8") as f:
        if header:
            f.write(header.rstrip("\n") + "\n")
        f.write(dumps(obj) + "\n")
