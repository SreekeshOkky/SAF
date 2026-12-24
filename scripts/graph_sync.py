# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml>=6.0"]
# ///
"""Keep the Obsidian vault in ``knowledge-graph/`` matched to the code.

    uv run scripts/graph_sync.py                       # sync: rewrite the generated fields
    uv run scripts/graph_sync.py --check               # check: change nothing, exit 1 on errors
    uv run scripts/graph_sync.py --check --base REF    # also warn about notes that look stale

Generated frontmatter fields, taken from the Python imports (never edit them by hand):

- ``depends_on`` on module notes: the notes of the code it imports
- ``tests`` on test notes: the notes of what the test imports, test helpers included
- ``tested_by`` on module notes: the reverse of ``tests``

``knowledge-graph/map.json`` says which code needs a note. Imports are read with ``ast``,
including those inside functions. Code started by name in another process (``python -m
saf.cli``) is not an import and gets no link; the notes mention it in their text.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import yaml

ROOT = Path(__file__).resolve().parents[1]
VAULT = ROOT / "knowledge-graph"
IMPORT_ROOTS = ("src", "")  # folders that absolute imports resolve from, relative to ROOT
GENERATED = ("depends_on", "tests", "tested_by")
CODE_KINDS = ("module", "test")
DEFAULT_BASE = "origin/main"

_FENCE = re.compile(r"^(```|~~~).*?^\1[^\n]*$", re.DOTALL | re.MULTILINE)
_CODE_SPAN = re.compile(r"(`+)(?!`).*?(?<!`)\1(?!`)", re.DOTALL)
_WIKILINK = re.compile(r"\[\[([^\[\]]+?)\]\]")


# ---- the map ------------------------------------------------------------------


@dataclass
class Area:
    dir: PurePosixPath
    ext: tuple[str, ...]
    per: str
    depth: int


class CodeMap:
    def __init__(self) -> None:
        raw = json.loads((VAULT / "map.json").read_text())
        self.areas = [
            Area(PurePosixPath(a["dir"]), tuple(a["ext"]), a["per"], a.get("depth", 1))
            for a in raw["map"]
        ]
        for a in self.areas:
            if a.per not in ("file", "folder"):
                raise SystemExit(f"map.json: {a.dir}: `per` must be file or folder")
        # The most specific folder wins.
        self.areas.sort(key=lambda a: len(a.dir.parts), reverse=True)
        self.ignore = raw.get("ignore", [])

    def ignored(self, path: str) -> bool:
        return any(
            path.endswith(p[1:])
            if p.startswith("*")
            else path == p.rstrip("/") or path.startswith(p.rstrip("/") + "/")
            for p in self.ignore
        )

    def unit(self, path: str) -> str | None:
        """The file or folder whose note covers ``path``; ``None`` if it needs no note."""
        p = PurePosixPath(path)
        area = next((a for a in self.areas if a.dir in p.parents), None)
        if area is None or p.suffix not in area.ext or self.ignored(path):
            return None
        if not (ROOT / path).read_text().strip():
            return None  # blank
        if area.per == "file":
            return path
        below = p.relative_to(area.dir).parts[:-1][: area.depth]
        return str(area.dir.joinpath(*below))

    def units(self) -> dict[str, list[str]]:
        """Each file or folder that needs a note, with the files it covers."""
        out: dict[str, list[str]] = defaultdict(list)
        files = {
            f.relative_to(ROOT).as_posix()
            for a in self.areas
            for f in (ROOT / a.dir).rglob("*")
            if f.is_file() and "__pycache__" not in f.parts
        }
        for f in sorted(files):
            if unit := self.unit(f):
                out[unit].append(f)
        return dict(out)


# ---- imports ------------------------------------------------------------------


def find_module(dotted: str) -> str | None:
    """``saf.config`` -> ``src/saf/config/__init__.py``."""
    rel = dotted.replace(".", "/")
    for root in IMPORT_ROOTS:
        for candidate in (f"{rel}.py", f"{rel}/__init__.py"):
            path = PurePosixPath(root) / candidate
            if (ROOT / path).is_file():
                return path.as_posix()
    return None


def is_first_party(dotted: str) -> bool:
    top = dotted.split(".")[0]
    return any(
        (ROOT / root / f"{top}.py").is_file() or (ROOT / root / top / "__init__.py").is_file()
        for root in IMPORT_ROOTS
    )


def package_of(path: str) -> list[str]:
    """The package a file's relative imports start from."""
    for root in IMPORT_ROOTS:
        base = PurePosixPath(root)
        if root == "" or base in PurePosixPath(path).parents:
            return list(PurePosixPath(path).relative_to(base).parts[:-1])
    return []


def binds(path: str, name: str) -> bool:
    """Whether a module defines or imports ``name`` anywhere outside its functions."""

    def names(body: list[ast.stmt]):
        for node in body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                yield node.name
            elif isinstance(node, ast.Import | ast.ImportFrom):
                yield from ((a.asname or a.name).split(".")[0] for a in node.names)
            else:
                yield from (
                    n.id
                    for n in ast.walk(node)
                    if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
                )
                for field in ("body", "orelse", "finalbody"):
                    yield from names(getattr(node, field, None) or [])
                for handler in getattr(node, "handlers", []):
                    yield from names(handler.body)

    found = set(names(ast.parse((ROOT / path).read_text(), path).body))
    return name in found or "*" in found


def imports_of(path: str) -> tuple[set[str], list[str]]:
    """The first-party files a file imports, and errors for those that can't be found."""
    found: set[str] = set()
    errors: list[str] = []
    try:
        tree = ast.parse((ROOT / path).read_text(), path)
    except SyntaxError as e:
        return found, [f"{path}: cannot be parsed: {e}"]

    def missing(line: int, what: str) -> None:
        errors.append(f"{path}:{line}: cannot resolve the first-party import {what!r}")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not is_first_party(alias.name):
                    continue
                target = find_module(alias.name)
                if target:
                    found.add(target)
                else:
                    missing(node.lineno, alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                package = package_of(path)
                if node.level - 1 >= len(package):
                    missing(node.lineno, "." * node.level + (node.module or ""))
                    continue
                parts = package[: len(package) - node.level + 1]
                base = ".".join(parts + ([node.module] if node.module else []))
            else:
                base = node.module or ""
                if not is_first_party(base):
                    continue
            source = find_module(base)
            for alias in node.names:
                # `from package import x`: x is a submodule, or a name in the package.
                if sub := find_module(f"{base}.{alias.name}"):
                    found.add(sub)
                elif source and (alias.name == "*" or binds(source, alias.name)):
                    found.add(source)
                else:
                    missing(node.lineno, f"{base}.{alias.name}")
    found.discard(path)
    return found, errors


# ---- notes --------------------------------------------------------------------


@dataclass
class Note:
    path: Path
    text: str
    front: dict
    head: str  # frontmatter without its fences
    body: str

    @property
    def name(self) -> str:
        return self.path.stem

    @property
    def rel(self) -> str:
        return self.path.relative_to(ROOT).as_posix()

    @property
    def kind(self) -> str:
        return str(self.front.get("kind", ""))

    @property
    def sources(self) -> list[str]:
        value = self.front.get("source") or []
        return [str(s) for s in value] if isinstance(value, list) else [str(value)]


def split_note(text: str) -> tuple[str, str]:
    m = re.match(r"---\n(.*?\n)?---(?:\n|$)", text, re.DOTALL)
    return ((m.group(1) or ""), text[m.end() :]) if m else ("", text)


def without_generated(head: str) -> str:
    """Frontmatter with the generated fields and their list items taken out."""
    kept, dropping = [], False
    for line in head.splitlines(keepends=True):
        if re.match(r"[^\s#-]", line):
            dropping = line.split(":", 1)[0].strip() in GENERATED
        if not dropping:
            kept.append(line)
    return "".join(kept)


def read_notes() -> tuple[list[Note], list[str]]:
    notes, errors = [], []
    for path in sorted(VAULT.rglob("*.md")):
        if any(part.startswith(".") for part in path.relative_to(VAULT).parts):
            continue
        text = path.read_text()
        head, body = split_note(text)
        try:
            front = yaml.safe_load(head) or {}
            if not isinstance(front, dict):
                raise ValueError("frontmatter must be a mapping")
        except (yaml.YAMLError, ValueError) as e:
            errors.append(f"{path.relative_to(ROOT)}: bad frontmatter: {e}")
            continue
        notes.append(Note(path, text, front, head, body))
    return notes, errors


def render(note: Note, fields: dict[str, list[str]]) -> str:
    """The note with its generated fields set to ``fields``; everything else unchanged."""
    lines = [without_generated(note.head)]
    for key in GENERATED:
        if key not in fields:
            continue
        items = fields[key]
        lines.append(f"{key}:\n" if items else f"{key}: []\n")
        lines += [f'  - "[[{name}]]"\n' for name in items]
    return "---\n" + "".join(lines) + "---\n" + note.body


def links_in(text: str) -> set[str]:
    bare = _CODE_SPAN.sub("", _FENCE.sub("", text))
    return {m.split("|")[0].split("#")[0].strip() for m in _WIKILINK.findall(bare)} - {""}


# ---- the graph ----------------------------------------------------------------


def analyse() -> tuple[list[Note], dict[Path, str], list[str]]:
    """The notes, what each code note should say, and every problem but outdated fields."""
    code_map = CodeMap()
    units = code_map.units()
    notes, errors = read_notes()

    by_name: dict[str, list[Note]] = defaultdict(list)
    owners: dict[str, list[Note]] = defaultdict(list)
    for note in notes:
        by_name[note.name].append(note)
        for source in note.sources:
            if not (ROOT / source).exists():
                errors.append(f"{note.rel}: source {source!r} does not exist")
        if note.kind in CODE_KINDS:
            first = note.sources[0] if note.sources else None
            if first in units:
                owners[first].append(note)
            elif first is None or (ROOT / first).exists():
                errors.append(f"{note.rel}: its first source {first!r} is not in map.json")
    for name, same in by_name.items():
        if len(same) > 1:
            errors.append(f"notes share the name {name!r}: {', '.join(n.rel for n in same)}")
    for note in notes:
        for link in sorted(links_in(note.text)):
            if link.removesuffix(".md").rsplit("/", 1)[-1] not in by_name:
                errors.append(f"{note.rel}: broken link [[{link}]]")
    for unit in units:
        if unit not in owners:
            errors.append(f"{unit}: has no note")
        elif len(owners[unit]) > 1:
            errors.append(f"{unit}: has two notes: {', '.join(n.rel for n in owners[unit])}")

    links: dict[str, set[str]] = {}
    for unit, files in units.items():
        links[unit] = set()
        for f in files:
            targets, problems = imports_of(f)
            errors += problems
            links[unit] |= {u for t in targets if (u := code_map.unit(t))}
        links[unit].discard(unit)

    note_of = {unit: found[0] for unit, found in owners.items()}
    tested_by: dict[str, set[str]] = defaultdict(set)
    for unit, note in note_of.items():
        if note.kind == "test":
            for target in links[unit]:
                tested_by[target].add(note.name)
    wanted: dict[Path, str] = {}
    for unit, note in note_of.items():
        names = sorted(note_of[u].name for u in links[unit] if u in note_of)
        if note.kind == "test":
            fields = {"tests": names}
        else:
            fields = {"depends_on": names, "tested_by": sorted(tested_by[unit])}
        wanted[note.path] = render(note, fields)
    return notes, wanted, errors


# ---- stale notes --------------------------------------------------------------


def git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)


def stale(notes: list[Note], base: str | None) -> list[str]:
    """Code notes whose source changed since the merge base while their own text didn't."""
    ref = base or DEFAULT_BASE
    merge_base = git("merge-base", ref, "HEAD")
    if merge_base.returncode != 0:
        if base is not None:
            raise SystemExit(f"error: cannot find the merge base of {base!r} and HEAD")
        print(f"note: no {DEFAULT_BASE} here, so stale notes were not looked for")
        return []
    commit = merge_base.stdout.strip()
    diff = git("-c", "core.quotepath=off", "diff", "--name-only", "--no-renames", commit)
    if diff.returncode != 0:
        raise SystemExit(f"error: git diff failed: {diff.stderr.strip()}")
    changed = diff.stdout.splitlines()

    def own_text(text: str) -> tuple[str, str]:
        head, body = split_note(text)
        return without_generated(head), body

    out = []
    for note in notes:
        hits = [c for c in changed for s in note.sources if c == s or c.startswith(f"{s}/")]
        if not hits:
            continue
        old = git("show", f"{commit}:{note.rel}")
        if old.returncode == 0 and own_text(old.stdout) == own_text(note.text):
            out.append(f"{note.rel}: {', '.join(sorted(set(hits)))} changed, this note did not")
    return out


# ---- commands -----------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync or check the knowledge-graph vault.")
    parser.add_argument("--check", action="store_true", help="change nothing; exit 1 on errors")
    parser.add_argument("--base", help=f"ref to compare with (default: {DEFAULT_BASE}, if any)")
    args = parser.parse_args()

    notes, wanted, errors = analyse()
    outdated = [n for n in notes if n.path in wanted and wanted[n.path] != n.text]
    if not args.check:
        for note in outdated:
            note.path.write_text(wanted[note.path])
        print(f"updated {len(outdated)} of {len(notes)} notes")
        for e in errors:
            print(f"still to fix: {e}")
        return 0

    errors += [f"{n.rel}: generated fields don't match the imports; run sync" for n in outdated]
    for w in stale(notes, args.base):
        print(f"warning: {w}")
    for e in errors:
        print(f"error: {e}")
    print(f"{len(notes)} notes, {len(errors)} errors")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
