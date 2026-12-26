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
    r"term_elab|command_elab|tactic_elab|builtin_term_elab|builtin_command_elab|builtin_tactic_elab|"
    r"elab_attribute|builtin_elab|scoped_elab|term_parser|command_parser|tactic_parser|builtin_parser|"
    r"register_parser|register_command|declare_parser|"
    r"initialize|builtin_initialize|run_cmd|run_meta|run_tac|run_elab|IO|Lake|System|Meta|Elab)\b"
)
_OPTION = re.compile(r"\bset_option\b")
_OPTION_ARGUMENTS = re.compile(
    r"\s+(?P<name>[\w.]+)\s+(?P<value>[0-9]+(?:_[0-9]+)*|true|false)(?![\w.])"
)
_NAT_OPTIONS = frozenset({
    "exponentiation.threshold",
    "maxErrors",
    "maxHeartbeats",
    "maxRecDepth",
    "maxSynthPendingDepth",
    "synthInstance.maxHeartbeats",
    "synthInstance.maxSize",
})
_BOOL_OPTIONS = frozenset({
    "Elab.async",
    "autoImplicit",
    "backward.defeqAttrib.useBackward",
    "backward.dsimp.instances",
    "backward.inferInstanceAs.wrap.reuseSubInstances",
    "backward.isDefEq.lazyProjDelta",
    "backward.isDefEq.lazyWhnfCore",
    "backward.isDefEq.respectTransparency",
    "backward.isDefEq.respectTransparency.instanceSearchTypes",
    "backward.isDefEq.respectTransparency.types",
    "checkBinderAnnotations",
    "cleanup.letToHave",
    "genCtorIdx",
    "genInjectivity",
    "genSizeOf",
    "genSizeOfSpec",
    "hygiene",
    "lang.lemmaCmd",
    "linter.auxLemma",
    "linter.checkUnivs",
    "linter.dupNamespace",
    "linter.mathlibStandardSet",
    "linter.missingDocs",
    "linter.privateModule",
    "linter.style.header",
    "linter.style.longLine",
    "linter.style.multiGoal",
    "linter.unnecessarySeqFocus",
    "linter.unusedSectionVars",
    "linter.unusedSimpArgs",
    "linter.unusedVariables",
    "pp.unicode.fun",
    "quotPrecheck",
    "relaxedAutoImplicit",
    "smartUnfolding",
    "synthInstance.checkSynthOrder",
    "warn.classDefReducibility",
    "warn.sorry",
})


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
        args = _OPTION_ARGUMENTS.match(code, option.end())
        if not args:
            raise ValueError("set_option requires an option name and a natural number or boolean value")
        name, value = args.group("name", "value")
        allowed = _BOOL_OPTIONS if value in {"true", "false"} else _NAT_OPTIONS
        if name not in allowed:
            raise ValueError(f"unsupported background Lean option or value: {name} {value}")
        if name == "Elab.async":
            allowed_elab_positions.add(args.start("name"))
    # Permit the Elab token only where it occurs in the validated option name.
    for forbidden in _FORBIDDEN.finditer(code):
        if forbidden.start() not in allowed_elab_positions:
            raise ValueError(f"forbidden Lean construct {forbidden[0]!r}")
    return list(dict.fromkeys(parse_imports_fast(source)))
