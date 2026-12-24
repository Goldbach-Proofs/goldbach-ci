"""Source restrictions for admin background builds."""

from __future__ import annotations

import re

from .policy import parse_imports_fast

# Match comments and strings together so comment markers inside a string are
# retained and cannot hide the rest of a line from policy checks.
_TOKEN = re.compile(r'--[^\n]*|/-|r(#+)"|"')
_BLOCK = re.compile(r"/-|-/")
_QUOTED = re.compile(r'\\[\s\S]|"')
_FORBIDDEN = re.compile(
    r"#[A-Za-z_]|\b(?:axiom|unsafe|partial|implemented_by|extern|native_decide|bv_decide|"
    r"ofReduce|reduceNat|reduceBool|macro|macro_rules|elab|elab_rules|syntax|declare_syntax_cat|"
    r"initialize|builtin_initialize|run_cmd|run_meta|run_tac|run_elab|IO|Lake|System|Meta|Elab)\b"
)
_OPTION = re.compile(r"\bset_option\b")
_ALLOWED_OPTION = re.compile(
    r"\s+(?:(?:maxHeartbeats|maxRecDepth)\s+[0-9]+(?:_[0-9]+)*|"
    r"(?:autoImplicit|(?P<async_option>Elab\.async))\s+(?:true|false))(?![\w.])"
)


def background_imports(source: str) -> list[str]:
    if re.search(r"[\0\ufeff\u202a-\u202e\u2066-\u2069«»]", source):
        raise ValueError("NUL, BOM, bidirectional controls and quoted identifiers are forbidden")
    pos = 0
    visible: list[str] = []
    while token := _TOKEN.search(source, pos):
        visible.append(source[pos:token.start()])
        pos = token.end()
        if token[0] == "/-":
            depth = 1
            while depth:
                end = _BLOCK.search(source, pos)
                if not end:
                    raise ValueError("unterminated Lean block comment")
                depth += 1 if end[0] == "/-" else -1
                pos = end.end()
        elif token.group(1):
            ending = '"' + token.group(1)
            end_pos = source.find(ending, pos)
            if end_pos < 0:
                raise ValueError("unterminated Lean raw string")
            pos = end_pos + len(ending)
        elif token[0] == '"':
            if token.start() and source[token.start() - 1] == "!":
                raise ValueError("string interpolation is not supported in background builds")
            while end := _QUOTED.search(source, pos):
                pos = end.end()
                if end[0] == '"':
                    break
            else:
                raise ValueError("unterminated Lean string")
        visible.append(" " + "\n" * source.count("\n", token.start(), pos))
    visible.append(source[pos:])
    code = "".join(visible)
    allowed_elab_positions = set()
    for option in _OPTION.finditer(code):
        allowed = _ALLOWED_OPTION.match(code, option.end())
        if not allowed:
            raise ValueError("allowed options: numeric maxHeartbeats and maxRecDepth, boolean autoImplicit and Elab.async")
        if allowed.group("async_option"):
            allowed_elab_positions.add(allowed.start("async_option"))
    # Permit the Elab token only where it occurs in the validated option name.
    for forbidden in _FORBIDDEN.finditer(code):
        if forbidden.start() not in allowed_elab_positions:
            raise ValueError(f"forbidden Lean construct {forbidden[0]!r}")
    return list(dict.fromkeys(parse_imports_fast(source)))
