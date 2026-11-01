"""Stable hashing utility.

Uses explicit length-prefixing rather than a delimiter byte, so that no
combination of input parts can collide the way a NUL-delimited scheme
can -- this fixes the exact class of bug found during the AI
Collaboration Evaluation code audit (Phase 1A-1R): `{"a": "b\\x00c"}`
and `{"a\\x00b": "c"}` hashed identically under a NUL-separated scheme.
"""
import hashlib
import struct


def stable_hash(*parts: str) -> str:
    hasher = hashlib.sha256()
    for part in parts:
        part_bytes = part.encode("utf-8")
        hasher.update(struct.pack(">Q", len(part_bytes)))
        hasher.update(part_bytes)
    return hasher.hexdigest()
