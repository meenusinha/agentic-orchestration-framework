"""Embedding with several threads that share one loaded model.

PyTorch releases Python's interpreter lock while it computes, so threads that each run the model
on their own batch work in parallel, with one copy of the model in memory. Each batch is split
into one part per thread, so memory use stays that of one batch. Measured on CPU with the
approved model, 268 code pieces: one caller with 8 PyTorch threads and batches of 64, 19.8 s;
4 threads with 2 PyTorch threads each, on parts of 16, 13.3 s; the vectors are the same
(largest difference 1e-7).

- Tokenizing is done under a lock: the fast tokenizer must not be used by two threads at once.
- Batches are returned in input order, so the stored vectors and the embedding cache do not
  depend on the number of threads.
- On a GPU, or with one thread, the model's own encode() is used, one batch at a time.
- PyTorch's thread count is process-wide; it is set for the build and restored afterwards.
"""
from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor

import numpy as np


MIN_PART = 8          # smaller parts cost more in overhead than they gain


def embed_threads(setting: int) -> int:
    """The `workers` setting → threads that embed at the same time (0 = automatic, 1 = off).
    Automatic: one thread per 2 CPU cores, each running PyTorch on 2 cores, so every core is used
    (measured: 4 threads × 2 cores and 8 × 1 were equally fast on 8 cores; 1 × 8 was 1.45× slower)."""
    if setting:
        return max(1, int(setting))
    return max(1, (os.cpu_count() or 1) // 2)


class ThreadedEncoder:
    """Encodes batches of texts into normalized float32 vectors, in order."""

    def __init__(self, model, threads: int):
        self._model = model
        self._threads = max(1, int(threads))
        self._lock = threading.Lock()

    def _on_cpu(self) -> bool:
        return getattr(self._model, "device", None) is None or str(self._model.device) == "cpu"

    def _sequential(self, batch: list) -> np.ndarray:
        return np.asarray(self._model.encode(batch, normalize_embeddings=True, show_progress_bar=False),
                          dtype=np.float32)

    def _shared(self, batch: list) -> np.ndarray:
        import torch
        with self._lock:
            prepare = getattr(self._model, "preprocess", None) or self._model.tokenize
            features = prepare(batch)
        features = {k: (v.to(self._model.device) if hasattr(v, "to") else v) for k, v in features.items()}
        with torch.inference_mode():
            vectors = self._model(features)["sentence_embedding"]
        return torch.nn.functional.normalize(vectors.float(), dim=1).cpu().numpy().astype(np.float32)

    def encode(self, batches: list, on_batch=lambda i: None):
        """Yield one array per batch, in order; on_batch(i) is called as batch i is yielded."""
        if self._threads <= 1 or len(batches) <= 1 or not self._on_cpu():
            for i, b in enumerate(batches):
                yield self._sequential(b)
                on_batch(i)
            return
        import torch
        before = torch.get_num_threads()
        torch.set_num_threads(max(1, (os.cpu_count() or 1) // self._threads))
        try:
            parts, owner = [], []
            for i, b in enumerate(batches):
                size = max(MIN_PART, -(-len(b) // self._threads))     # one part per thread, not tiny
                for j in range(0, len(b), size):
                    parts.append(b[j:j + size])
                    owner.append(i)
            with ThreadPoolExecutor(max_workers=self._threads) as ex:
                done, current = [], 0
                for k, out in enumerate(ex.map(self._shared, parts)):
                    done.append(out)
                    if k + 1 == len(parts) or owner[k + 1] != current:
                        yield np.vstack(done)
                        on_batch(current)
                        done, current = [], current + 1
        finally:
            torch.set_num_threads(before)
