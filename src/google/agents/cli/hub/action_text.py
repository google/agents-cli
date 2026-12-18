# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Free-text action params: the rule a hook declares and the check every value gets.

An actions hook may mark a param `"text": true` (`actions-hook.schema.json`), with
`max_length` (at most and by default `MAX_LENGTH`), an optional `pattern`, an
optional `placeholder` and an optional `hint` (what the pattern allows, in words,
said instead of the pattern when a value misses it). Core checks each value on the
local hub and the team instance alike: not empty, not too long, no control
characters, and the whole value matching the pattern.

A person types the value, so the pattern must never backtrack. It is a safe
subset of regular expressions: a sequence of atoms (a literal character, an escaped
punctuation mark, `.`, `\\d`, `\\w` or a `[...]` class with ranges, `^` negation
and the same escapes), each with an optional `?`, `*`, `+`, `{m}`, `{m,}` or
`{m,n}`. No groups, alternation, anchors, lazy quantifiers or lookarounds. It always
matches the whole value, means what the same text means as a JavaScript `u` regular
expression (`\\d` and `\\w` are ASCII), and runs in time linear in the value's length.

A problem never repeats the value: callers log and audit parameter names only.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from google.agents.cli._text import CONTROL_CHARS

MAX_LENGTH = 1024
MAX_PATTERN_LENGTH = 200
MAX_PLACEHOLDER_LENGTH = 120
MAX_HINT_LENGTH = 200
# The matcher's positions; bounds the work per character.
_MAX_STATES = 256
_MAX_REPEAT = 1024
# Characters a regular expression gives a meaning; outside a class only these and
# `/` may be escaped (the JavaScript `u` rule).
_SYNTAX = frozenset("^$\\.*+?()[]{}|/")
_QUANTIFIER = re.compile(r"\{(\d{1,4})(,(\d{0,4}))?\}")

_CharTest = Callable[[str], bool]


def _digit(c: str) -> bool:
    return "0" <= c <= "9"


def _word(c: str) -> bool:
    return c == "_" or _digit(c) or "a" <= c <= "z" or "A" <= c <= "Z"


def _any(c: str) -> bool:
    # Control characters never reach a match: values with them are refused first.
    return True


_SHORTHANDS: dict[str, _CharTest] = {"d": _digit, "w": _word}


@dataclass(frozen=True)
class _Step:
    test: _CharTest
    optional: bool
    loop: bool


@dataclass(frozen=True)
class _Matcher:
    steps: tuple[_Step, ...]

    def fullmatch(self, value: str) -> bool:
        """Simulate the position set: no backtracking, whatever the pattern."""
        end = len(self.steps)
        optional = sum(1 << i for i, s in enumerate(self.steps) if s.optional)
        loops = sum(1 << i for i, s in enumerate(self.steps) if s.loop)
        accepts: dict[str, int] = {}
        current = _closure(1, optional)
        for char in value:
            mask = accepts.get(char)
            if mask is None:
                mask = sum(1 << i for i, s in enumerate(self.steps) if s.test(char))
                accepts[char] = mask
            moved = current & mask
            current = _closure((moved << 1) | (moved & loops), optional)
            if not current:
                return False
        return bool(current >> end & 1)


def _closure(positions: int, optional: int) -> int:
    """`positions` plus every position reached by skipping optional steps."""
    while True:
        grown = positions | ((positions & optional) << 1)
        if grown == positions:
            return positions
        positions = grown


@dataclass(frozen=True)
class TextRule:
    """What a hook allows in one text param."""

    max_length: int = MAX_LENGTH
    pattern: str | None = None
    placeholder: str | None = None
    hint: str | None = None
    _matcher: _Matcher | None = field(default=None, compare=False, repr=False)

    def wire(self) -> dict[str, Any]:
        body: dict[str, Any] = {"text": True, "max_length": self.max_length}
        if self.pattern is not None:
            body["pattern"] = self.pattern
        if self.placeholder is not None:
            body["placeholder"] = self.placeholder
        if self.hint is not None:
            body["hint"] = self.hint
        return body


ANY_TEXT = TextRule()


def parse_text_rule(raw: Mapping[str, Any]) -> TextRule:
    """The rule of a hook's text param; ValueError says what is wrong with it."""
    max_length = raw.get("max_length", MAX_LENGTH)
    if (
        not isinstance(max_length, int)
        or isinstance(max_length, bool)
        or not 1 <= max_length <= MAX_LENGTH
    ):
        raise ValueError(f"max_length must be a whole number from 1 to {MAX_LENGTH}.")
    pattern = raw.get("pattern")
    matcher = None
    if pattern is not None:
        if not isinstance(pattern, str):
            raise ValueError("pattern must be a string.")
        matcher = _compile(pattern)
    placeholder = raw.get("placeholder")
    if placeholder is not None and (
        not isinstance(placeholder, str)
        or len(placeholder) > MAX_PLACEHOLDER_LENGTH
        or CONTROL_CHARS.search(placeholder)
    ):
        raise ValueError(
            f"placeholder must be one line of at most {MAX_PLACEHOLDER_LENGTH} characters."
        )
    hint = raw.get("hint")
    if hint is not None and (
        not isinstance(hint, str)
        or not 1 <= len(hint) <= MAX_HINT_LENGTH
        or CONTROL_CHARS.search(hint)
    ):
        raise ValueError(f"hint must be one line of 1 to {MAX_HINT_LENGTH} characters.")
    return TextRule(max_length, pattern, placeholder, hint, matcher)


def value_problem(value: str, rule: TextRule = ANY_TEXT) -> str | None:
    """Why `value` does not fit `rule`, as the end of a sentence, or None.

    It never quotes the value.
    """
    if not value:
        return "must not be empty."
    if len(value) > rule.max_length:
        return f"must be at most {rule.max_length} characters."
    if CONTROL_CHARS.search(value):
        return "must not contain control characters."
    if rule._matcher is not None and not rule._matcher.fullmatch(value):
        return f"must be {rule.hint}." if rule.hint else f"must match {rule.pattern}."
    return None


def _compile(pattern: str) -> _Matcher:
    """The matcher for a pattern in the safe subset; ValueError otherwise."""
    if not 1 <= len(pattern) <= MAX_PATTERN_LENGTH or CONTROL_CHARS.search(pattern):
        raise ValueError(
            f"pattern must be one line of 1 to {MAX_PATTERN_LENGTH} characters."
        )
    steps: list[_Step] = []
    i = 0
    while i < len(pattern):
        test, i = _atom(pattern, i)
        low, high, i = _repeat(pattern, i)
        if high is None:
            steps += [_Step(test, False, False)] * low + [_Step(test, True, True)]
        else:
            steps += [_Step(test, False, False)] * low
            steps += [_Step(test, True, False)] * (high - low)
        if len(steps) > _MAX_STATES:
            raise ValueError(
                f"pattern is too long to check: keep repeats under {_MAX_STATES} in all."
            )
    return _Matcher(tuple(steps))


def _unsupported(pattern: str, at: int) -> ValueError:
    return ValueError(
        f"pattern uses {pattern[at]!r} at {at}, outside the subset core checks: "
        "characters, escapes, ., \\d, \\w and [...] classes, each with ?, *, + or "
        "{m,n}; no groups, alternation or anchors."
    )


def _atom(pattern: str, i: int) -> tuple[_CharTest, int]:
    char = pattern[i]
    if char == "[":
        return _class(pattern, i + 1)
    if char == ".":
        return _any, i + 1
    if char == "\\":
        escaped = pattern[i + 1 : i + 2]
        if escaped in _SHORTHANDS:
            return _SHORTHANDS[escaped], i + 2
        if escaped and escaped in _SYNTAX:
            return _equals(escaped), i + 2
        raise _unsupported(pattern, i)
    if char in _SYNTAX:
        raise _unsupported(pattern, i)
    return _equals(char), i + 1


def _equals(char: str) -> _CharTest:
    return lambda c: c == char


def _class(pattern: str, i: int) -> tuple[_CharTest, int]:
    """A `[...]` class from just after its `[`; ranges, `^`, `\\d`, `\\w` and escapes."""
    start = i - 1
    negated = pattern[i : i + 1] == "^"
    if negated:
        i += 1
    tests: list[_CharTest] = []
    first = True
    while True:
        if i >= len(pattern):
            raise ValueError(f"pattern has a [ at {start} with no ].")
        char = pattern[i]
        if char == "]" and not first:
            break
        if char == "]" or char == "[":
            raise _unsupported(pattern, i)
        low, shorthand, i = _class_char(pattern, i)
        first = False
        if shorthand is not None:
            if pattern[i : i + 1] == "-" and pattern[i + 1 : i + 2] not in ("]", ""):
                raise _unsupported(pattern, i)
            tests.append(shorthand)
            continue
        if pattern[i : i + 1] == "-" and pattern[i + 1 : i + 2] not in ("]", ""):
            high, high_shorthand, after = _class_char(pattern, i + 1)
            if high_shorthand is not None or high < low:
                raise _unsupported(pattern, i)
            tests.append(lambda c, lo=low, hi=high: lo <= c <= hi)
            i = after
            continue
        tests.append(_equals(low))
    found = tuple(tests)
    if negated:
        return (lambda c: not any(t(c) for t in found)), i + 1
    return (lambda c: any(t(c) for t in found)), i + 1


def _class_char(pattern: str, i: int) -> tuple[str, _CharTest | None, int]:
    """One character of a class, or a `\\d`/`\\w` shorthand."""
    char = pattern[i]
    if char != "\\":
        return char, None, i + 1
    escaped = pattern[i + 1 : i + 2]
    if escaped in _SHORTHANDS:
        return "", _SHORTHANDS[escaped], i + 2
    if escaped and (escaped in _SYNTAX or escaped == "-"):
        return escaped, None, i + 2
    raise _unsupported(pattern, i)


def _repeat(pattern: str, i: int) -> tuple[int, int | None, int]:
    """The quantifier after an atom as (least, most or None for no limit, next index)."""
    char = pattern[i : i + 1]
    if char in ("?", "*", "+"):
        low, high = {"?": (0, 1), "*": (0, None), "+": (1, None)}[char]
        i += 1
    elif char == "{":
        found = _QUANTIFIER.match(pattern, i)
        if found is None:
            raise _unsupported(pattern, i)
        low = int(found.group(1))
        if found.group(2) is None:
            high = low
        else:
            high = int(found.group(3)) if found.group(3) else None
        if low > _MAX_REPEAT or (high is not None and not low <= high <= _MAX_REPEAT):
            raise ValueError(
                f"pattern has a bad repeat at {i}: use {{m,n}} with m <= n <= {_MAX_REPEAT}."
            )
        i = found.end()
    else:
        return 1, 1, i
    if pattern[i : i + 1] in ("?", "*", "+", "{"):
        raise _unsupported(pattern, i)
    return low, high, i
