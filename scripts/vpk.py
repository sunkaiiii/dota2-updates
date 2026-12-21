"""Minimal read-only VPK v2 reader (pure stdlib).

Supports the layout used by Dota 2's *pak01_dir.vpk*: single directory tree,
entries stored in sibling ``pak01_NNN.vpk`` archives (or inline preload data).
"""
from __future__ import annotations

import os
import struct
from dataclasses import dataclass

VPK_SIG = 0x55AA1234


class VpkError(RuntimeError):
    pass


@dataclass(frozen=True)
class VpkEntry:
    path: str
    archive_index: int
    offset: int
    length: int
    preload: bytes
    crc: int


class VpkArchive:
    def __init__(self, dir_vpk_path: str):
        self.path = os.path.abspath(dir_vpk_path)
        self.dir_path = os.path.dirname(self.path)
        self.entries: dict[str, VpkEntry] = {}
        self.version: int | None = None
        self._load_directory()

    @staticmethod
    def _cstr(buf: bytes, pos: int) -> tuple[str, int]:
        end = buf.find(b"\x00", pos)
        if end < 0:
            raise VpkError("unterminated string in VPK tree")
        return buf[pos:end].decode("utf-8", "replace"), end + 1

    def _load_directory(self) -> None:
        with open(self.path, "rb") as fh:
            header = fh.read(28)
            if len(header) < 12:
                raise VpkError("VPK too small")
            sig, version = struct.unpack_from("<II", header, 0)
            if sig != VPK_SIG:
                raise VpkError(f"bad VPK signature: {sig:#x}")
            self.version = version
            if version == 1:
                (tree_size,) = struct.unpack_from("<I", header, 8)
                tree_start = 12
            elif version == 2:
                tree_size = struct.unpack_from("<I", header, 8)[0]
                tree_start = 28
            else:
                raise VpkError(f"unsupported VPK version: {version}")
            fh.seek(tree_start)
            tree = fh.read(tree_size)
            if len(tree) != tree_size:
                raise VpkError("truncated VPK directory tree")
        self.tree_size = tree_size
        self.file_data_start = tree_start + tree_size
        pos = 0
        while pos < len(tree):
            ext, pos = self._cstr(tree, pos)
            if ext == "":
                break
            while pos < len(tree):
                path, pos = self._cstr(tree, pos)
                if path == "":
                    break
                while pos < len(tree):
                    name, pos = self._cstr(tree, pos)
                    if name == "":
                        break
                    if pos + 18 > len(tree):
                        raise VpkError("truncated VPK entry")
                    crc, preload_len, archive_index, offset, length, term = (
                        struct.unpack_from("<IHHIIH", tree, pos)
                    )
                    pos += 18
                    if term != 0xFFFF:
                        raise VpkError("bad VPK entry terminator")
                    preload = tree[pos : pos + preload_len]
                    pos += preload_len
                    full = (path + "/" if path else "") + name + ("." + ext if ext else "")
                    self.entries[full] = VpkEntry(
                        path=full,
                        archive_index=archive_index,
                        offset=offset,
                        length=length,
                        preload=preload,
                        crc=crc,
                    )

    def list_paths(self, prefix: str = "") -> list[str]:
        return sorted(p for p in self.entries if p.startswith(prefix))

    def read(self, path: str) -> bytes:
        entry = self.entries.get(path)
        if entry is None:
            raise VpkError(f"not in VPK: {path}")
        data = bytearray(entry.preload)
        if entry.length:
            if entry.archive_index == 0x7FFF:
                with open(self.path, "rb") as fh:
                    fh.seek(self.file_data_start + entry.offset)
                    data += fh.read(entry.length)
            else:
                archive_path = os.path.join(
                    self.dir_path, f"pak01_{entry.archive_index:03d}.vpk"
                )
                with open(archive_path, "rb") as fh:
                    fh.seek(entry.offset)
                    data += fh.read(entry.length)
        if len(data) != entry.length + len(entry.preload):
            raise VpkError(f"short read for {path}")
        return bytes(data)
