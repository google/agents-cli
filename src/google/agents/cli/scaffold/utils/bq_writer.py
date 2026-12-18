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

"""Add the BigQuery Agent Analytics writer to the agent file of an existing ADK project.

`app/agent.py` is the user's file, so the patch is narrow: it recognises one shape (a
module-level `app = App(...)` call that has no `plugins=` or passes `plugins=_plugins`),
adds the template's writer block above it, and does nothing when the writer is already
there. Any other shape is left untouched and the exact snippet is returned instead.
"""

from __future__ import annotations

import ast
import collections
import dataclasses
import pathlib
import re
import tomllib

import jinja2

from google.agents.cli._defaults import DEFAULT_REGION
from google.agents.cli._project import find_project_config
from google.agents.cli.deploy._bq_telemetry import SQL_DIR, uses_bq_analytics

TEMPLATE = SQL_DIR.parents[1] / "agent.py"
_NEEDED_NAMES = (
    "_default_bq_dataset_id",
    "_bq_enabled",
    "_project_id",
    "_dataset_id",
    "_location",
    "_ensure_bq_objects",
    "_strip_prompt_history",
)


@dataclasses.dataclass
class WriterPatch:
    """What `add_writer` did: `status` is `added`, `present` or `manual`."""

    status: str
    snippet: str = ""
    reason: str = ""


def _render(region: str = DEFAULT_REGION, project_name: str = "agent") -> str:
    return jinja2.Template(TEMPLATE.read_text(encoding="utf-8")).render(
        cookiecutter={
            "bq_analytics": True,
            "default_model": "",
            "default_region": region,
            "project_name": project_name,
            "root_agent_name": "",
            "agent_directory": "app",
            "app_name": "app",
        }
    )


def _pieces(region: str = DEFAULT_REGION) -> tuple[str, str, str]:
    """The template's `_plugins`, local-events and BigQuery blocks, as rendered."""
    text = _render(region)
    start = text.index("_plugins = []")
    bq = text.index("def _default_bq_dataset_id(")
    end = text.index("\napp = App(")
    local = text[start:bq].rstrip() + "\n"
    head, _, rest = local.partition("\n")
    return head + "\n", rest.lstrip("\n"), text[bq:end].rstrip() + "\n"


# What Python's tokenizer, and so `ast`, counts as a line end. `str.splitlines` also
# splits on \x0c, \x85 and \u2028, which would put every offset after one out of place.
_LINE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+$")


def _split(source: str) -> list[str]:
    return _LINE.findall(source)


def _block(assigned: set[str], *, region: str = DEFAULT_REGION) -> str:
    """The template's writer code, minus what the file already defines."""
    decl, local, bq = _pieces(region)
    block = ("" if "_plugins" in assigned else decl) + (
        "" if "_local_events" in assigned else local
    )
    return (block + "\n" if block else "") + bq


def snippet(assigned: set[str] | None = None, *, region: str = DEFAULT_REGION) -> str:
    """The code to add above `app = App(...)`, as valid Python.

    The caller says in prose to keep only the imports the file lacks. A file that
    already defines `_plugins` does not get it reset.
    """
    return (
        "import logging\nimport os\nimport re\nimport threading\n\n"
        f"{_block(assigned or set(), region=region)}"
    )


def _assigned(tree: ast.Module) -> set[str]:
    """Top-level names the file defines."""
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.add(node.name)
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign | ast.AugAssign):
            targets = [node.target]
        for t in targets:
            for sub in ast.walk(t):
                if isinstance(sub, ast.Name):
                    names.add(sub.id)
    return names


def _app_call(tree: ast.Module) -> ast.Call | None:
    calls = [
        n.value
        for n in tree.body
        if isinstance(n, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "app" for t in n.targets)
        and isinstance(n.value, ast.Call)
        and getattr(n.value.func, "id", "") == "App"
    ]
    return calls[0] if len(calls) == 1 else None


def _imported(tree: ast.Module, before: int) -> set[str]:
    """Modules imported at top level on a line before `before`."""
    return {
        a.asname or a.name
        for n in tree.body
        if isinstance(n, ast.Import) and n.lineno < before
        for a in n.names
    }


def _has_trailing_comma(tail: str) -> bool:
    return "," in re.sub(r"#[^\r\n]*", "", tail)


def _dump(node: ast.AST) -> str:
    return ast.dump(node, include_attributes=False)


def _only_adds(
    original: ast.Module, patched: ast.Module, inserted: list[ast.stmt], add_plugins: bool
) -> bool:
    """The patched module is the original plus `inserted`, and `App` gains `plugins=`."""
    old_call, new_call = _app_call(original), _app_call(patched)
    if old_call is None or new_call is None:
        return False
    extra = ["keyword(arg='plugins', value=Name(id='_plugins', ctx=Load()))"]
    want_kw = [_dump(k) for k in old_call.keywords] + (extra if add_plugins else [])
    if (
        _dump(old_call.func) != _dump(new_call.func)
        or [_dump(a) for a in old_call.args] != [_dump(a) for a in new_call.args]
        or [_dump(k) for k in new_call.keywords] != want_kw
    ):
        return False

    def keep(tree: ast.Module, call: ast.Call) -> list[str]:
        return [
            "app" if getattr(n, "value", None) is call else _dump(n) for n in tree.body
        ]

    old = keep(original, old_call)
    new = keep(patched, new_call)
    extras = collections.Counter(_dump(n) for n in inserted)
    i = 0
    for item in new:
        if i < len(old) and item == old[i]:
            i += 1
        elif extras[item] > 0:
            extras[item] -= 1
        else:
            return False
    return i == len(old) and not +extras


def patch_agent_source(source: str, *, region: str = DEFAULT_REGION) -> str | None:
    """The source with the writer added, or None when it is not safe to patch.

    All edits are insertions applied bottom-up so earlier offsets stay valid, line
    endings follow the file, and the result must differ from the original only by the
    inserted statements and `plugins=_plugins` on `App(...)`.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    call = _app_call(tree)
    if call is None or call.end_lineno is None:
        return None
    assigned = _assigned(tree)
    if assigned & set(_NEEDED_NAMES):
        return None
    plugins = [k for k in call.keywords if k.arg == "plugins"]
    declared = "_plugins" in assigned
    if any(k.arg is None for k in call.keywords):
        return None
    if plugins:
        value = plugins[0].value
        if not (declared and isinstance(value, ast.Name) and value.id == "_plugins"):
            return None
    lines = _split(source)
    off = [0]
    for line in lines:
        off.append(off[-1] + len(line))
    eol = "\r\n" if "\r\n" in source else "\r" if "\r" in source else "\n"
    edits: list[tuple[int, int, str]] = []  # (offset, order at a tie, text)

    if not plugins:
        args = [*call.args, *call.keywords]
        if not args or call.end_lineno == call.lineno:
            return None
        if lines[call.end_lineno - 1].strip() != ")":
            return None
        last = max(args, key=lambda n: (n.end_lineno or 0, n.end_col_offset or 0))
        row = (last.end_lineno or 1) - 1
        last_end = off[row] + len(
            lines[row].encode()[: last.end_col_offset].decode(errors="strict")
        )
        close = off[call.end_lineno - 1]
        if not _has_trailing_comma(source[last_end:close]):
            edits.append((last_end, 0, ","))
        edits.append((close, 0, "    plugins=_plugins," + eol))

    stmt = next(n for n in tree.body if isinstance(n, ast.Assign) and n.value is call)
    block = _block(assigned, region=region)
    edits.append((off[stmt.lineno - 1], 1, block + "\n\n"))

    imports = "".join(
        f"import {m}\n"
        for m in ("logging", "os", "re", "threading")
        if m not in _imported(tree, stmt.lineno)
    )
    if imports:
        before = [
            n
            for n in tree.body
            if isinstance(n, ast.Import | ast.ImportFrom) and n.lineno < stmt.lineno
        ]
        first = tree.body[0]
        is_doc = (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        )
        if before:
            at = off[before[-1].end_lineno or before[-1].lineno]
        elif is_doc:
            at = off[first.end_lineno or first.lineno]
        else:
            at = off[first.lineno - 1]
        edits.append((at, 0, imports))

    patched = source
    for pos, _, text in sorted(edits, key=lambda e: (e[0], e[1]), reverse=True):
        if "\n" in text:
            text = text.replace("\r\n", "\n").replace("\n", eol)
        patched = patched[:pos] + text + patched[pos:]
    try:
        new_tree = ast.parse(patched)
        inserted = ast.parse(imports).body + ast.parse(block).body
    except (SyntaxError, ValueError):
        return None
    if not _only_adds(tree, new_tree, inserted, not plugins):
        return None
    return patched


def add_writer(
    agent_dir: pathlib.Path, *, write: bool = True, region: str | None = None
) -> WriterPatch:
    """Patch `<agent_dir>/agent.py`; never raises on an agent file it does not know.

    With `write=False`, report what would happen and touch nothing.
    """
    if region is None:
        cfg = find_project_config(agent_dir)
        region = cfg.region if cfg is not None else DEFAULT_REGION
    path = agent_dir / "agent.py"
    if uses_bq_analytics(agent_dir):
        return WriterPatch("present")
    try:
        with open(path, encoding="utf-8", newline="") as f:
            source = f.read()
    except (OSError, UnicodeDecodeError):
        return WriterPatch("manual", snippet(region=region), f"{path} could not be read")
    patched = patch_agent_source(source, region=region)
    if patched is None:
        try:
            assigned = _assigned(ast.parse(source))
        except (SyntaxError, ValueError):
            assigned = set()
        reason = f"{path} has no `app = App(...)` shape this can patch"
        if re.search(r"\bplugins\s*=\s*(?!_plugins\b)", source):
            reason += (
                ". It already passes `plugins=`: append the `_plugins` items to "
                "your plugins list instead of passing `plugins=_plugins`"
            )
        return WriterPatch("manual", snippet(assigned, region=region), reason)
    if write:
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(patched)
    return WriterPatch("added")


EXTRA = "bigquery-analytics"
_NAME = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[([^\]]*)\])?", re.S)


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _dependency_strings(text: str) -> list[tuple[int, int]] | None:
    """Offsets of each single-line quoted element of `[project].dependencies`.

    None when the table or key is missing, or the array holds a multi-line string.
    """
    table = re.search(r"^\[project\][ \t]*(?:#[^\r\n]*)?\r?$", text, re.M)
    if table is None:
        return None
    nxt = re.search(r"^\[", text[table.end() :], re.M)
    end = table.end() + nxt.start() if nxt else len(text)
    key = re.search(r"^dependencies[ \t]*=[ \t]*\[", text[table.end() : end], re.M)
    if key is None:
        return None
    found: list[tuple[int, int]] = []
    pos = table.end() + key.end()
    while pos < end:
        ch = text[pos]
        if ch in "\"'":
            if text.startswith(ch * 3, pos):
                return None
            stop = pos + 1
            while stop < end and text[stop] != ch and text[stop] not in "\r\n":
                stop += 2 if ch == '"' and text[stop] == "\\" else 1
            if stop >= end or text[stop] != ch:
                return None
            found.append((pos, stop + 1))
            pos = stop
        elif ch == "#":
            while pos < end and text[pos] not in "\r\n":
                pos += 1
            continue
        elif ch == "]":
            return found
        pos += 1
    return None


def ensure_extra(pyproject: pathlib.Path, *, write: bool = True) -> str:
    """Add `bigquery-analytics` to every `google-adk` entry of `project.dependencies`.

    Returns `added`, `present` (all already have it) or `not_found` (no such entry, or
    a file this cannot read). Only the matching strings change, so the rest of the file
    keeps its formatting; comments, optional dependencies and groups are never touched.
    """
    try:
        with open(pyproject, encoding="utf-8", newline="") as f:
            text = f.read()
        tomllib.loads(text)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return "not_found"
    spans = _dependency_strings(text)
    if spans is None:
        return "not_found"
    edits: list[tuple[int, int, str]] = []
    matched = False
    for start, stop in spans:
        literal = text[start:stop]
        entry = literal[1:-1]
        try:
            value = tomllib.loads(f"x = {literal}")["x"]
        except tomllib.TOMLDecodeError:
            continue
        m = _NAME.match(value)
        if value != entry or not m or _norm(m.group(1)) != "google-adk":
            continue
        matched = True
        extras = [e.strip() for e in (m.group(2) or "").split(",") if e.strip()]
        if EXTRA in {_norm(e) for e in extras}:
            continue
        new = f"{m.group(1)}[{','.join([*extras, EXTRA])}]{value[m.end() :]}"
        edits.append((start, stop, f"{literal[0]}{new}{literal[0]}"))
    if not matched:
        return "not_found"
    if not edits:
        return "present"
    if write:
        for start, stop, new in reversed(edits):
            text = text[:start] + new + text[stop:]
        with open(pyproject, "w", encoding="utf-8", newline="") as f:
            f.write(text)
    return "added"
