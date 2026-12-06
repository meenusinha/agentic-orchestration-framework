"""Chunking modes (setting `chunking`, per repository; standard library only).

Every line of every indexed file is searchable in every mode, and no function or method is ever
cut into parts:

- graph:   whole units are the results — functions, classes, IDL operations, documentation
           sections. The code outside them (globals, tables, includes, macros-and-data,
           top-level script code) is cut into blocks at blank lines and is searchable too.
- sliding: "simple RAG": every file becomes chunks of about `size` lines, built from whole
           structures (classes, structs, enums, typedefs, functions, methods, macros, IDL
           interfaces and operations, documentation sections) and blocks of the code between
           them; a chunk repeats up to `overlap` lines of whole pieces from the chunk before
           it. No structure is ever cut: one longer than `size` is a chunk of its own, also
           searched in overlapping windows so a match anywhere in it finds it — and the whole
           chunk is returned. Chunks are the results; each is linked to the units it covers
           (COVERS), so it still shows their calls, IDL interfaces and tests.
- hybrid:  like graph, and units longer than `size` lines are also embedded as overlapping
           windows (children of the unit), so a match anywhere in a long unit finds it — and
           the whole unit is returned.

The graph itself (units and their links) is built the same way in every mode.
"""
from __future__ import annotations

from .model import (BLOCK, CHUNK, CLASS, CONTAINERS, COVERS, DOC_SECTION, FILE, FUNCTION, IDL_ATTRIBUTE,
                    IDL_INTERFACE, IDL_OPERATION, IDL_TYPE, MACRO, METHOD, MODULE, NAMESPACE, TARGET, TEXT, TYPE,
                    Edge, Node)

MODES = ("graph", "sliding", "hybrid")
UNIT_KINDS = {FUNCTION, METHOD, CLASS, TYPE, MACRO, IDL_INTERFACE, IDL_OPERATION, IDL_ATTRIBUTE, IDL_TYPE, DOC_SECTION,
              TEXT, MODULE, NAMESPACE, TARGET, BLOCK}    # embedded in graph and hybrid mode
COVERED_KINDS = UNIT_KINDS - {MODULE, NAMESPACE, TARGET, BLOCK}   # units whose lines are "inside a unit"
_TRIVIAL = set("{}()[];,\\ \t\r\n")                       # a block of only these is not worth searching


def windows(n_lines: int, size: int, overlap: int) -> list[tuple[int, int]]:
    """1-based inclusive (first, last) line ranges covering n_lines."""
    size = max(int(size), 1)
    step = max(size - max(int(overlap), 0), 1)
    out, a = [], 1
    while a <= n_lines:
        b = min(a + size - 1, n_lines)
        out.append((a, b))
        if b == n_lines:
            break
        a += step
    return out


def _span(n: Node) -> tuple[int, int]:
    return n.start_line, max(n.end_line, n.start_line)


def _text(lines: list[str], a: int, b: int) -> str:
    return "\n".join(lines[a - 1:b])


def _worth_searching(text: str) -> bool:
    return any(ch not in _TRIVIAL for ch in text)


def gap_blocks(lines: list[str], covered: list[tuple[int, int]], size: int) -> list[tuple[int, int]]:
    """Line ranges not covered by any unit → blocks of at most `size` lines, cut at blank lines
    where possible (a run without blank lines longer than `size` is cut by lines; it is never a
    function). Blocks with nothing but brackets and punctuation are left out."""
    size = max(int(size), 1)
    inside = bytearray(len(lines) + 2)
    for a, b in covered:
        for i in range(max(a, 1), min(b, len(lines)) + 1):
            inside[i] = 1
    paragraphs, start = [], None                          # runs of uncovered, non-blank lines
    for i in range(1, len(lines) + 2):
        free = i <= len(lines) and not inside[i] and lines[i - 1].strip()
        if free and start is None:
            start = i
        elif not free and start is not None:
            paragraphs.append((start, i - 1))
            start = None
    out, cur = [], None
    for a, b in paragraphs:
        pieces = [(a, b)] if b - a + 1 <= size else [(x + a - 1, y + a - 1) for x, y in windows(b - a + 1, size, 0)]
        for pa, pb in pieces:                            # pack paragraphs of one gap into blocks of ≤ size lines
            contiguous = cur is not None and not any(inside[cur[1] + 1:pa])
            if cur is not None and contiguous and pb - cur[0] + 1 <= size:
                cur = (cur[0], pb)
            else:
                if cur is not None:
                    out.append(cur)
                cur = (pa, pb)
    if cur is not None:
        out.append(cur)
    return [(a, b) for a, b in out if _worth_searching(_text(lines, a, b))]


def _block(root: Node, lines: list[str], a: int, b: int) -> Node:
    return Node(BLOCK, name=f"lines {a}-{b}", qualname=f"{root.file}:{a}-{b}", file=root.file, lang=root.lang,
                start_line=a, end_line=b, text=_text(lines, a, b), role=root.role, target=root.target)


def _chunk(parent: Node, first: int, last: int, text: str) -> Node:
    return Node(CHUNK, name=f"lines {first}-{last}", qualname=f"{parent.file}:{first}-{last}", file=parent.file,
                lang=parent.lang, start_line=first, end_line=last, text=text, role=parent.role, target=parent.target)


def _split_long_text(root: Node, size: int) -> None:
    """A plain-text file is one TEXT unit; when longer than `size` lines it is searched as blocks
    instead (one vector can't stand for a long file)."""
    for n in [n for n in root.walk() if n.kind == TEXT and n.end_line - n.start_line + 1 > size]:
        n.parent.children.remove(n)


def add_blocks(root: Node, lines: list[str], size: int) -> list[Node]:
    """Graph and hybrid mode: the code outside every unit becomes BLOCK nodes (children of the file)."""
    _split_long_text(root, size)
    covered = [_span(n) for n in root.walk() if n.kind in COVERED_KINDS]
    return [root.add(_block(root, lines, a, b)) for a, b in gap_blocks(lines, covered, size)]


def pieces(root: Node) -> list[tuple[int, int]]:
    """Sliding mode: the structures that are never cut — the outermost class, struct, enum,
    typedef, function, method, macro, IDL item or documentation section at each place (a
    namespace or module is not one: its members are)."""
    out = []

    def visit(n: Node):
        if n.kind in COVERED_KINDS:
            out.append(_span(n))
            return
        for c in n.children:
            visit(c)

    visit(root)
    return sorted(out)


def sliding_chunks(root: Node, lines: list[str], size: int, overlap: int) -> list[tuple[int, int]]:
    """→ chunk line ranges: consecutive pieces packed up to `size` lines; a chunk starts with the
    whole pieces at the end of the chunk before it that fit in `overlap` lines."""
    units = pieces(root)
    items = sorted(units + gap_blocks(lines, units, size))
    chunks, cur = [], []
    for it in items:
        if cur and it[1] - cur[0][0] + 1 > size:
            chunks.append((cur[0][0], cur[-1][1]))
            carry, used = [], 0
            for prev in reversed(cur):                  # overlap: whole pieces only
                length = prev[1] - prev[0] + 1
                if used + length > overlap or it[1] - prev[0] + 1 > size:
                    break
                carry.insert(0, prev)
                used += length
            cur = carry
        cur.append(it)
    if cur:
        chunks.append((cur[0][0], cur[-1][1]))
    return chunks


def add_chunks(root: Node, file_text: str, mode: str, size: int, overlap: int) -> list[Edge]:
    """Attach blocks / chunk nodes to a parsed file tree (after roles are set).
    → COVERS edges (sliding)."""
    lines = file_text.splitlines()
    size = max(int(size), 1)
    if mode == "sliding":
        _split_long_text(root, size)
        units = [n for n in root.walk() if n.kind in COVERED_KINDS]
        edges = []
        for a, b in sliding_chunks(root, lines, size, overlap):
            text = _text(lines, a, b)
            if not _worth_searching(text):
                continue
            c = root.add(_chunk(root, a, b, text))
            for u in units:                           # units overlapping this chunk
                if u.start_line <= b and u.end_line >= a and u is not root:
                    edges.append(Edge(c.uid, u.uid, COVERS))
            if b - a + 1 > size:                      # one long structure: matched in windows, returned whole
                _add_windows(c, size, overlap)
        return edges
    add_blocks(root, lines, size)
    if mode == "hybrid":
        for n in [n for n in root.walk() if n.kind in UNIT_KINDS and n.kind not in CONTAINERS]:
            _add_windows(n, size, overlap)
    return []


def _add_windows(n: Node, size: int, overlap: int) -> None:
    """Windows over a long unit or chunk, as its children: a search hit on a window returns the
    whole parent (search.py), so nothing is returned cut."""
    unit_lines = n.text.splitlines()
    if len(unit_lines) <= size:
        return
    for a, b in windows(len(unit_lines), size, overlap):
        text = "\n".join(unit_lines[a - 1:b])
        if text.strip():
            n.add(_chunk(n, n.start_line + a - 1, n.start_line + b - 1, text))


def embeddable(n: Node, mode: str) -> bool:
    """Is this node embedded (and searchable) in this mode?"""
    if n.kind == FILE:
        return False
    if mode == "sliding":
        return n.kind == CHUNK
    return n.kind in UNIT_KINDS or (mode == "hybrid" and n.kind == CHUNK)


def keyword_indexed(n: Node, mode: str) -> bool:
    """Is this node in the keyword (FTS) index? Hybrid windows are not: their unit already is."""
    if n.kind == FILE:
        return False
    if mode == "sliding":                             # the chunks, not the windows inside a long one
        return n.kind == CHUNK and (n.parent is None or n.parent.parent is None)   # child of the file's root
    return n.kind != CHUNK


def searchable(root: Node, mode: str) -> bool:
    """Does this file have at least one node a search can return?"""
    return any(embeddable(n, mode) for n in root.walk())
