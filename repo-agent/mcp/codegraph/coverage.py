"""What a GraphRAG holds: every file found in a repository, and for every file that is not
searchable, why (standard library only).

The rule: the content of every text file is indexed and searchable, except what the developer
chose to leave out (excluded folders or patterns, components left for a later batch, file types
set to "ignore", file types not answered yet) and what can't or mustn't be indexed (secret files,
binary files). Each of those is listed here by name — nothing is left out silently.
"""
from __future__ import annotations

# reason → how the setup page, the command line and the build log describe it
NOT_INDEXED = {
    "excluded": "excluded by you (folder or pattern, or left for a later batch)",
    "ignored_type": "file type set to ignore",
    "unclassified": "file type not answered yet (step 4)",
    "secret": "secret file (keys, credentials) — never indexed",
    "binary": "binary file (no text)",
    "lock_file": "dependency lock file (generated)",
    "too_large": "larger than the hard limit",
    "unreadable": "could not be read",
    "empty": "nothing to search (empty or only brackets)",
}
NOTES = {
    "large_as_text": "larger than max_file_kb: indexed as plain text blocks, not parsed",
    "parse_error_as_text": "could not be parsed: indexed as plain text blocks",
    "no_extension": "no file extension: indexed as text",
    "not_returned_test": "test code: indexed and linked as evidence, never returned as a result",
}
FOLDERS = {
    "output_folder": "build-output or dependency folder name, skipped unless listed in include_folders",
}
EXAMPLES = 50                                         # paths kept per reason


class Coverage:
    def __init__(self):
        self.found = 0
        self.indexed = 0
        self.searchable = 0
        self.not_indexed: dict[str, list[str]] = {}
        self.notes: dict[str, list[str]] = {}
        self.folders: dict[str, list[str]] = {}

    def file_found(self) -> None:
        self.found += 1

    def skip(self, reason: str, rel: str) -> None:
        self.not_indexed.setdefault(reason, []).append(rel)

    def note(self, what: str, rel: str) -> None:
        self.notes.setdefault(what, []).append(rel)

    def skip_folder(self, reason: str, rel: str) -> None:
        self.folders.setdefault(reason, []).append(rel)

    def summary(self) -> dict:
        def group(d, labels):
            return {k: {"count": len(v), "label": labels.get(k, k), "examples": sorted(v)[:EXAMPLES]}
                    for k, v in sorted(d.items()) if v}
        return {"files_found": self.found, "indexed": self.indexed, "searchable": self.searchable,
                "not_indexed": group(self.not_indexed, NOT_INDEXED), "notes": group(self.notes, NOTES),
                "skipped_folders": group(self.folders, FOLDERS)}


def lines(summary: dict, indent: str = "  ") -> list[str]:
    """A coverage summary as text lines (build log, command line)."""
    if not summary:
        return []
    out = [f"{indent}Coverage: {summary['searchable']:,} of {summary['files_found']:,} files found are searchable"]
    for key, title in (("not_indexed", "not indexed"), ("skipped_folders", "folders not walked"), ("notes", "note")):
        for g in (summary.get(key) or {}).values():
            ex = ", ".join(g["examples"][:5]) + (" …" if g["count"] > 5 else "")
            out.append(f"{indent}  {title}: {g['count']:,} — {g['label']}: {ex}")
    return out
