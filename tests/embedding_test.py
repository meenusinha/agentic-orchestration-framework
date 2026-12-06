#!/usr/bin/env python3
"""Checks for embedding with threads that share one model (codegraph/embedding.py), without the
real model: a stand-in model turns each text into a vector derived from the text, so results can
be compared exactly.

- the vectors come back in input order, one array per batch, for 1 to 8 threads;
- they equal the one-thread result; tokenizing never runs in two threads at once;
- PyTorch's thread count is restored afterwards.

Usage (with the framework's virtual environment):  .venv/bin/python tests/embedding_test.py
"""
import sys
import threading
import time
from pathlib import Path

import numpy as np
import torch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "repo-agent" / "mcp"))
from codegraph.embedding import ThreadedEncoder, embed_threads   # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(f"   {'PASS' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""), flush=True)


class FakeModel:
    """Vector of a text = its length and character sum; tokenizing checks it is never shared."""
    device = "cpu"

    def __init__(self):
        self.busy, self.overlap = False, False

    def _vec(self, t):
        return [float(len(t)), float(sum(map(ord, t)) % 997), 1.0]

    def preprocess(self, texts):
        if self.busy:
            self.overlap = True
        self.busy = True
        time.sleep(0.001)
        self.busy = False
        return {"ids": torch.tensor([self._vec(t) for t in texts])}

    def __call__(self, features):
        time.sleep(0.002)
        return {"sentence_embedding": features["ids"]}

    def encode(self, texts, normalize_embeddings=True, show_progress_bar=False):
        v = np.array([self._vec(t) for t in texts], dtype=np.float32)
        return v / np.linalg.norm(v, axis=1, keepdims=True)


def main() -> int:
    texts = [f"def f{i}():\n    return {i * i}" + "x" * (i % 13) for i in range(203)]
    batches = [texts[i:i + 16] for i in range(0, len(texts), 16)]
    model = FakeModel()
    ref = list(ThreadedEncoder(model, 1).encode(batches))
    before = torch.get_num_threads()
    for n in (2, 4, 8):
        seen = []
        out = list(ThreadedEncoder(model, n).encode(batches, on_batch=seen.append))
        same = len(out) == len(ref) and all(a.shape == b.shape and np.allclose(a, b, atol=1e-6)
                                            for a, b in zip(out, ref))
        check(f"{n} threads: same vectors, same order, one array per batch", same)
        check(f"{n} threads: progress reported for every batch, in order", seen == list(range(len(batches))))
    check("tokenizing never ran in two threads at once", not model.overlap)
    check("PyTorch's thread count is restored", torch.get_num_threads() == before)
    check("setting 1 turns threads off; 0 picks at least one", embed_threads(1) == 1 and embed_threads(0) >= 1)
    print(f"\n   {sum(results)}/{len(results)} checks passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    threading.current_thread().name = "main"
    sys.exit(main())
