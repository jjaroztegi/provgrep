"""The code of a result with its attribution, to paste into another file.

REUSE 3.3 snippet tags (https://reuse.software/spec-3.3/): the copyright and license of a part
of a file, in comments around it. Each copyright statement found becomes a
SPDX-SnippetCopyrightText line; with none found, the holders are named as the spec's examples
do, "Contributors to <project> <url>", since code without a notice still has authors.
"""

import re

from provgrep.search import Result

# What starts a line comment, by language; every other indexed language takes //.
_COMMENT = {
    **dict.fromkeys(("python", "julia", "nim"), "#"),
    **dict.fromkeys(("ada", "haskell", "lua", "teal"), "--"),
    **dict.fromkeys(("commonlisp", "racket"), ";;"),
    "erlang": "%%",
    "fortran": "!",
}
_BLOCK = {"ocaml": ("(* ", " *)")}  # no line comments: each line is a comment of its own
# What ends or opens something inside an OCaml comment: its own marks, and strings, which are read
# in comments too ("..." and {|...|}).
_INSIDE = {"ocaml": (("(*", "( *"), ("*)", "* )"), ('"', "'"), ("{", "{ "))}
_PREFIX = re.compile(r"^\s*(copyright\b\s*)?((\(c\)|©)\s*)?", re.IGNORECASE)


def reuse_snippet(result: Result) -> str | None:
    """The code between REUSE snippet tags; None when the code is not shown (link only)."""
    if result.code is None:
        return None
    loc = result.location
    mark = _COMMENT.get(result.language, "//")
    opening, closing = _BLOCK.get(result.language, (f"{mark} ", ""))
    holders = [h for n in loc.license.notices if (h := _PREFIX.sub("", n).strip())]
    if not holders:
        holders = [f"Contributors to {loc.repo} <https://github.com/{loc.repo}>"]
    lines = [
        "SPDX-SnippetBegin",
        *(f"SPDX-SnippetCopyrightText: {h}" for h in holders),
        f"SPDX-License-Identifier: {loc.license.expression}",
        f"Source: {loc.url}",
    ]
    for mark, harmless in _INSIDE.get(result.language, ()):
        lines = [line.replace(mark, harmless) for line in lines]
    # Any line break in a notice, those that only JavaScript takes for one too, would end a comment.
    head = "\n".join(f"{opening}{' '.join(line.split())}{closing}" for line in lines)
    return f"{head}\n{result.code.rstrip()}\n{opening}SPDX-SnippetEnd{closing}\n"
