"""Install the hash-locked packages (requirements.lock) with a progress bar (standard library only).

Two stages, both through pip with --require-hashes, so every file is checked against its pinned
SHA-256 exactly as a plain `pip install -r requirements.lock` would:
1. download: every package still to install is fetched (or taken from pip's cache) into a
   temporary folder; progress counts packages, and pip's lines say which file and how large.
2. install: the downloaded files are installed in small groups (--no-index: nothing else is
   fetched), weighted by file size, so the bar and the time left follow the real work.

Packages for another system or Python version (the lock file's markers, e.g. sys_platform ==
'win32') are left out, exactly as pip leaves them out; packages already installed at their locked
version are skipped unless everything is reinstalled.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

GROUP_BYTES = 40_000_000           # an install group: up to this many bytes …
GROUP_FILES = 8                    # … or this many files
_REQ = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==([^\s;\\]+)")


def canon(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_lock(path: Path) -> list:
    """→ [(name, version, requirement text with its hashes, marker or "")] in the lock file's order.
    A package can be listed more than once, with different markers (e.g. per Python version)."""
    blocks = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            m = _REQ.match(line)
            if not m:
                raise ValueError(f"unexpected line in {Path(path).name}: {line[:80]}")
            marker = line.split(";", 1)[1].rstrip("\\ ").strip() if ";" in line else ""
            blocks.append([canon(m.group(1)), m.group(2), [line], marker])
        elif blocks and line.strip().startswith("--hash"):
            blocks[-1][2].append(line)
    return [(n, v, "\n".join(lines), marker) for n, v, lines, marker in blocks]


def _file_package(filename: str) -> str:
    """Package name of a downloaded wheel or source archive."""
    if filename.endswith(".whl"):
        return canon(filename.split("-")[0])
    return canon(re.sub(r"\.(tar\.gz|zip|tar\.bz2)$", "", filename).rsplit("-", 1)[0])


class LockedInstaller:
    def __init__(self, python, lock: Path, log=lambda line: None, bar=lambda event: None, run=None):
        self.python, self.lock, self.log, self.bar = str(python), Path(lock), log, bar
        self.run = run or self._run

    # ── pip ──────────────────────────────────────────────────────────────────
    def _run(self, args: list, on_line) -> int:
        p = subprocess.Popen([self.python, "-m", "pip", *args, "--disable-pip-version-check"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             encoding="utf-8", errors="replace", bufsize=1)
        for line in p.stdout:
            on_line(line.rstrip("\n"))
        return p.wait()

    def installed(self) -> dict:
        out = subprocess.run([self.python, "-m", "pip", "list", "--format=json", "--disable-pip-version-check"],
                             capture_output=True, text=True, encoding="utf-8", errors="replace")
        try:
            return {canon(p["name"]): p["version"] for p in json.loads(out.stdout or "[]")}
        except ValueError:
            return {}

    def applicable(self, lock: list) -> list:
        """The lock entries meant for the target Python and system (markers evaluated by it)."""
        markers = sorted({b[3] for b in lock if b[3]})
        if not markers:
            return lock
        code = ("import json, sys\nfrom pip._vendor.packaging.markers import Marker\n"
                "print(json.dumps({m: Marker(m).evaluate() for m in json.loads(sys.argv[1])}))")
        out = subprocess.run([self.python, "-c", code, json.dumps(markers)], capture_output=True, text=True,
                             encoding="utf-8", errors="replace")
        try:
            ok = json.loads(out.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise RuntimeError("could not read the lock file's platform conditions: " + (out.stderr.strip()[-200:] or "?"))
        return [b for b in lock if not b[3] or ok.get(b[3])]

    def uninstall(self, names: list) -> None:
        if names and self.run(["uninstall", "-y", *names], self.log) != 0:
            raise RuntimeError("removing packages failed — see the log")

    # ── install ──────────────────────────────────────────────────────────────
    def install(self, force: bool = False) -> dict:
        lock = self.applicable(parse_lock(self.lock))
        have = {} if force else self.installed()
        todo = [b for b in lock if force or have.get(b[0]) != b[1]]
        if not todo:
            self.log("All packages are already installed at their locked versions.")
            self.bar(self._event("install", "", len(lock), len(lock), 1.0, 0))
            return {"installed": 0, "total": len(lock)}
        self.log(f"{len(todo)} of {len(lock)} packages to {'reinstall' if force else 'install'}")
        tmp = Path(tempfile.mkdtemp(prefix="ao-packages-"))
        try:
            self._download(todo, tmp)
            self._install_files(todo, tmp, force)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        # each group is installed without resolving dependencies (they are all in the lock file):
        # check afterwards that every installed package has what it needs
        if self.run(["check"], self.log) != 0:
            raise RuntimeError("some installed packages are missing what they need — see the log")
        self.bar(self._event("install", "", len(todo), len(todo), 1.0, 0))
        return {"installed": len(todo), "total": len(lock)}

    @staticmethod
    def _event(stage, current, done, total, overall, left):
        return {"event": "bar", "phase": "packages", "stage": stage, "repo": current, "done": done,
                "total": total, "overall": round(min(max(overall, 0.0), 1.0), 4), "stage_seconds_left": left}

    def _download(self, todo: list, folder: Path) -> None:
        req = folder / "download.txt"
        req.write_text("\n".join(b[2] for b in todo) + "\n", encoding="utf-8")
        n, seen, t0 = len(todo), [0], time.monotonic()
        current = [""]

        def on_line(line: str) -> None:
            self.log(line)
            m = re.match(r"(Collecting|Ignoring) ([A-Za-z0-9._-]+)", line)
            if m:
                seen[0] += 1
                current[0] = m.group(2)
            size = re.search(r"\(([\d.]+ [kMG]B)\)\s*$", line)
            if m or size:
                done = max(seen[0] - 1, 0)                   # the package being fetched isn't done yet
                rate = (time.monotonic() - t0) / done if done else 0
                self.bar(self._event("download", current[0] + (f" ({size.group(1)})" if size else ""),
                                     done, n, 0.5 * done / n, rate * (n - done)))
        rc = self.run(["download", "--no-deps", "--require-hashes", "-r", str(req), "-d", str(folder / "files")], on_line)
        if rc != 0:
            raise RuntimeError("downloading the packages failed — see the log (no network or package index?)")

    def _install_files(self, todo: list, folder: Path, force: bool) -> None:
        files = {_file_package(f.name): f.stat().st_size for f in (folder / "files").iterdir()}
        items = [(b, files[b[0]]) for b in todo if b[0] in files]   # packages for other platforms were skipped
        total = sum(s for _, s in items) or 1
        groups, group = [], []
        for b, s in items:
            if group and (len(group) >= GROUP_FILES or sum(x[1] for x in group) + s > GROUP_BYTES):
                groups.append(group)
                group = []
            group.append((b, s))
        if group:
            groups.append(group)
        done_bytes, done_n, t0 = 0, 0, time.monotonic()
        for i, group in enumerate(groups):
            names = ", ".join(b[0] for b, _ in group)
            rate = (time.monotonic() - t0) / done_bytes if done_bytes else 0
            self.bar(self._event("install", names, done_n, len(items), 0.5 + 0.5 * done_bytes / total,
                                 rate * (total - done_bytes)))
            req = folder / f"group{i}.txt"
            req.write_text("\n".join(b[2] for b, _ in group) + "\n", encoding="utf-8")
            rc = self.run(["install", "--no-deps", "--no-index", "--find-links", str(folder / "files"),
                           "--require-hashes", *(["--force-reinstall"] if force else []), "-r", str(req)], self.log)
            if rc != 0:
                raise RuntimeError(f"installing {names} failed — see the log")
            done_bytes += sum(s for _, s in group)
            done_n += len(group)
