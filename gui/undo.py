"""Undo for the setup page's steps (standard library only).

Before a step changes anything, what it is about to change is saved — once per step and setup
session, so undoing a step goes back to how things were before the step ran, however many times
it was repeated. Undoing a step undoes every later step too (newest first), so the setup can be
started again from that step.

What is saved, per step:
- files and folders the step writes (settings, VS Code configuration, instructions, skills, the
  repository's mcp/ folder, a copied model): copied to ~/.agentic-orchestration/undo/. A path
  that did not exist is recorded as missing, and undo removes it again. When its parent folder
  did not exist either, the topmost missing folder is recorded instead, so no empty folders stay.
- each repository's GraphRAG (the .rag_index folder: graph.sqlite and interfaces.json): copied to
  <repo>/.rag_index/undo/ (same disk as the GraphRAG, private like it), the database with SQLite's
  backup API. Undo writes the database back through SQLite too, so VS Code servers that have it
  open keep working. A GraphRAG folder that did not exist is removed again.
- the Python packages installed (name → version) before the install step; undo removes the
  packages it added.

Only the latest saved state of each step is kept; undoing a step uses it up.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import time
from pathlib import Path

STEPS = ("install", "model", "repos", "review", "configure", "verify")
PIP_OWN = {"pip", "setuptools", "wheel"}           # the environment's own tools: never removed
GRAPH_FILES = ("graph.sqlite", "graph.sqlite-wal", "graph.sqlite-shm")


def _size(p: Path) -> int:
    if p.is_file():
        return p.stat().st_size
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.is_dir() else 0


def _remove(p: Path) -> None:
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p)
    elif p.exists() or p.is_symlink():
        p.unlink()


def _copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.copytree(src, dst, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
    else:
        shutil.copy2(src, dst)


def topmost_missing(path: Path, root: Path) -> Path:
    """The path itself, or its highest ancestor below root that does not exist."""
    out = path
    for parent in path.parents:
        if parent == root or root not in parent.parents or parent.exists():
            break
        out = parent
    return out


class UndoStore:
    def __init__(self, framework: Path, session: str, home: Path | None = None):
        key = hashlib.sha256(str(framework.resolve()).encode()).hexdigest()[:12]
        self.root = (home or Path.home() / ".agentic-orchestration") / "undo" / key
        self.session = session

    # ── saving ───────────────────────────────────────────────────────────────
    def _dir(self, step: str) -> Path:
        if step not in STEPS:
            raise ValueError(f"unknown step {step!r}")
        return self.root / step

    def manifest(self, step: str) -> dict | None:
        try:
            return json.loads((self._dir(step) / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _save(self, step: str, m: dict) -> None:
        d = self._dir(step)
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)                    # private: holds copies of settings files
        tmp = d / "manifest.json.tmp"
        tmp.write_text(json.dumps(m, indent=1), encoding="utf-8")
        os.replace(tmp, d / "manifest.json")

    def _begin(self, step: str) -> dict:
        """This session's saved state of the step; one from an earlier session is replaced."""
        m = self.manifest(step)
        if m is None or m.get("session") != self.session:
            self.discard(step)
            m = {"session": self.session, "when": time.strftime("%Y-%m-%d %H:%M"), "files": [],
                 "graphs": [], "packages": None, "added": None}
            self._save(step, m)
        return m

    def save_paths(self, step: str, items) -> None:
        """items: [(path, root)] — root bounds the topmost-missing rule (the repository or the
        framework). Paths already saved in this session are left as they were first saved."""
        m = self._begin(step)
        known = {e["path"] for e in m["files"]}
        for path, root in items:
            path = topmost_missing(Path(path), Path(root))
            if str(path) in known or any(str(path).startswith(k + os.sep) for k in known):
                continue
            entry = {"path": str(path), "existed": path.exists() or path.is_symlink(), "copy": None}
            if entry["existed"]:
                entry["copy"] = f"files/{len(m['files'])}"
                _copy(path, self._dir(step) / entry["copy"])
            m["files"].append(entry)
            known.add(str(path))
        self._save(step, m)

    def save_graph(self, step: str, repo: str, repo_path: Path) -> None:
        m = self._begin(step)
        if any(g["repo"] == repo for g in m["graphs"]):
            return
        idx = Path(repo_path) / ".rag_index"
        live = idx / "graph.sqlite"
        entry = {"repo": repo, "index": str(idx), "existed": live.is_file(), "folder_existed": idx.is_dir(),
                 "others": [], "bytes": 0}
        if idx.is_dir():                         # interfaces.json and any other file of the GraphRAG
            for f in sorted(idx.iterdir()):
                if f.is_file() and f.name not in GRAPH_FILES:
                    (idx / "undo" / "others").mkdir(mode=0o700, parents=True, exist_ok=True)
                    shutil.copy2(f, idx / "undo" / "others" / f.name)
                    entry["others"].append(f.name)
        if entry["existed"]:
            (idx / "undo").mkdir(mode=0o700, exist_ok=True)
            copy = idx / "undo" / "graph.sqlite"
            _remove(copy)
            src = sqlite3.connect(f"file:{live}?mode=ro", uri=True)
            dst = sqlite3.connect(copy)
            try:
                src.backup(dst)
            finally:
                src.close()
                dst.close()
            os.chmod(copy, 0o600)
            entry["bytes"] = copy.stat().st_size
        m["graphs"].append(entry)
        self._save(step, m)

    def save_packages(self, step: str, installed: dict) -> None:
        m = self._begin(step)
        if m["packages"] is None:
            m["packages"] = installed
            self._save(step, m)

    def note_added(self, step: str, installed_now: dict) -> None:
        """After installing: which packages the step added (shown before undoing)."""
        m = self.manifest(step)
        if m and m.get("packages") is not None:
            m["added"] = sorted(n for n in installed_now if n not in m["packages"] and n not in PIP_OWN)
            self._save(step, m)

    # ── what can be undone ───────────────────────────────────────────────────
    def summary(self) -> dict:
        out = {}
        for step in STEPS:
            m = self.manifest(step)
            if not m:
                continue
            what = []
            if m["files"]:
                what.append(f"{len(m['files'])} file(s) or folder(s) put back as they were")
            for g in m["graphs"]:
                what.append(f"GraphRAG of {g['repo']}: " + (f"previous one restored ({g['bytes'] / 1e6:.1f} MB copy)"
                                                            if g["existed"] else "removed (there was none before)"))
            if m["packages"] is not None:
                added = m.get("added")
                what.append("packages added by this step removed" + (f" ({len(added)})" if added is not None else ""))
            out[step] = {"when": m["when"], "what": what,
                         "graph_bytes": sum(g["bytes"] for g in m["graphs"])}
        return out

    # ── undoing ──────────────────────────────────────────────────────────────
    def undo_from(self, step: str, log, uninstall=None, list_installed=None) -> list:
        """Undo `step` and every later step, newest first. → steps undone."""
        done = []
        for s in reversed(STEPS[STEPS.index(step):]):
            m = self.manifest(s)
            if not m:
                continue
            log(f"Undoing step {STEPS.index(s) + 1} ({s}), saved {m['when']}")
            for g in reversed(m["graphs"]):
                self._restore_graph(g, log)
            for e in reversed(m["files"]):
                p = Path(e["path"])
                _remove(p)
                if e["existed"]:
                    _copy(self._dir(s) / e["copy"], p)
                log(f"  {'restored' if e['existed'] else 'removed'}  {p}")
            if m["packages"] is not None and uninstall and list_installed:
                now = list_installed()
                added = sorted(n for n in now if n not in m["packages"] and n not in PIP_OWN)
                changed = sorted(n for n in now if n in m["packages"] and now[n] != m["packages"][n])
                if added:
                    uninstall(added)
                log(f"  removed {len(added)} package(s) added by the install step")
                if changed:
                    log(f"  {len(changed)} package(s) that were reinstalled at another version stay at the "
                        f"locked version (an earlier version can't be restored without downloading it): "
                        + ", ".join(changed))
            self.discard(s)
            done.append(s)
        return done

    @staticmethod
    def _restore_others(g: dict) -> None:
        """The GraphRAG's other files (interfaces.json, …) as they were."""
        idx = Path(g["index"])
        for f in idx.iterdir() if idx.is_dir() else ():
            if f.is_file() and f.name not in GRAPH_FILES and f.name not in g.get("others", []):
                f.unlink()
        for name in g.get("others", []):
            shutil.copy2(idx / "undo" / "others" / name, idx / name)

    def _restore_graph(self, g: dict, log) -> None:
        idx = Path(g["index"])
        live, copy = idx / "graph.sqlite", idx / "undo" / "graph.sqlite"
        self._restore_others(g)
        if g["existed"] and copy.is_file():
            idx.mkdir(mode=0o700, parents=True, exist_ok=True)
            src, dst = sqlite3.connect(f"file:{copy}?mode=ro", uri=True), sqlite3.connect(live)
            try:
                src.backup(dst)                 # written through SQLite: open readers stay consistent
            finally:
                src.close()
                dst.close()
            os.chmod(live, 0o600)
            log(f"  restored  GraphRAG of {g['repo']}")
            return
        try:
            for f in GRAPH_FILES:
                _remove(idx / f)
            if not g.get("folder_existed", True):   # the whole folder was made by the step
                shutil.rmtree(idx, ignore_errors=True)
            log(f"  removed   GraphRAG of {g['repo']} (there was none before)")
        except OSError:                          # still open (Windows): empty it instead
            dst = sqlite3.connect(live)
            try:
                sqlite3.connect(":memory:").backup(dst)
            finally:
                dst.close()
            log(f"  emptied   GraphRAG of {g['repo']} (it is open in VS Code; close VS Code to remove the file)")

    def discard(self, step: str) -> None:
        """Forget the saved state of a step (and free the GraphRAG copies)."""
        m = self.manifest(step)
        for g in (m or {}).get("graphs", []):
            shutil.rmtree(Path(g["index"]) / "undo", ignore_errors=True)
        shutil.rmtree(self._dir(step), ignore_errors=True)
