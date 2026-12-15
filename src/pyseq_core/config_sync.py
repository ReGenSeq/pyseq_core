"""Keep the local config files in sync with the sequencer package defaults.

The local files, ``~/.config/pyseq/machine_settings.yaml`` and
``~/.config/pyseq/default.toml``, are commented templates: the whole package
resource file with every line commented out, except the values the user
overrides. A plain parse of the local file therefore gives only the overrides,
which are merged over the package defaults when they are loaded.

Layout of a local file::

    # pyseq-managed package=pyseq2500 sha256=<hash>  (...)
    # Lines that start with '#' and no space are package defaults. ...
    ## Prose comment from the package
    #name: Test                       <- package default, commented out
    #Test:
    Test:                             <- parent of an override, uncommented
    #  PumpA: &pump
      PumpA:
        # my note                     <- user note, kept above its key
    #    steps: 48000
        steps: 24000  # inline note   <- user override, below its default

- Package lines start with ``#`` and then a non space character, or with ``#``
  and at least two spaces (indented YAML). User notes start with ``# `` or are
  indented, so the two can be told apart and the package text the file was made
  from can be read back.
- The header records the package and the sha256 of the package file. When the
  hash changes, or the file has no header (an old full copy, from before this
  module), the file is backed up to ``backups/`` and regenerated from the new
  package text with the overrides re-applied.
- Overrides are matched by key path, never by line position.

Limits of the line based renderer:

- YAML anchors and aliases are resolved per line. Overriding an anchored value
  does not change the places that alias it, they keep the package value.
- Overrides inherited through ``<<: *anchor`` or an alias have no package line;
  they are inserted at the end of their parent's block.
- TOML arrays of tables (``[[table]]``) are not supported.
- If the rendered file would not load back to the same overrides, it is not
  written; the old file is kept and a warning is logged.

This module must not import :mod:`pyseq_core.utils`, which imports it.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any, Iterator, Optional, Union

import tomlkit
import yaml

LOGGER = logging.getLogger("PySeq")

KeyPath = tuple[Any, ...]
Message = tuple[int, str]

HEADER_PREFIX = "# pyseq-managed"
HEADER_RE = re.compile(r"^# pyseq-managed package=(\S+) sha256=([0-9a-fA-F]+)")
HEADER_NOTE = (
    "(uncomment a line to override; regenerated when the package changes; "
    "backups in ~/.config/pyseq/backups/)"
)
HELP_LINE = (
    "# Lines that start with '#' and no space are package defaults. "
    "Delete the '#' to override a value. Write your own notes as '# note'."
)
MARKER = "# Not in package defaults"

_MISSING = object()


# --- small helpers ---------------------------------------------------------


def package_hash(data: bytes) -> str:
    """sha256 of the package resource file."""
    return hashlib.sha256(data).hexdigest()


def plain_copy(obj: Any) -> Any:
    """Deep copy dicts and lists without keeping shared objects.

    `copy.deepcopy` keeps YAML aliases shared, so changing `B` would also
    change `A` in ``A: &x ...`` / ``B: *x``.
    """
    if isinstance(obj, dict):
        return {k: plain_copy(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [plain_copy(v) for v in obj]
    return obj


def _dotted(path: KeyPath) -> str:
    return ".".join(str(k) for k in path)


def parse_text(text: str, fmt: str) -> dict:
    """Parse YAML or TOML text to plain python, ignoring comments."""
    if fmt == "yaml":
        data = yaml.safe_load(text)
    elif fmt == "toml":
        data = tomlkit.parse(text).unwrap()
    else:
        raise ValueError(f"Unknown config format {fmt!r}")
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"Config should be a mapping, not {type(data).__name__}")
    return data


def _split_comment(line: str) -> tuple[str, str]:
    """Split a YAML/TOML line into code and inline comment (with its '#')."""
    quote = ""
    i = 0
    while i < len(line):
        c = line[i]
        prev = line[i - 1] if i else " "
        if quote:
            if c == "\\" and quote == '"':
                i += 2
                continue
            if c == quote:
                quote = ""
        elif c in "\"'" and prev in " \t:[{,=":
            quote = c
        elif c == "#" and prev in " \t":
            return line[:i].rstrip(), line[i:].rstrip()
        i += 1
    return line.rstrip(), ""


def _is_package_line(line: str) -> bool:
    """A commented package line: '#' then non space, or '#' then 2+ spaces."""
    if len(line) < 2 or line[0] != "#":
        return False
    rest = line[1:]
    if not rest[0].isspace():
        return True
    return rest.startswith("  ")


# --- line maps ---------------------------------------------------------------


@dataclass
class _Line:
    """What a line of a config file is, and the key path it belongs to."""

    kind: str  # blank, comment, key, cont, merge, header
    path: KeyPath = ()
    indent: int = 0
    key_text: str = ""
    block: bool = False  # YAML key whose value is a nested block
    table: KeyPath = ()  # TOML table the line is in


_YAML_KEY = re.compile(
    r"""^(?P<key>"(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^\s#'"{}\[\],&*!|>%@`-][^#]*?|-\S[^#]*?)"""
    r"""\s*:(?=\s|$)(?P<rest>.*)$"""
)


def _yaml_key(text: str) -> Any:
    try:
        key = yaml.safe_load(text)
    except yaml.YAMLError:
        return text
    if key is None or isinstance(key, (dict, list)):
        return text
    return key


def _is_item(content: str) -> bool:
    return content == "-" or content.startswith("- ")


def map_yaml(lines: list[str]) -> list[_Line]:
    """Map each YAML line to a key path using an indentation stack.

    Sequence items, flow collections and other continuation lines belong to
    the key that owns them. ``<<: *anchor`` lines get the path of their parent.
    """
    out: list[_Line] = []
    stack: list[tuple[int, Any]] = []
    last_key: Optional[_Line] = None
    seq: Optional[tuple[int, KeyPath]] = None  # item indent, owner path
    for raw in lines:
        s = raw.rstrip()
        content = s.lstrip(" ")
        ind = len(s) - len(content)
        if not content:
            out.append(_Line("blank"))
            continue
        if content.startswith("#"):
            out.append(_Line("comment", indent=ind))
            continue
        if seq is not None:
            if ind > seq[0] or (ind == seq[0] and _is_item(content)):
                out.append(_Line("cont", seq[1], ind))
                continue
            seq = None
        if last_key is not None and not last_key.block and ind > last_key.indent:
            out.append(_Line("cont", last_key.path, ind))
            continue
        if _is_item(content):
            while stack and stack[-1][0] > ind:
                stack.pop()
            owner = tuple(k for _, k in stack)
            seq = (ind, owner)
            out.append(_Line("cont", owner, ind))
            continue
        m = _YAML_KEY.match(content)
        if m is None:
            out.append(_Line("cont", last_key.path if last_key else (), ind))
            continue
        key_text = m.group("key")
        while stack and stack[-1][0] >= ind:
            stack.pop()
        parent = tuple(k for _, k in stack)
        if key_text == "<<":
            out.append(_Line("merge", parent, ind, key_text))
            continue
        value = _split_comment(m.group("rest"))[0].strip()
        block = value == "" or re.fullmatch(r"&\S+", value) is not None
        path = parent + (_yaml_key(key_text),)
        stack.append((ind, path[-1]))
        last_key = _Line("key", path, ind, key_text, block)
        out.append(last_key)
    return out


_TOML_PART = r"""(?:[A-Za-z0-9_-]+|"(?:[^"\\]|\\.)*"|'[^']*')"""
_TOML_DOTTED = rf"{_TOML_PART}(?:\s*\.\s*{_TOML_PART})*"
_TOML_KEY = re.compile(rf"^\s*({_TOML_DOTTED})\s*=")
_TOML_HEADER = re.compile(rf"^\s*(\[\[?)\s*({_TOML_DOTTED})\s*\]\]?\s*(#.*)?$")


def _toml_keys(text: str) -> KeyPath:
    keys = []
    for part in re.findall(_TOML_PART, text):
        if part.startswith('"'):
            keys.append(json.loads(part))
        elif part.startswith("'"):
            keys.append(part[1:-1])
        else:
            keys.append(part)
    return tuple(keys)


def _toml_complete(text: str) -> bool:
    try:
        tomlkit.parse(text)
    except Exception:
        return False
    return True


def map_toml(lines: list[str]) -> list[_Line]:
    """Map each TOML line to a key path: ``[table]`` headers plus ``key =``."""
    out: list[_Line] = []
    table: KeyPath = ()
    array_table = False
    pending: Optional[tuple[KeyPath, str]] = None  # multi-line value
    for raw in lines:
        if pending is not None:
            out.append(_Line("cont", pending[0], table=table))
            text = pending[1] + "\n" + raw
            pending = None if _toml_complete(text) else (pending[0], text)
            continue
        s = raw.strip()
        if not s:
            out.append(_Line("blank", table=table))
            continue
        if s.startswith("#"):
            out.append(_Line("comment", table=table))
            continue
        h = _TOML_HEADER.match(raw)
        if h:
            table = _toml_keys(h.group(2))
            array_table = h.group(1) == "[["
            out.append(_Line("header", table, table=table))
            continue
        if array_table:
            out.append(_Line("cont", table, table=table))
            continue
        k = _TOML_KEY.match(raw)
        if k:
            path = table + _toml_keys(k.group(1))
            out.append(_Line("key", path, key_text=k.group(1), table=table))
            if not _toml_complete(s):
                pending = (path, s)
            continue
        out.append(_Line("cont", out[-1].path if out else (), table=table))
    return out


def _map(lines: list[str], fmt: str) -> list[_Line]:
    return map_yaml(lines) if fmt == "yaml" else map_toml(lines)


# --- overrides ---------------------------------------------------------------


def _machine_names(data: dict, package_data: dict) -> tuple[Any, Any]:
    """Package machine name and local machine name (YAML `name` key)."""
    pkg_name = package_data.get("name")
    if not isinstance(pkg_name, str) or not isinstance(
        package_data.get(pkg_name), dict
    ):
        return None, None
    local_name = data.get("name", pkg_name)
    if not isinstance(local_name, str):
        local_name = pkg_name
    return pkg_name, local_name


def _package_view(data: dict, package_data: dict) -> dict:
    """Package data as seen from `data`: its machine section uses the local name."""
    pkg_name, local_name = _machine_names(data, package_data)
    if pkg_name is None or local_name == pkg_name or local_name in package_data:
        return package_data
    view = dict(package_data)
    view[local_name] = package_data[pkg_name]
    return view


def _prune(overrides: dict, package: Any) -> dict:
    """Drop `None` or empty dicts over package dicts; they are not overrides."""
    out = {}
    for k, v in overrides.items():
        pv = package.get(k, _MISSING) if isinstance(package, dict) else _MISSING
        if isinstance(pv, dict) and (v is None or isinstance(v, dict)):
            sub = _prune(v or {}, pv)
            if sub:
                out[k] = sub
            continue
        out[k] = v
    return out


def _leaves(overrides: dict, package: Any, base: KeyPath = ()) -> Iterator:
    """Yield (path, value) of each override leaf.

    A leaf is a value that is not a dict, or a dict whose package value is not.
    """
    for k, v in overrides.items():
        path = base + (k,)
        pv = package.get(k, _MISSING) if isinstance(package, dict) else _MISSING
        if isinstance(v, dict) and isinstance(pv, dict) and v:
            yield from _leaves(v, pv, path)
        else:
            yield path, v


def _exists(data: Any, path: KeyPath) -> bool:
    for k in path:
        if not isinstance(data, dict) or k not in data:
            return False
        data = data[k]
    return True


def _flatten(data: Any, base: KeyPath = ()) -> dict:
    """All non dict values of `data` by key path."""
    if not isinstance(data, dict) or not data:
        return {base: data} if base else {}
    out: dict = {}
    for k, v in data.items():
        out.update(_flatten(v, base + (k,)))
    return out


def _set(tree: dict, path: KeyPath, value: Any) -> None:
    for k in path[:-1]:
        tree = tree.setdefault(k, _Node())
    tree[path[-1]] = value


class _Node(dict):
    """Intermediate key of an inserted block, as opposed to a dict value."""


def load_overrides(text: str, fmt: str, package_data: dict) -> dict:
    """Overrides in a local file: a plain parse, since comments are ignored.

    A parent key left uncommented with all its children commented parses as
    `None`; `None` over a package dict is not an override.
    """
    data = parse_text(text, fmt)
    return _prune(data, _package_view(data, package_data))


def find_overrides(local_data: dict, package_data: dict) -> dict:
    """Values in an old full copy that differ from the current package."""

    def diff(local: dict, pkg: Any) -> dict:
        out = {}
        for k, v in local.items():
            pv = pkg.get(k, _MISSING) if isinstance(pkg, dict) else _MISSING
            if isinstance(v, dict) and isinstance(pv, dict):
                sub = diff(v, pv)
                if sub:
                    out[k] = sub
            elif v != pv:
                out[k] = v
        return out

    return diff(local_data, _package_view(local_data, package_data))


def unknown_paths(overrides: dict, package_data: dict) -> list[KeyPath]:
    """Override paths that do not exist in the package defaults."""
    view = _package_view(overrides, package_data)
    return [p for p, _ in _leaves(overrides, view) if not _exists(view, p)]


def _leaf_map(overrides: dict, package_data: dict) -> dict:
    view = _package_view(overrides, package_data)
    return dict(_leaves(_prune(overrides, view), view))


def read_overrides(
    local_path: Union[str, Path], resource_path: Union[Path, Traversable], fmt: str
) -> dict:
    """Read the overrides in a local file without changing it ({} if missing)."""
    local_path = Path(local_path)
    if not local_path.exists():
        return {}
    package_data = parse_text(resource_path.read_text(encoding="utf-8"), fmt)
    return load_overrides(local_path.read_text(encoding="utf-8"), fmt, package_data)


# --- reading a local file ----------------------------------------------------


@dataclass
class _Local:
    notes: dict = field(default_factory=dict)  # path or None -> note lines
    inline: dict = field(default_factory=dict)  # path -> inline comment
    package_text: str = ""  # package text the managed file was made from


def _read_local(text: str, fmt: str, package_comments: set[str]) -> _Local:
    """Find user notes, inline comments and the package text of a local file."""
    lines = text.splitlines()
    kinds = []
    view = []
    for line in lines:
        st = line.strip()
        if HEADER_RE.match(line) or st in (HELP_LINE, MARKER):
            kinds.append("skip")
            view.append("")
        elif not st:
            kinds.append("blank")
            view.append("")
        elif _is_package_line(line):
            kinds.append("package")
            view.append(line[1:])
        elif st.startswith("#"):
            kinds.append("skip" if st in package_comments else "note")
            view.append("")
        else:
            kinds.append("real")
            view.append(line)

    recs = _map(view, fmt)
    local = _Local()

    # Package text: package lines, plus lines the user uncommented in place
    package_paths = {(r.kind, r.path) for r, k in zip(recs, kinds) if k == "package"}
    keep = []
    use = False
    for kind, rec in zip(kinds, recs):
        if kind == "real" and rec.kind != "cont":
            use = (rec.kind, rec.path) not in package_paths
        keep.append(kind in ("package", "blank") or (kind == "real" and use))
    local.package_text = "\n".join(v for v, k in zip(view, keep) if k)

    pending: list[str] = []
    for line, kind, rec in zip(lines, kinds, recs):
        if kind == "note":
            if line.rstrip() not in pending:
                pending.append(line.rstrip())
            continue
        if kind not in ("package", "real") or rec.kind in ("blank", "comment"):
            continue
        if pending:
            notes = local.notes.setdefault(rec.path, [])
            notes.extend(n for n in pending if n not in notes)
            pending = []
        if kind == "real" and rec.kind == "key":
            comment = _split_comment(line)[1]
            if comment:
                local.inline[rec.path] = comment
    if pending:
        local.notes.setdefault(None, []).extend(pending)
    return local


# --- rendering ---------------------------------------------------------------


def _yaml_flow(value: Any) -> str:
    if isinstance(value, str) and ("\n" in value or "\r" in value):
        return json.dumps(value)
    s = yaml.safe_dump(
        value,
        default_flow_style=True,
        width=2**31 - 1,
        sort_keys=False,
        allow_unicode=True,
    )
    if s.endswith("\n...\n"):
        s = s[:-5]
    s = s.strip()
    if "\n" in s:
        return json.dumps(value, default=str)
    return s


def _toml_item(value: Any) -> Any:
    if isinstance(value, dict):
        table = tomlkit.inline_table()
        for k, v in value.items():
            table[k] = _toml_item(v)
        return table
    if isinstance(value, list):
        array = tomlkit.array()
        for v in value:
            array.append(_toml_item(v))
        return array
    return tomlkit.item(value)


def _toml_value(value: Any) -> str:
    return _toml_item(value).as_string()


def _toml_key(path: KeyPath) -> str:
    return ".".join(
        k if re.fullmatch(r"[A-Za-z0-9_-]+", str(k)) else json.dumps(str(k))
        for k in path
    )


def header_lines(package: str, sha256: str) -> list[str]:
    return [
        f"{HEADER_PREFIX} package={package} sha256={sha256}  {HEADER_NOTE}",
        HELP_LINE,
    ]


@dataclass
class Header:
    package: str
    sha256: str


def parse_header(text: str) -> Optional[Header]:
    """The managed header, if one of the first lines of the file has it."""
    for line in text.splitlines()[:5]:
        m = HEADER_RE.match(line)
        if m:
            return Header(m.group(1), m.group(2).lower())
    return None


def render(
    package_text: str,
    fmt: str,
    package: str,
    overrides: Optional[dict] = None,
    local_text: Optional[str] = None,
) -> str:
    """Render the package text as a commented template with the overrides.

    Args:
        package_text: Text of the package resource file.
        fmt: "yaml" or "toml".
        package: Name of the package, recorded in the header.
        overrides: Overrides to re-apply, as they appear in the local file.
        local_text: Old local file, for user notes and inline comments.

    Returns:
        Text of the new local file.
    """
    package_data = parse_text(package_text, fmt)
    lines = package_text.splitlines()
    recs = _map(lines, fmt)
    package_comments = {
        line.strip() for line, r in zip(lines, recs) if r.kind == "comment"
    }
    local = _read_local(local_text, fmt, package_comments) if local_text else _Local()
    overrides = _prune(overrides or {}, _package_view(overrides or {}, package_data))

    # Machine section with a local name is matched to the package section
    pkg_name, local_name = _machine_names(overrides, package_data)
    renamed = (
        fmt == "yaml"
        and pkg_name is not None
        and local_name != pkg_name
        and local_name not in package_data
    )
    extras: dict = {}
    notes = dict(local.notes)
    inline = dict(local.inline)
    if renamed:
        mapped = {k: v for k, v in overrides.items() if k not in (pkg_name, local_name)}
        if pkg_name in overrides:
            extras[pkg_name] = overrides[pkg_name]
        if local_name in overrides:
            mapped[pkg_name] = overrides[local_name]
        overrides = mapped

        def rename(path: Any) -> Any:
            if isinstance(path, tuple) and path[:1] == (local_name,):
                return (pkg_name,) + path[1:]
            return path

        notes = {rename(p): v for p, v in notes.items()}
        inline = {rename(p): v for p, v in inline.items()}

    line_of: dict = {}
    header_of: dict = {}
    for i, r in enumerate(recs):
        if r.kind == "key":
            line_of.setdefault(r.path, i)
        elif r.kind == "header":
            header_of.setdefault(r.path, i)

    # Where each override goes
    exact: dict[int, tuple[KeyPath, Any]] = {}
    inserts: dict[KeyPath, list[tuple[KeyPath, Any]]] = {}
    for path, value in _leaves(overrides, package_data):
        if path in line_of:
            exact[line_of[path]] = (path, value)
            continue
        parent: KeyPath = ()
        for n in range(len(path) - 1, 0, -1):
            if path[:n] in line_of or path[:n] in header_of:
                parent = path[:n]
                break
        if fmt == "toml" and parent in line_of:
            # Key inside an inline table: rewrite the whole line
            i = line_of[parent]
            tree = exact[i][1] if i in exact else {}
            _set(tree, path[len(parent) :], value)
            exact[i] = (parent, tree)
        else:
            inserts.setdefault(parent, []).append((path[len(parent) :], value))

    # Lines to uncomment: YAML parents, TOML tables
    open_paths: set = set()
    if fmt == "yaml":
        for path, _ in exact.values():
            open_paths.update(path[:n] for n in range(1, len(path)))
        for parent in inserts:
            open_paths.update(parent[:n] for n in range(1, len(parent) + 1))
        if renamed:
            open_paths.add((pkg_name,))
    else:
        open_paths.update(recs[i].table for i in exact)
        open_paths.update(p for p in inserts if p in header_of)
    open_paths.discard(())

    def span_end(i: int) -> int:
        """Last line of the key at line i, with its continuation lines."""
        j = i
        while j + 1 < len(recs) and recs[j + 1].kind == "cont":
            if recs[j + 1].path != recs[i].path:
                break
            j += 1
        return j

    def block_end(parent: KeyPath) -> int:
        if not parent:
            ends = [i for i, r in enumerate(recs) if r.kind not in ("blank", "comment")]
            return ends[-1] if ends else -1
        if fmt == "toml":
            start = header_of[parent]
            end = start
            for j in range(start + 1, len(recs)):
                if recs[j].kind == "header":
                    break
                if recs[j].kind not in ("blank", "comment"):
                    end = j
            return end
        start = line_of[parent]
        end = start
        for j in range(start + 1, len(recs)):
            if recs[j].kind in ("blank", "comment"):
                continue
            if recs[j].path[: len(parent)] != parent:
                break
            end = j
        return end

    def child_indent(parent: KeyPath) -> int:
        if not parent:
            return 0
        start = line_of[parent]
        for j in range(start + 1, len(recs)):
            r = recs[j]
            if r.kind in ("key", "merge") and r.path[: len(parent)] == parent:
                if len(r.path) == len(parent) + (r.kind == "key"):
                    return r.indent
            if r.kind not in ("blank", "comment") and r.path[: len(parent)] != parent:
                break
        return recs[start].indent + 2

    done_notes: set = set()

    def note_lines(path: Optional[KeyPath]) -> list[str]:
        if path in done_notes or path not in notes:
            return []
        done_notes.add(path)
        return list(notes[path])

    def with_comment(text: str, path: KeyPath) -> str:
        comment = inline.get(path)
        return f"{text}  {comment}" if comment else text

    def yaml_tree(tree: dict, base: KeyPath, indent: int, known: bool) -> list[str]:
        out = []
        pad = " " * indent
        for k, v in tree.items():
            path = base + (k,)
            exists = known and _exists(package_data, path)
            if known and not exists:
                out.append(pad + MARKER)
            out.extend(note_lines(path))
            key = _yaml_flow(k)
            if isinstance(v, _Node):
                out.append(f"{pad}{key}:")
                out.extend(yaml_tree(v, path, indent + 2, exists))
            else:
                out.append(with_comment(f"{pad}{key}: {_yaml_flow(v)}", path))
        return out

    def toml_lines(parent: KeyPath, items: list) -> list[str]:
        out = [MARKER]
        for rel, value in items:
            path = parent + rel
            out.extend(note_lines(path))
            out.append(with_comment(f"{_toml_key(rel)} = {_toml_value(value)}", path))
        return out

    # Lines to add after a package line: (order, lines)
    after: dict[int, list[tuple[tuple[int, int], list[str]]]] = {}
    top: list[str] = []  # TOML keys at the root go before the first table
    bottom: list[str] = []  # TOML tables not in the package go at the end
    for i, (path, value) in exact.items():
        rec = recs[i]
        if fmt == "yaml":
            text = f"{' ' * rec.indent}{rec.key_text}: {_yaml_flow(value)}"
        else:
            lead = lines[i][: len(lines[i]) - len(lines[i].lstrip())]
            text = f"{lead}{rec.key_text} = {_toml_value(value)}"
        after.setdefault(span_end(i), []).append(((0, 0), [with_comment(text, path)]))
    for parent, items in inserts.items():
        if fmt == "yaml":
            tree: dict = _Node()
            for rel, value in items:
                _set(tree, rel, value)
            block = yaml_tree(tree, parent, child_indent(parent), True)
        elif parent:
            block = toml_lines(parent, items)
        else:
            root = [(rel, v) for rel, v in items if len(rel) == 1]
            if root:
                top.extend(toml_lines((), root))
            tables: dict = {}
            for rel, v in items:
                if len(rel) > 1:
                    tables.setdefault(rel[:1], []).append((rel[1:], v))
            for table, sub in tables.items():
                bottom.append("")
                bottom.extend(note_lines(table))
                bottom.append(f"[{_toml_key(table)}]")
                bottom.extend(toml_lines(table, sub)[1:])
            if bottom:
                bottom.insert(1, MARKER)
            continue
        end = block_end(parent)
        after.setdefault(end, []).append(((1, -len(parent)), block))

    out = header_lines(package, package_hash(package_text.encode("utf-8")))
    out.extend(top)
    for i, (raw, rec) in enumerate(zip(lines, recs)):
        if rec.kind == "blank":
            out.append("")
        else:
            if rec.kind in ("key", "header"):
                out.extend(note_lines(rec.path))
            out.append("#" + raw.rstrip())
            if rec.kind in ("key", "header") and rec.path in open_paths:
                if rec.kind == "header":
                    out.append(_split_comment(raw)[0].strip())
                else:
                    key = rec.key_text
                    if renamed and rec.path == (pkg_name,):
                        key = _yaml_flow(local_name)
                    out.append(f"{' ' * rec.indent}{key}:")
        for _, block in sorted(after.get(i, []), key=lambda x: x[0]):
            out.extend(block)
    if after.get(-1):  # empty package
        for _, block in after[-1]:
            out.extend(block)
    out.extend(bottom)
    if extras:
        out.append(MARKER)
        out.extend(yaml_tree(extras, (), 0, False))
    left = [p for p in notes if p not in done_notes and p is not None]
    if left:
        out.append(MARKER)
        for p in left:
            out.extend(note_lines(p))
    out.extend(note_lines(None))  # notes at the end of the old file
    return "\n".join(out) + "\n"


# --- sync ----------------------------------------------------------------------


@dataclass
class SyncResult:
    """Result of `sync`.

    Attributes:
        overrides: Overrides in the local file, as written in it.
        messages: (level, message) pairs to log once logging is set up.
        written: True if the local file was created or regenerated.
        backup: Backup of the old local file, if it was regenerated.
    """

    overrides: dict
    messages: list[Message] = field(default_factory=list)
    written: bool = False
    backup: Optional[Path] = None


def _write(path: Path, text: str) -> None:
    """Write `text` to `path` atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def backup(path: Path) -> Path:
    """Copy `path` to ``backups/<name>.<timestamp>`` next to it."""
    folder = path.parent / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = folder / f"{path.name}.{stamp}"
    n = 1
    while dest.exists():
        dest = folder / f"{path.name}.{stamp}-{n}"
        n += 1
    shutil.copy2(path, dest)
    return dest


def _changed_defaults(
    old_text: str, package_data: dict, overrides: dict, fmt: str
) -> list[str]:
    """Package values that changed and are not overridden."""
    try:
        old = parse_text(old_text, fmt)
    except Exception:
        return []
    view = _package_view(overrides, package_data)
    overridden = [p for p, _ in _leaves(overrides, view)]
    pkg_name, local_name = _machine_names(overrides, package_data)
    if pkg_name is not None and local_name != pkg_name:
        overridden = [
            (pkg_name,) + p[1:] if p[:1] == (local_name,) else p for p in overridden
        ]
    old_flat, new_flat = _flatten(old), _flatten(package_data)
    changes = []
    for path in list(old_flat) + [p for p in new_flat if p not in old_flat]:
        before = old_flat.get(path, _MISSING)
        now = new_flat.get(path, _MISSING)
        if before == now:
            continue
        if any(p[: len(path)] == path or path[: len(p)] == p for p in overridden):
            continue
        if before is _MISSING:
            changes.append(f"{_dotted(path)} added: {now!r}")
        elif now is _MISSING:
            changes.append(f"{_dotted(path)} removed (was {before!r})")
        else:
            changes.append(f"{_dotted(path)}: {before!r} -> {now!r}")
    return changes


def sync(
    local_path: Union[str, Path],
    resource_path: Union[Path, Traversable],
    fmt: str,
    package: str,
) -> SyncResult:
    """Create or regenerate the local config file from the package resource.

    - No local file: write the commented template.
    - Header hash matches the package: leave the file alone.
    - Header names another package: leave the file alone and warn.
    - Hash differs, or no header (old full copy): back up the file, then
      regenerate it with the overrides re-applied.

    Messages are returned instead of logged, since logging may not be set up
    yet.

    Args:
        local_path: Local config file, e.g. ``~/.config/pyseq/default.toml``.
        resource_path: Package resource file.
        fmt: "yaml" or "toml".
        package: Name of the package that owns the resource.

    Returns:
        SyncResult with the overrides in the local file.
    """
    local_path = Path(local_path)
    name = local_path.name
    data = resource_path.read_bytes()
    package_text = data.decode("utf-8")
    sha = package_hash(data)
    package_data = parse_text(package_text, fmt)
    messages: list[Message] = []

    def warn_unknown(overrides: dict) -> None:
        for path in unknown_paths(overrides, package_data):
            messages.append(
                (
                    logging.WARNING,
                    f"{local_path}: {_dotted(path)} is not in the {package} "
                    f"defaults, kept under '{MARKER}'. Check for a typo.",
                )
            )

    if not local_path.exists():
        _write(local_path, render(package_text, fmt, package))
        messages.append((logging.INFO, f"Created {local_path} from {package} defaults"))
        return SyncResult({}, messages, written=True)

    local_text = local_path.read_text(encoding="utf-8")
    header = parse_header(local_text)
    if header is not None and header.package != package:
        messages.append(
            (
                logging.WARNING,
                f"{local_path} is managed by {header.package}, but the package "
                f"resources are from {package}. Not updating it.",
            )
        )
        return SyncResult(load_overrides(local_text, fmt, package_data), messages)
    if header is not None and header.sha256 == sha:
        overrides = load_overrides(local_text, fmt, package_data)
        messages.append((logging.DEBUG, f"{local_path} is up to date with {package}"))
        warn_unknown(overrides)
        return SyncResult(overrides, messages)

    if header is not None:
        overrides = load_overrides(local_text, fmt, package_data)
    else:
        local_data = parse_text(local_text, fmt)
        view = _package_view(local_data, package_data)
        overrides = _prune(find_overrides(local_data, package_data), view)
    new_text = render(package_text, fmt, package, overrides, local_text)

    check = load_overrides(new_text, fmt, package_data)
    if _leaf_map(check, package_data) != _leaf_map(overrides, package_data):
        messages.append(
            (
                logging.WARNING,
                f"Could not update {local_path} for new {package} defaults, "
                "it was left unchanged. Its values are still used.",
            )
        )
        return SyncResult(overrides, messages)

    saved = backup(local_path)
    _write(local_path, new_text)
    if header is None:
        messages.append(
            (
                logging.INFO,
                f"Converted {local_path} to a commented copy of the {package} "
                f"defaults (backup: {saved})",
            )
        )
        for path, value in _leaves(overrides, _package_view(overrides, package_data)):
            messages.append(
                (
                    logging.INFO,
                    f"{name}: kept {_dotted(path)} = {value!r}, it differs from "
                    "the package default",
                )
            )
    else:
        messages.append(
            (
                logging.INFO,
                f"Updated {local_path} for new {package} defaults (backup: {saved})",
            )
        )
        local = _read_local(local_text, fmt, set())
        for change in _changed_defaults(
            local.package_text, package_data, overrides, fmt
        ):
            messages.append((logging.INFO, f"{name}: new default {change}"))
    warn_unknown(overrides)
    return SyncResult(overrides, messages, written=True, backup=saved)


def emit(messages: list[Message], logger: logging.Logger = LOGGER) -> None:
    """Log messages collected by `sync`."""
    for level, message in messages:
        logger.log(level, message)
