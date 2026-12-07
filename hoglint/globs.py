"""One glob translator for every dialect hoglint reads.

`**` spans directories, `*` and `?` stay inside one segment. Braces differ by dialect: in label
assignments `{name}` captures one segment, in turbo inputs `{a,b}` picks one alternative, and in
CODEOWNERS they are plain characters.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from functools import cache

CAPTURE_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


class Braces(StrEnum):
    CAPTURE = "capture"
    ALTERNATION = "alternation"
    LITERAL = "literal"


@dataclass(frozen=True, slots=True)
class Token:
    """One piece of a glob: its regex text and where it sits in the pattern. A literal token is
    one character that matches only itself."""

    regex: str
    start: int
    end: int
    literal: bool


def tokens(pattern: str, braces: Braces) -> list[Token]:
    out: list[Token] = []
    seen: set[str] = set()
    depth = 0
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if pattern.startswith("**/", index):
            out.append(Token("(?:.*/)?", index, index + 3, False))
            index += 3
            continue
        if pattern.startswith("**", index):
            out.append(Token(".*", index, index + 2, False))
            index += 2
            continue
        if char == "{" and braces is Braces.CAPTURE:
            end = pattern.index("}", index)
            name = pattern[index + 1 : end]
            out.append(Token(f"(?P={name})" if name in seen else f"(?P<{name}>[^/]+)", index, end + 1, False))
            seen.add(name)
            index = end + 1
            continue
        if char == "*":
            out.append(Token("[^/]*", index, index + 1, False))
        elif char == "?":
            out.append(Token("[^/]", index, index + 1, False))
        elif char == "{" and braces is Braces.ALTERNATION:
            out.append(Token("(?:", index, index + 1, False))
            depth += 1
        elif char == "}" and depth:
            out.append(Token(")", index, index + 1, False))
            depth -= 1
        elif char == "," and depth:
            out.append(Token("|", index, index + 1, False))
        else:
            out.append(Token(re.escape(char), index, index + 1, True))
        index += 1
    return out


def translate(pattern: str, braces: Braces) -> str:
    """The regex text of a glob, without anchors."""
    return "".join(token.regex for token in tokens(pattern, braces))


def literal_ends(pattern: str, braces: Braces) -> tuple[str, str]:
    """The text every match of the glob starts with and ends with: the pattern before its first
    token that is not a literal character, and after its last."""
    special = [token for token in tokens(pattern, braces) if not token.literal]
    if not special:
        return pattern, pattern
    return pattern[: special[0].start], pattern[special[-1].end :]


@cache
def compile_glob(pattern: str, braces: Braces = Braces.CAPTURE) -> re.Pattern[str]:
    return re.compile(translate(pattern, braces) + r"\Z")


@cache
def guarded_glob(pattern: str) -> tuple[str, str, re.Pattern[str]]:
    prefix, suffix = literal_ends(pattern, Braces.CAPTURE)
    return prefix, suffix, compile_glob(pattern)


def glob_matches(pattern: str, path: str) -> bool:
    """Whether a capture glob matches the whole path. The literal ends turn most paths away
    first: a regex of several `**/` backtracks through every directory of a deep path."""
    prefix, suffix, regex = guarded_glob(pattern)
    return path.startswith(prefix) and path.endswith(suffix) and regex.match(path) is not None


def alternatives(text: str) -> list[str]:
    """The texts that the `{a,b}` groups of `text` spell, in order: `x/{a,b}` is `x/a`, `x/b`."""
    start = text.find("{")
    end = text.find("}", start)
    if start == -1 or end == -1:
        return [text]
    head, choices, tail = text[:start], text[start + 1 : end].split(","), alternatives(text[end + 1 :])
    return [head + choice + rest for choice in choices for rest in tail]
