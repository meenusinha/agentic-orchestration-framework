#!/usr/bin/env python3
"""Coverage test: every file's content is in the GraphRAG and no structure is ever cut.

Builds a GraphRAG of a test repository with every awkward case (code outside functions,
scripts without functions, a file the size limit would have dropped, files without an
extension, configuration and data formats, a build-output folder, a lock file, secrets,
binaries, an unknown type, excluded folders) in all three chunking modes, then checks:

- every line with content of every indexed file is inside something searchable;
- every file left out is listed in the coverage report with the right reason;
- no class, struct, enum, function, method or other structure is cut by a search result;
- searching finds text that lives outside every function (with the real model, unless --no-model).

Usage (with the framework's virtual environment):  .venv/bin/python tests/coverage_test.py [--no-model]
"""
import os
import sys


def _ignore_foreign_pythonpath():
    """Use only this environment's packages (see the other entry points)."""
    own = os.path.dirname(os.path.abspath(__file__))
    for var in ("PYTHONPATH", "PYTHONHOME"):
        value = os.environ.pop(var, None)
        if var == "PYTHONPATH" and value:
            foreign = {os.path.abspath(p) for p in value.split(os.pathsep) if p} - {own}
            sys.path[:] = [p for p in sys.path if not p or os.path.abspath(p) not in foreign]


_ignore_foreign_pythonpath()

import argparse      # noqa: E402
import shutil        # noqa: E402
import tempfile      # noqa: E402
from pathlib import Path   # noqa: E402

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

FW = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(FW / "repo-agent" / "mcp"))
from codegraph import chunking                       # noqa: E402
from codegraph.extract import extract                # noqa: E402
from codegraph.indexer import IndexConfig, build     # noqa: E402
from codegraph.model import CHUNK                    # noqa: E402
from codegraph.store import Store                    # noqa: E402

STRUCTURES = {"class", "type", "function", "method", "macro", "idl_interface", "idl_operation", "idl_attribute",
              "idl_type", "doc_section"}
results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(f"   {'PASS' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""), flush=True)


LONG_FN = "int long_function(int a) {\n" + "".join(f"  a += {i};\n" for i in range(150)) + "  return a;\n}\n"
BIG_STRUCT = "struct Big {\n" + "".join(f"  int field_{i};\n" for i in range(90)) + "};\n"
FILES = {
    "src/globals.c": "#include <stdio.h>\n#include \"cfg.h\"\n\nstatic int lookup_table[] = {\n  1, 2, 3,\n};\n"
                     "const char *PRODUCT_NAME = \"widget\";\n\n/* configuration block */\n#define LIMIT 10\n\n"
                     + BIG_STRUCT + "\nenum Color { RED, GREEN, BLUE };\n\nint small(void) { return 1; }\n\n"
                     + LONG_FN + "\nint trailing_global = 3;\n",
    "src/script.py": "import os\nSETTINGS_MAP = {\"alpha\": 1}\n\nfor key in SETTINGS_MAP:\n    print(key)\n",
    "src/mixed.py": "import sys\n\nclass Shape:\n    def area(self):\n        return 0\n\n    def name(self):\n"
                    "        return 'shape'\n\nRADIUS_DEFAULT = 4\n\ndef main():\n    print(Shape().area())\n\n"
                    "main()\n",
    "src/huge.c": "".join(f"int huge_value_{i} = {i};\n" for i in range(1500)),     # over max_file_kb below
    "src/empty.c": "}\n\n;\n",
    "tools/runner": "#!/usr/bin/env python3\nprint('runner tool output')\n",
    "NOTES": "Release notes without an extension\n",
    "config.yaml": "server:\n  port: 8080\n",
    "data.json": "{\"answer_key\": \"value\"}\n",
    "build.sh": "#!/bin/sh\necho building\n",
    "docs/guide.md": "Intro before the first heading.\n\n# Usage\nRun it.\n",
    "src/build/gen.c": "int generated_in_build(void) { return 2; }\n",
    "out/o.c": "int in_out(void) { return 1; }\n",
    "vendor/third.c": "int vendored(void) { return 1; }\n",
    "src/gen/g.c": "int nested_gen(void) { return 1; }\n",
    "gen/g.c": "int top_gen(void) { return 1; }\n",
    "test/test_x.py": "def test_x():\n    assert 1\n",
    "src/thing.weird": "weird content\n",
    "package-lock.json": "{\"lockfileVersion\": 3}\n",
    "server.pem": "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n",
}
BINARY = {"img.png": b"\x89PNG\r\n\x1a\n\x00\x00\x00", "tools/blob": b"\x00\x01\x02binary"}
EXCLUDE = ["vendor", "**/gen"]
INCLUDE = ["src/build"]
EXPECT_NOT_INDEXED = {"img.png": "binary", "tools/blob": "binary", "src/thing.weird": "unclassified",
                      "package-lock.json": "lock_file", "server.pem": "secret", "vendor/third.c": "excluded",
                      "src/gen/g.c": "excluded", "gen/g.c": "excluded", "src/empty.c": "empty"}


def make_repo(root: Path) -> None:
    for rel, text in FILES.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    for rel, data in BINARY.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    (root / "mcp" / "codegraph").mkdir(parents=True)      # the framework's own install: never indexed
    (root / "mcp" / "mcp_server.py").write_text("x = 1\n")


def stored_nodes(index_dir: Path) -> list:
    st = Store.open_readonly(index_dir)
    try:
        return [dict(zip(("uid", "file", "kind", "start", "end", "parent"), r)) for r in st.db.execute(
            "SELECT uid, file, kind, start_line, end_line, parent FROM nodes")]
    finally:
        st.close()


def check_mode(repo: Path, mode: str) -> None:
    print(f"\n── {mode}", flush=True)
    index_dir = Path(tempfile.mkdtemp(prefix="ao-cov-index-"))
    cfg = IndexConfig("cov", repo, [repo], max_file_bytes=20_000, exclude=EXCLUDE, include_folders=INCLUDE,
                      chunking=mode, chunk_lines=40, chunk_overlap=10)
    store = Store(index_dir)
    try:
        stats = build(cfg, store, None, "test-model")
    finally:
        store.close()
    cov = stats["coverage"]
    listed = {rel: reason for reason, g in cov["not_indexed"].items() for rel in g["examples"]}
    check("every file left out is listed with the right reason",
          all(listed.get(rel) == reason for rel, reason in EXPECT_NOT_INDEXED.items()),
          ", ".join(f"{r}: {listed.get(r)}" for r, why in EXPECT_NOT_INDEXED.items() if listed.get(r) != why) or "")
    check("nothing else is left out", set(listed) == set(EXPECT_NOT_INDEXED),
          ", ".join(sorted(set(listed) ^ set(EXPECT_NOT_INDEXED))))
    check("the framework's own mcp/ folder is not counted", not any(r.startswith("mcp/") for r in listed))
    check("an included build-output folder is indexed; another one is listed",
          "out" in (cov["skipped_folders"].get("output_folder") or {}).get("examples", []) and
          "src/build" not in (cov["skipped_folders"].get("output_folder") or {}).get("examples", []))
    check("a file over max_file_kb is indexed as plain text",
          "src/huge.c" in (cov["notes"].get("large_as_text") or {}).get("examples", []))
    nodes = stored_nodes(index_dir)
    by_file = {}
    for n in nodes:
        by_file.setdefault(n["file"], []).append(n)
    searchable_kinds = lambda n: (n["kind"] == CHUNK and n["parent"] == file_uid.get(n["file"])) if mode == "sliding" \
        else n["kind"] in chunking.UNIT_KINDS
    file_uid = {n["file"]: n["uid"] for n in nodes if not n["parent"]}        # each file's root (file or document)
    missing = []
    for rel in FILES:
        if rel in EXPECT_NOT_INDEXED or rel.startswith(("test/", "out/")):   # tests: never results; out/: listed
            continue
        lines = (repo / rel).read_text(encoding="utf-8").splitlines()
        spans = [(n["start"], n["end"]) for n in by_file.get(rel, []) if searchable_kinds(n)]
        for i, line in enumerate(lines, 1):
            if line.strip() and any(ch not in "{}()[];, \t" for ch in line) and not any(a <= i <= b for a, b in spans):
                missing.append(f"{rel}:{i}")
    check("every line with content of every indexed file is searchable", not missing, ", ".join(missing[:8]))
    structures = [n for n in nodes if n["kind"] in STRUCTURES]
    results_ = [n for n in nodes if searchable_kinds(n)]
    cut = [f"{s['file']}:{s['start']}-{s['end']} by {r['kind']} {r['start']}-{r['end']}" for s in structures
           for r in results_ if r["file"] == s["file"] and r["uid"] != s["uid"]
           and r["start"] <= s["end"] and r["end"] >= s["start"]                 # overlap …
           and not (r["start"] <= s["start"] and r["end"] >= s["end"])           # … without holding it whole
           and not (s["start"] <= r["start"] and r["end"] <= s["end"] and r["kind"] != CHUNK)]   # a member of it
    check("no structure is cut by a search result", not cut, "; ".join(cut[:4]))
    shutil.rmtree(index_dir, ignore_errors=True)


def check_search(repo: Path) -> None:
    from repo_rag import RepoRAG
    sys.path.insert(0, str(FW / "repo-agent" / "mcp"))
    from codegraph import settings
    model = settings.model_dir(FW, {})
    queries = {"SETTINGS_MAP loop print key": "src/script.py", "lookup_table PRODUCT_NAME": "src/globals.c",
               "server port 8080": "config.yaml", "runner tool output": "tools/runner",
               "Release notes without an extension": "NOTES", "huge_value_1499": "src/huge.c",
               "answer_key value": "data.json", "RADIUS_DEFAULT": "src/mixed.py", "generated_in_build": "src/build/gen.c"}
    for mode in chunking.MODES:
        shutil.rmtree(repo / ".rag_index", ignore_errors=True)
        rag = RepoRAG("cov", str(repo), [str(repo)], str(model), max_file_bytes=20_000, exclude=EXCLUDE,
                      include_folders=INCLUDE, chunking=mode, chunk_lines=40, chunk_overlap=10)
        rag.build_or_load_index()
        missed = []
        for q, rel in queries.items():
            res = rag.search_code(q, k=5)
            files = [r["node"]["file"] for r in res.get("results", [])] + [m.get("file") for m in res.get("more", [])]
            if rel not in files:
                missed.append(f"{q!r} → {files}")
        check(f"{mode}: search finds text outside every function", not missed, "; ".join(missed[:3]))
        rag.store.close() if hasattr(rag, "store") and rag.store else None
    shutil.rmtree(repo / ".rag_index", ignore_errors=True)


def check_unit_rules() -> None:
    print("\n── chunking rules", flush=True)
    src = FILES["src/globals.c"]
    for mode in chunking.MODES:
        root = extract("g.c", src, "c")
        chunking.add_chunks(root, src, mode, 40, 10)
        if mode == "sliding":
            chunks = [n for n in root.children if n.kind == CHUNK]
            long_fn = next(n for n in root.walk() if n.name == "long_function")
            holder = [c for c in chunks if c.start_line <= long_fn.start_line and c.end_line >= long_fn.end_line]
            check("sliding: a function longer than the chunk size is one whole chunk", len(holder) >= 1)
            check("sliding: a long chunk is also matched in windows (children, never results)",
                  any(c.kind == CHUNK for h in holder for c in h.children) and
                  not any(chunking.keyword_indexed(c, mode) for h in holder for c in h.children))
    root = extract("s.py", FILES["src/script.py"], "python")
    chunking.add_chunks(root, FILES["src/script.py"], "graph", 40, 10)
    check("graph: a script without functions has a searchable block",
          any(chunking.embeddable(n, "graph") for n in root.walk()))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-model", action="store_true", help="skip the search checks with the real model")
    a = ap.parse_args()
    repo = Path(tempfile.mkdtemp(prefix="ao-cov-repo-"))
    try:
        make_repo(repo)
        check_unit_rules()
        for mode in chunking.MODES:
            check_mode(repo, mode)
        if not a.no_model:
            print("\n── search with the real model", flush=True)
            check_search(repo)
    finally:
        shutil.rmtree(repo, ignore_errors=True)
    print(f"\n   {sum(results)}/{len(results)} checks passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
