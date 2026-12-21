"""Fallback VDF / KeyValues text parser (stdlib only).

Used only when the ValvePython ``vdf`` package is unavailable or fails the
28/27-file validation inside ``sync_glossary.py``.
"""
from __future__ import annotations


def _tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in " \t\r\n":
            i += 1
        elif c == "\ufeff":
            i += 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j + 1
        elif c in "{}":
            tokens.append(c)
            i += 1
        elif c == "[":
            # Platform conditional tag, e.g. [!$XBOX]; skip it.
            j = text.find("]", i)
            i = n if j < 0 else j + 1
        elif c == '"':
            i += 1
            buf: list[str] = []
            while i < n:
                ch = text[i]
                if ch == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    buf.append({"n": "\n", "t": "\t", '"': '"', "\\": "\\"}.get(nxt, nxt))
                    i += 2
                elif ch == '"':
                    i += 1
                    break
                else:
                    buf.append(ch)
                    i += 1
            tokens.append("".join(buf))
        else:
            j = i
            while j < n and text[j] not in ' \t\r\n{}"':
                j += 1
            tokens.append(text[i:j])
            i = j
    return tokens


def parse(text: str) -> dict:
    tokens = _tokenize(text)
    pos = 0
    n = len(tokens)

    def parse_block() -> dict:
        nonlocal pos
        out: dict = {}
        while pos < n:
            key = tokens[pos]
            if key == "}":
                pos += 1
                break
            pos += 1
            if pos >= n:
                break
            if tokens[pos] == "{":
                pos += 1
                out[key] = parse_block()
            elif tokens[pos] == "}":
                pos += 1
                out[key] = ""
                break
            else:
                val = tokens[pos]
                pos += 1
                if isinstance(out.get(key), dict):
                    out[key][val] = ""  # tolerate duplicate key turning into block-ish
                else:
                    out[key] = val
        return out

    if pos < n and tokens[pos] == "{":
        pos += 1
        return parse_block()
    return parse_block()


def flatten_tokens(text: str) -> dict[str, str]:
    """Return a flat token-key -> value mapping from a localization VDF file."""
    doc = parse(text)
    out: dict[str, str] = {}

    def walk(node: dict) -> None:
        for k, v in node.items():
            if isinstance(v, dict):
                walk(v)
            else:
                out[str(k)] = "" if v is None else str(v)

    for root_key, root_val in doc.items():
        if isinstance(root_val, dict) and isinstance(root_val.get("Tokens"), dict):
            walk(root_val["Tokens"])
        elif isinstance(root_val, dict):
            walk(root_val)
        else:
            out[str(root_key)] = str(root_val)
    out.pop("Language", None)
    return out
