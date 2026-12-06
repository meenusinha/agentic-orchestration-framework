"""Build or refresh a repo's code graph.

Pipeline: collect files → skip secret files / redact secret values → parse into
whole-definition nodes → resolve structure (roles, targets, generated code) →
in-repo relations → interface links against this repo's and peers' IDL →
embed new/changed nodes only → write the store in one transaction → publish
interfaces.json.

The graph is rebuilt when any indexed file, the config or the model changes;
parsing is fast, and embeddings are cached by text hash, so a rebuild after a
small change only embeds what changed.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import time
from pathlib import Path, PurePosixPath

from . import chunking
from .coverage import Coverage
from .coverage import lines as coverage_lines
from . import interfaces as ifc
from . import parallel
from .embedcost import work as embed_work
from .extract import language_for, extract
from .model import (CLASS, CONTAINERS, DOC_SECTION, FIELD, FILE, FUNCTION, FUNCTION_DECL, IDL_ATTRIBUTE,
                    IDL_INTERFACE, IDL_OPERATION, IDL_TYPE, MACRO, METHOD, MODULE, NAMESPACE, TARGET, TEXT, TYPE,
                    VARIABLE, Node)
from .relations import build_edges
from .security import is_secret_file, redact
from .skiprules import SkipRules
from .store import Store
from .structure import resolve

INDEX_FORMAT = 1
_NOT_INDEXED_MARK = b"<!-- agentic-orchestration: framework template, not indexed -->"
_FRAMEWORK_DIRS = (".github/skills/cross-repo-feature-analysis/",   # installed by the setup, not the repo's own code
                   ".github/skills/graphrag-setup/")
EMBED_KINDS = {FUNCTION, METHOD, CLASS, TYPE, MACRO, IDL_INTERFACE, IDL_OPERATION, IDL_ATTRIBUTE, IDL_TYPE, DOC_SECTION, TEXT,
               MODULE, NAMESPACE, TARGET}
NOT_SEARCHED_ROLES = {"test"}          # tests are evidence (TESTS edges), never results
# Folders that never hold the repository's own text: version control, virtual environments,
# caches, editor settings and this framework's own index. Never walked.
_TOOL_DIRS = {".git", ".hg", ".svn", ".venv", "venv", "__pycache__", ".rag_index", ".mypy_cache", ".pytest_cache",
              ".tox", ".vscode", ".idea", "site-packages"}
# Build output and downloaded dependencies: skipped by default, but listed in the coverage report
# (and in step 4) so a folder with one of these names that holds real source can be included
# (setting include_folders).
_OUTPUT_DIRS = {"node_modules", "build", "dist", "out", "target", "obj", ".gradle", "coverage", "htmlcov", ".next",
                ".turbo", "bower_components", "Pods", "DerivedData", ".terraform", "knowledge.bak"}
_OUTPUT_PREFIXES = ("cmake-build-",)
HARD_MAX_BYTES = 50_000_000                        # larger files are listed, not indexed
_LOCK_NAMES = {"package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock", "composer.lock",
               "poetry.lock", "pipfile.lock", "gemfile.lock", "cargo.lock", "go.sum", "packages.lock.json"}
_BINARY_EXT = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".pdf", ".zip", ".gz", ".tgz", ".bz2", ".xz",
               ".7z", ".tar", ".jar", ".war", ".class", ".o", ".obj", ".a", ".so", ".dylib", ".dll", ".exe", ".bin",
               ".pyc", ".whl", ".mat", ".fig", ".mp4", ".mov", ".mp3", ".wav", ".woff", ".woff2", ".ttf", ".otf",
               ".npy", ".npz", ".pkl", ".pickle", ".h5", ".onnx", ".pt", ".pth", ".safetensors", ".db", ".sqlite",
               ".lock", ".svg", ".ipynb", ".pptx", ".docx", ".xlsx"}
# Common config / data / script formats: known, so never "unclassified"; indexed as plain text
# unless the developer sets another kind (or "ignore") in file_types.
_KNOWN_DATA_EXT = {".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".xml", ".properties", ".csv",
                   ".tsv", ".env", ".lock", ".log", ".txt", ".rst", ".adoc", ".html", ".css", ".scss", ".sql",
                   ".sh", ".bash", ".zsh", ".bat", ".ps1", ".cmake", ".mk", ".mak", ".gradle", ".in", ".am",
                   ".gitignore", ".gitattributes", ".editorconfig", ".dockerignore",
                   # project / build-system formats (structure comes from Makefiles, CMake, compile db)
                   ".sln", ".vcxproj", ".vcproj", ".csproj", ".vbproj", ".props", ".targets", ".filters",
                   ".pbxproj", ".xcconfig", ".ac", ".m4", ".def", ".rc", ".manifest", ".hcl", ".tf",
                   ".tfvars", ".dockerfile", ".bazel", ".bzl", ".gn", ".gni", ".ninja", ".spec", ".pc.in"}


class IndexConfig:
    def __init__(self, repo_name: str, repo_root: Path, roots: list[Path], file_types: dict | None = None,
                 structure: list | None = None, extra_extensions: list | None = None, peers: list | None = None,
                 max_file_bytes: int = 2_000_000, exclude: list | None = None, chunking: str = "graph",
                 chunk_lines: int = 60, chunk_overlap: int = 15, skip_header_words: list | None = None,
                 skip_patterns: list | None = None, io_workers: int = parallel.IO_THREADS,
                 include_folders: list | None = None):
        self.repo_name, self.repo_root = repo_name, Path(repo_root).resolve()
        self.roots = [Path(r).resolve() for r in roots]
        self.file_types = {k.lower() if k.startswith(".") else k: v for k, v in (file_types or {}).items()}
        for ext in extra_extensions or []:              # legacy setting: treat as plain text units
            self.file_types.setdefault(ext.lower(), {"kind": "implementation", "parse_as": "text"})
        self.structure = structure or []
        self.peers = peers or []                         # [{"name":…, "path":…}]
        self.max_file_bytes = max_file_bytes
        self.exclude = [e.replace("\\", "/").strip("/") for e in (exclude or []) if e.strip()]
        self.include_folders = [e.replace("\\", "/").strip("/") for e in (include_folders or []) if e.strip()]
        self.chunking = chunking if chunking in ("graph", "sliding", "hybrid") else "graph"   # chunking.MODES
        self.chunk_lines = max(int(chunk_lines), 1)
        self.chunk_overlap = min(max(int(chunk_overlap), 0), self.chunk_lines - 1)
        self.skip = SkipRules(list(skip_header_words or []), list(skip_patterns or []))
        self.io_workers = max(1, int(io_workers))      # threads for file I/O; never changes the result

    def fingerprint(self, model_sha: str) -> str:
        return hashlib.sha256(json.dumps({
            "format": INDEX_FORMAT, "code": _code_version(), "model": model_sha,
            "roots": [str(r) for r in self.roots],
            "file_types": self.file_types, "structure": self.structure, "exclude": self.exclude,
            "include_folders": self.include_folders,
            "max_file_bytes": self.max_file_bytes, "chunking": self.chunking,
            "chunks": [self.chunk_lines, self.chunk_overlap],   # block size in graph mode too
            "skip": [self.skip.header_words, self.skip.patterns]}, sort_keys=True).encode()).hexdigest()

    def excluded(self, rel: str) -> bool:
        """rel matches an exclude glob, or lies inside a folder that does (build/** or build)."""
        return glob_match(rel, self.exclude)

    def output_folder_included(self, rel_dir: str) -> bool:
        return glob_match(rel_dir, self.include_folders)


def glob_match(rel: str, patterns: list) -> bool:
    """rel (a/b/c) matches a pattern itself or lies inside a folder that does. "**/name" matches
    at any depth, including the top (like .gitignore)."""
    parts = rel.split("/")
    for pat in patterns:
        alts = (pat, pat[3:]) if pat.startswith("**/") else (pat,)
        for p in alts:
            folder = p.rstrip("/*").rstrip("/") or p
            if fnmatch.fnmatch(rel, p) or any(fnmatch.fnmatch("/".join(parts[:i]), folder) for i in range(1, len(parts))):
                return True
    return False


def _code_version() -> str:
    """Hash of the code-graph package: a framework upgrade rebuilds every graph
    (cached embeddings are reused), so no repo keeps links made by older logic."""
    h = hashlib.sha256()
    for f in sorted(Path(__file__).parent.glob("*.py")):
        h.update(f.name.encode() + f.read_bytes())
    return h.hexdigest()[:16]


def _is_output_dir(name: str) -> bool:
    return name in _OUTPUT_DIRS or name.startswith(_OUTPUT_PREFIXES)


def _is_framework_install(path: Path) -> bool:
    """<repo>/mcp installed by this framework (its server and index code), not the repo's own."""
    return (path / "mcp_server.py").is_file() and (path / "codegraph").is_dir()


def collect_files(cfg: IndexConfig, coverage: Coverage | None = None):
    """→ (indexable [(rel, abs, lang)], unclassified {ext: [sample rel paths]}, skipped_secret count)
    The folders are walked in order; the per-file checks that read from disk run in threads
    (cfg.io_workers), and their results are combined in the same order. Every file found that is
    not indexable is recorded in `coverage` with its reason."""
    cov = coverage or Coverage()
    candidates, seen = [], set()
    for root in cfg.roots:
        if not root.exists():
            continue
        walk = [(str(root.parent), [], [root.name])] if root.is_file() else os.walk(root)
        for dp, dn, fns in walk:
            try:
                rel_dp = Path(dp).resolve().relative_to(cfg.repo_root).as_posix()
            except ValueError:
                rel_dp = None
            keep = []
            for d in sorted(dn):
                rel_d = d if rel_dp in (None, ".", "") else f"{rel_dp}/{d}"
                if d in _TOOL_DIRS or d.startswith(".rag"):
                    continue
                if d == "mcp" and rel_dp in (".", "") and _is_framework_install(Path(dp) / d):
                    continue
                if _is_output_dir(d) and not cfg.output_folder_included(rel_d):
                    if not cfg.excluded(rel_d):
                        cov.skip_folder("output_folder", rel_d)
                    continue
                keep.append(d)
            dn[:] = keep
            for fn in sorted(fns):
                ab = Path(dp) / fn
                try:
                    rel = ab.resolve().relative_to(cfg.repo_root).as_posix()
                except ValueError:
                    continue
                if rel in seen:
                    continue
                seen.add(rel)
                if rel.startswith(_FRAMEWORK_DIRS):
                    continue
                cov.file_found()
                if cfg.excluded(rel):
                    cov.skip("excluded", rel)
                    continue
                candidates.append((rel, ab, fn))
    out, unknown, secrets = [], {}, 0
    for kind, rel, ab, value in parallel.io_map(lambda c: _classify(cfg, *c), candidates, cfg.io_workers):
        if kind == "secret":
            secrets += 1
            cov.skip("secret", rel)
        elif kind == "unknown":
            unknown.setdefault(value, []).append(rel)
            cov.skip("unclassified", rel)
        elif kind == "index":
            out.append((rel, ab, value))
            if not PurePosixPath(rel).suffix and value == "text":
                cov.note("no_extension", rel)
        elif kind == "framework":
            cov.found -= 1                              # our own template: not the repository's content
        else:
            cov.skip(value, rel)
    return out, unknown, secrets


def _classify(cfg: IndexConfig, rel: str, ab: Path, fn: str) -> tuple:
    """One file → ("secret"|"skip"|"unknown"|"index"|"framework", rel, path, value): the language
    for "index", the extension for "unknown", the reason for "skip"."""
    if is_secret_file(ab):
        return "secret", rel, ab, None
    ext = PurePosixPath(fn).suffix.lower()
    if _is_framework_file(ab):                          # our own templates / instructions
        return "framework", rel, ab, None
    ft = cfg.file_types.get(ext) or cfg.file_types.get(fn)
    if ft is not None and str(ft.get("kind", "")).lower() == "ignore":
        return "skip", rel, ab, "ignored_type"
    lang = language_for(rel, cfg.file_types)
    if lang:
        return "index", rel, ab, lang
    if ext in _BINARY_EXT:
        return "skip", rel, ab, "binary"
    if fn.lower() in _LOCK_NAMES:
        return "skip", rel, ab, "lock_file"
    textual, shebang = _text_kind(ab)
    if not textual:
        return "skip", rel, ab, ("unreadable" if textual is None else "binary")
    if ext and ext not in _KNOWN_DATA_EXT:
        return "unknown", rel, ab, ext
    return "index", rel, ab, shebang or "text"          # config, data, scripts, files without an extension


_SHEBANG = (("python", "python"), ("perl", "perl"))


def _text_kind(path: Path) -> tuple:
    """→ (True if text / False if binary / None if unreadable, language from a #! line or "")."""
    try:
        with open(path, "rb") as f:
            head = f.read(4096)
    except OSError:
        return None, ""
    if b"\x00" in head:
        return False, ""
    first = head.split(b"\n", 1)[0].decode("utf-8", "replace") if head.startswith(b"#!") else ""
    return True, next((lang for key, lang in _SHEBANG if key in first), "")


def _is_framework_file(path: Path) -> bool:
    if path.suffix.lower() not in (".md", ".markdown", ".txt"):
        return False
    try:
        with open(path, "rb") as f:
            return _NOT_INDEXED_MARK in f.read(400)
    except OSError:
        return False


def _no_progress(*args, **kwargs) -> None:
    pass


def _read(item):
    """(rel, path, lang) → (rel, lang, bytes or None, sha256 or None) — runs in a thread."""
    rel, ab, lang = item
    try:
        raw = ab.read_bytes()
    except OSError:
        return rel, lang, None, None
    return rel, lang, raw, hashlib.sha256(raw).hexdigest()


def _parse(item):
    """(rel, text, lang, skip rules) → (tree or None, text as indexed, skipped blocks, redactions,
    error name). The per-file work — skip rules, secret redaction, parsing — may run in a worker
    process."""
    rel, text, lang, skip = item
    hits = []
    if skip:                                             # developer's skip rules: blanked, line numbers kept
        text, hits = skip.apply(text)
    text, n = redact(text)
    try:
        return extract(rel, text, lang), text, len(hits), n, None
    except Exception as e:                               # never let one odd file stop the index
        return None, text, len(hits), n, type(e).__name__


def build(cfg: IndexConfig, store: Store, embedder, model_sha: str, log=lambda *a: None, force=False,
          progress=_no_progress, parse_workers: int = 1) -> dict:
    """progress(stage, done, total) is called as work advances: stages "read", "parse",
    "embed" (reported by the embedder itself) and "write". parse_workers > 1 parses in worker
    processes (only from the setup page's / command line's build, see parallel.py)."""
    t0 = time.time()
    t_start = time.perf_counter()                       # reading + parsing + linking, for the speed record
    cov = Coverage()
    files, unknown, secret_files = collect_files(cfg, cov)
    hashes = {}
    sources = {}
    progress("read", 0, len(files))
    for i, (rel, lang, raw, sha) in enumerate(parallel.io_map(_read, files, cfg.io_workers)):
        progress("read", i, len(files))
        if raw is None:
            cov.skip("unreadable", rel)
            continue
        if _NOT_INDEXED_MARK in raw[:300]:         # framework's own instruction templates
            cov.found -= 1
            continue
        if len(raw) > HARD_MAX_BYTES:
            cov.skip("too_large", rel)
            log("WARN", f"  not indexed: {rel} is larger than {HARD_MAX_BYTES // 1_000_000} MB")
            continue
        if len(raw) > cfg.max_file_bytes:
            cov.note("large_as_text", rel)                 # too large to parse: indexed as plain text blocks
            lang = "text"
        hashes[rel] = sha
        sources[rel] = (raw.decode("utf-8", "replace"), lang)
    fp = cfg.fingerprint(model_sha)
    peer_sig = _peer_signature(cfg)
    if not force and store.meta("fingerprint") == fp and store.file_hashes() == hashes and \
            store.meta("peer_signature") == peer_sig:
        log("INDEX", f"Code graph up to date ({len(hashes)} files)")
        progress("write", 1, 1)
        return {"rebuilt": False, "files": len(hashes), "unclassified": store.meta("unclassified", {}),
                "coverage": store.meta("coverage", {})}

    # ── parse ────────────────────────────────────────────────────────────────
    st = resolve(cfg.repo_root, sorted(sources), cfg.structure)
    trees: dict[str, Node] = {}
    texts: dict[str, str] = {}                          # what was parsed (skip rules and redaction applied)
    redactions = skipped_files = skipped_blocks = 0
    jobs, fallback = [], []
    for i, (rel, (text, lang)) in enumerate(sources.items()):
        if st.index_mode.get(rel) == "skip":           # developer's manifest: not indexed at all
            continue
        lang = st.lang_override.get(rel, lang) if lang in ("c", "cpp") else lang
        jobs.append((rel, text, lang, cfg.skip or None))
    for (rel, _, _, _), (tree, text, n_skipped, n_redacted, error) in zip(
            jobs, parallel.parse_map(_parse, jobs, parse_workers, lambda i, n: progress("parse", i, n),
                                     log=lambda m: (fallback.append(m), log("WARN", m)))):
        texts[rel] = text
        redactions += n_redacted
        if n_skipped:
            skipped_files += 1
            skipped_blocks += n_skipped
        if tree is None:                                # never dropped: its text is still searchable
            log("WARN", f"  could not parse {rel} ({error}): indexed as plain text")
            cov.note("parse_error_as_text", rel)
            tree = extract(rel, text, "text")
        trees[rel] = tree
    if secret_files:
        log("WARN", f"  Skipped {secret_files} secret-store file(s)")
    if redactions:
        log("WARN", f"  Redacted {redactions} secret-looking value(s) before indexing")
    if skipped_blocks:
        log("INDEX", f"  Skip rules: {skipped_blocks} block(s) in {skipped_files} file(s) not indexed")

    # ── structure onto nodes ─────────────────────────────────────────────────
    for rel, root in trees.items():
        role = st.roles.get(rel, "implementation")
        ft = cfg.file_types.get(PurePosixPath(rel).suffix.lower()) or cfg.file_types.get(PurePosixPath(rel).name)
        if ft and rel not in st.from_manifest and ft.get("kind"):   # developer's file-type answer
            role = _KIND_ROLE.get(ft["kind"].lower(), role)
        targets = st.file_targets.get(rel, [])
        mode = st.index_mode.get(rel, "full")
        vis = st.visibility.get(rel)
        for n in root.walk():
            n.role = role
            n.target = targets[0] if targets else ""
            if vis and n.visibility == "public":
                n.visibility = vis
            if role == "generated":
                n.attrs["generated"] = st.generated.get(rel, True)
            if mode == "signatures" and n.kind in (FUNCTION, METHOD) and n.signature:
                n.attrs["body_omitted"] = "external code: signatures only"   # by manifest, not truncation
                n.text = n.signature + " { … }"

    edges, target_nodes = build_edges(trees, st)

    # ── interfaces: own definitions + peers' → links ─────────────────────────
    defines = ifc.collect_defines(trees)
    refs = ifc.collect_references(trees)
    defines_by_repo = {cfg.repo_name: defines}
    defines_by_repo.update(load_peer_defines(cfg))
    resolved = ifc.Resolver(defines_by_repo).resolve(refs)
    tmap = {f"target:{t.name}": t.uid for t in target_nodes}
    for e in ifc.link_edges(cfg.repo_name, resolved, defines_by_repo):
        e.src = tmap.get(e.src, e.src)
        edges.append(e)

    # ── chunks (sliding window / hybrid), after the graph links are built ────
    file_mode = {}                                     # external code indexed by signatures gets no windows
    for rel, root in trees.items():
        file_mode[rel] = "graph" if st.index_mode.get(rel) == "signatures" else cfg.chunking
        edges += chunking.add_chunks(root, texts.get(rel, ""), file_mode[rel], cfg.chunk_lines, cfg.chunk_overlap)

    # ── coverage: every indexed file must have something a search can return ───
    cov.indexed = len(trees)
    for rel, root in trees.items():
        if root.role in NOT_SEARCHED_ROLES:
            cov.note("not_returned_test", rel)
        elif chunking.searchable(root, file_mode[rel]):
            cov.searchable += 1
        else:
            cov.skip("empty", rel)
    coverage = cov.summary()
    for line in coverage_lines(coverage):
        log("INDEX", line)

    parse_seconds = time.perf_counter() - t_start      # reading, parsing, structure, links and chunks
    # ── embeddings (only new/changed text) ───────────────────────────────────
    all_nodes = [n for r in trees.values() for n in r.walk()] + target_nodes
    mode_of = lambda n: file_mode.get(n.file, cfg.chunking)
    to_embed = {}
    for n in all_nodes:
        n.attrs.pop("calls", None) if n.kind not in (FUNCTION, METHOD) else None
        if chunking.embeddable(n, mode_of(n)) and n.role not in NOT_SEARCHED_ROLES:
            to_embed[n.uid] = _embed_text(n)
    shas = {uid: hashlib.sha256(t.encode()).hexdigest() for uid, t in to_embed.items()}
    cached = store.cached_embeddings(set(shas.values()))
    missing = {sha: to_embed[uid] for uid, sha in shas.items() if sha not in cached}
    new_vecs, embed_seconds = {}, 0.0
    if missing and embedder is not None:
        t_embed = time.perf_counter()
        log("INDEX", f"Embedding {len(missing)} new/changed node(s) ({len(cached)} reused)...")
        items = sorted(missing.items(), key=lambda kv: len(kv[1]))   # length-sorted batches are faster
        vecs = embedder([t for _, t in items])
        new_vecs = {sha: v for (sha, _), v in zip(items, vecs)}
        embed_seconds = time.perf_counter() - t_embed

    # ── write ────────────────────────────────────────────────────────────────
    progress("write", 0, 1)
    with store.write() as db:
        for t in ("files", "nodes", "edges", "iface_refs"):
            db.execute(f"DELETE FROM {t}")
        if store.fts:
            db.execute("DELETE FROM nodes_fts")
        for rel, root in trees.items():
            db.execute("INSERT INTO files VALUES (?,?,?,?,?,?,?,?)",
                       (rel, hashes.get(rel, ""), root.lang, st.roles.get(rel, ""),
                        json.dumps(st.file_targets.get(rel, [])), st.generated.get(rel, ""),
                        int(bool(root.attrs.get("parse_errors"))), root.uid))
        rows, fts_rows = [], []
        for n in all_nodes:
            text_sha = shas.get(n.uid, "")
            attrs = {k: v for k, v in n.attrs.items() if k != "includes" or n.kind == FILE}
            rows.append((n.uid, n.file, n.kind, n.name, n.qualname, n.lang, n.start_line, n.end_line,
                         n.parent.uid if n.parent is not None else "", n.role, n.visibility, n.target,
                         n.signature, n.doc, n.text, json.dumps(attrs, ensure_ascii=False), text_sha,
                         _tokens(n.text)))
            if store.fts and chunking.keyword_indexed(n, mode_of(n)):
                fts_rows.append((n.uid, n.name, n.qualname, n.signature, n.doc, n.text if n.kind not in CONTAINERS
                                 else n.signature))
        db.executemany(f"INSERT OR REPLACE INTO nodes VALUES ({','.join('?' * 18)})", rows)
        if fts_rows:
            db.executemany("INSERT INTO nodes_fts VALUES (?,?,?,?,?,?)", fts_rows)
        db.executemany("INSERT INTO edges VALUES (?,?,?,?,?)",
                       [(e.src, e.dst, e.type, e.dst_name, e.confidence) for e in edges])
        db.executemany("INSERT INTO iface_refs VALUES (?)", [(json.dumps(r),) for r in refs])
        store.put_embeddings(db, new_vecs)
        live = set(shas.values())                       # drop embeddings no node uses any more
        db.execute("CREATE TEMP TABLE IF NOT EXISTS live (sha TEXT PRIMARY KEY)")
        db.execute("DELETE FROM live")
        db.executemany("INSERT OR IGNORE INTO live VALUES (?)", [(s,) for s in live])
        db.execute("DELETE FROM embeddings WHERE text_sha NOT IN (SELECT sha FROM live)")
        store.set_meta(db, "fingerprint", fp)
        store.set_meta(db, "peer_signature", peer_sig)
        store.set_meta(db, "unclassified", {k: v[:5] for k, v in unknown.items()})
        store.set_meta(db, "built_at", time.time())
        store.set_meta(db, "coverage", coverage)
        store.set_meta(db, "chunking", cfg.chunking)
        store.set_meta(db, "stats", {"files": len(trees), "nodes": len(all_nodes), "edges": len(edges),
                                     "interfaces_defined": len(defines),
                                     "implements": len(resolved["implements"]),
                                     "consumes": len(resolved["consumes"])})
    ifc.write_registry(store.dir / "interfaces.json", cfg.repo_name, defines, resolved)
    progress("write", 1, 1)
    log("INDEX", f"Code graph built: {len(trees)} files, {len(all_nodes)} nodes, {len(edges)} edges, "
                 f"{len(defines)} IDL interface(s), {len(resolved['implements'])} implementation link(s), "
                 f"{len(resolved['consumes'])} client link(s) in {time.time() - t0:.1f}s")
    if unknown:
        log("WARN", f"  Unclassified file types not indexed: {', '.join(sorted(unknown))} "
                    "(classify them in mcp/config.yaml → file_types)")
    return {"rebuilt": True, "files": len(trees), "nodes": len(all_nodes), "edges": len(edges),
            "embedded": len(new_vecs), "reused": len(cached), "chunking": cfg.chunking,
            "parallel_fallback": bool(fallback),
            "skipped": {"files": skipped_files, "blocks": skipped_blocks},
            # this computer's real speed, for later time estimates
            "speed": {"parse_seconds": parse_seconds, "parse_bytes": sum(len(t) for t, _ in sources.values()),
                      "embed_seconds": embed_seconds, "embed_work": sum(embed_work(len(t)) for t in missing.values())},
            "unclassified": {k: v[:5] for k, v in unknown.items()}, "coverage": coverage}


_KIND_ROLE = {"interface": "interface", "idl": "interface", "implementation": "implementation",
              "server": "implementation", "client": "implementation", "internal": "internal",
              "config": "config", "server-config": "config", "client-config": "config", "configuration": "config",
              "docs": "docs", "documentation": "docs", "data": "data", "test": "test", "build": "build",
              "tooling": "tooling", "script": "tooling", "generated": "generated", "external": "external"}


def _embed_text(n: Node) -> str:
    head = f"{n.kind} {n.qualname}" + (f" ({n.file})" if n.file else "")
    parts = [head]
    if n.signature and n.signature not in n.text[:len(n.signature) + 5]:
        parts.append(n.signature)
    if n.doc and n.doc not in n.text:
        parts.append(n.doc)
    parts.append(n.text)
    return "\n".join(parts)


def _tokens(text: str) -> int:
    return max(1, len(text) // 4)


def load_peer_defines(cfg: IndexConfig) -> dict:
    out = {}
    for p in cfg.peers:
        if p.get("name") == cfg.repo_name:
            continue
        reg = Path(p["path"]) / ".rag_index" / "interfaces.json"
        try:
            data = json.loads(reg.read_text())
            out[p["name"]] = data.get("defines", [])
        except (OSError, ValueError):
            continue
    return out


def _peer_signature(cfg: IndexConfig) -> str:
    """Changes when a peer republishes its interfaces → our links get re-resolved."""
    h = hashlib.sha256()
    for p in sorted(cfg.peers, key=lambda x: x.get("name", "")):
        if p.get("name") == cfg.repo_name:
            continue
        reg = Path(p["path"]) / ".rag_index" / "interfaces.json"
        try:
            data = json.loads(reg.read_text())
            h.update(json.dumps([(d["id"], d["fingerprint"]) for d in data.get("defines", [])]).encode())
        except (OSError, ValueError):
            h.update(b"-")
    return h.hexdigest()
