"""C8: the project's output. JSON Lines: header, events, items, sources, targets, footer.

The project owns these files. The core only appends, and reads them back after a crash. A file
without a footer belongs to a run whose completion is unverified.
"""

from __future__ import annotations

import json
import os
import unicodedata
from collections.abc import Iterable, Iterator
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

from . import __version__
from .files import Lock, atomic_write, private_dir
from .ledger import Ledger
from .state import SharedState, StateError, _absolute, state_dir


def encode(record: dict) -> bytes:
    return (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8", "replace")


def _folder(job: str) -> str:
    """One folder name for one job name. `.` and `..` are names of jobs too, and never of another place."""
    name = quote(job, safe="")
    return name if name.strip(".") else name.replace(".", "%2E")


class Output:
    """Appends whole lines. `flush` returns only when they are on the disk."""

    def __init__(self, path: Path):
        private_dir(path.parent)
        self.path = path
        self._fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)

    def append(self, record: dict) -> None:
        data = memoryview(encode(record))
        while data:
            data = data[os.write(self._fd, data):]

    def flush(self) -> None:
        os.fsync(self._fd)

    def close(self) -> None:
        os.close(self._fd)


def read_records(path: Path) -> Iterator[dict]:
    with open(path, "rb") as handle:
        for line in handle:
            if line.endswith(b"\n"):
                yield json.loads(line)


def trim(path: Path) -> int:
    """Cut a half-written last line off. Returns how many bytes went."""
    data = path.read_bytes()
    keep = data.rfind(b"\n") + 1
    if keep < len(data):
        os.truncate(path, keep)
    return len(data) - keep


class ProjectStorage:
    """The default sink: one directory per project, holding its output, its target references and its ledger.

        output/<job>/<run>.jsonl    what was found
        targets.jsonl               opaque key -> what to request and where it was redirected to, without secrets
        ledger.sqlite               progress, by key only
    """

    def __init__(self, root: str | Path, *, state: SharedState | str | Path | None = None):
        self.root = _absolute(root)
        selected = state.directory if isinstance(state, SharedState) else state
        self.state_directory = _absolute(state_dir() if selected is None else selected)
        self._pair(self.root, self.state_directory)
        if isinstance(state, SharedState):
            if SharedState.inspect(state.directory) != state.owner:
                raise StateError("shared state changed while open")
            owner = state.owner
        else:
            with closing(SharedState(self.state_directory)) as shared:
                owner = shared.owner
        self.ledger = Ledger(self.root / "ledger.sqlite", owner=owner)
        self._refs: dict[str, dict] = {}
        self._targets = self.root / "targets.jsonl"
        if self._targets.exists():
            trim(self._targets)
            for record in read_records(self._targets):
                self._refs[record["key"]] = record["ref"]

    @staticmethod
    def _pair(root: Path, shared: Path) -> str | None:
        root, shared = _absolute(root), _absolute(shared)
        # Reject aliases even before either directory exists on case-insensitive,
        # normalization-insensitive volumes. Conservative on case-sensitive volumes.
        left, right = (Path(unicodedata.normalize("NFD", str(p)).casefold()) for p in (root, shared))
        if left.is_relative_to(right) or right.is_relative_to(left):
            raise StateError("project and shared state require separate directories")
        bound = Ledger.inspect(root / "ledger.sqlite")
        owner = SharedState.inspect(shared)
        if bound and bound != owner:
            raise StateError("project is bound to another or missing state directory")
        if bound:
            for output in (root / "output").glob("*/*.jsonl"):
                try:
                    with output.open("rb") as stream:
                        line = stream.readline()
                    if not line.endswith(b"\n"):
                        continue  # interrupted first append
                    header = json.loads(line)
                    if (header.get("type") != "header" or header.get("core") != __version__
                            or header.get("v") != 1 or header.get("run") != output.stem):
                        raise StateError("incompatible output header")
                except (ValueError, AttributeError, OSError):
                    raise StateError("cannot verify project output") from None
        return bound

    @staticmethod
    def check_owner(root: str | Path, state: SharedState) -> None:
        if ProjectStorage._pair(_absolute(root), state.directory) != state.owner:
            raise StateError("project and shared state do not match")

    def check_state(self, state: SharedState | None) -> None:
        if ((state is not None and state.owner != self.ledger.owner)
                or self._pair(self.root, self.state_directory) != self.ledger.owner):
            raise StateError("project and shared state do not match")

    def close(self) -> None:
        self.ledger.close()

    @staticmethod
    def peek(root: str | Path, key: str) -> dict | None:
        """One reference of a project, without opening the project."""
        return ProjectStorage.references_in(root).get(key)

    @staticmethod
    def references_in(root: str | Path) -> dict[str, dict]:
        path = Path(root) / "targets.jsonl"
        return {record["key"]: record["ref"] for record in read_records(path)} if path.exists() else {}

    # ------------------------------------------------------------ target references

    def remember(self, refs: Iterable[tuple[str, dict]]) -> None:
        """Durable before the ledger learns of the keys, so that a key can always be turned into a request."""
        new = []
        for key, ref in refs:
            old = self._refs.get(key)
            if old and old.get("hops") and "hops" not in ref:
                ref = ref | {"hops": old["hops"]}
            if ref != old:
                new.append((key, ref))
        if new:
            out = Output(self._targets)
            try:
                for key, ref in new:
                    out.append({"key": key, "ref": ref})
                out.flush()
            finally:
                out.close()
            self._refs.update(new)

    def reference(self, key: str) -> dict | None:
        return self._refs.get(key)

    def add_hop(self, key: str, url: str) -> int:
        """Note a redirect. Returns its number, which the ledger may hold; the address stays here."""
        ref = self._refs[key]
        hops = ref.get("hops", [])
        if url not in hops:
            hops = [*hops, url]
            self.remember([(key, ref | {"hops": hops})])
        return hops.index(url) + 1

    @staticmethod
    def addresses(ref: dict) -> list[str]:
        return [ref["url"], *ref.get("hops", [])]

    def references(self) -> dict[str, dict]:
        return dict(self._refs)

    def forget_references(self, keys: set[str]) -> int:
        gone = keys & self._refs.keys()
        if gone:
            for key in gone:
                del self._refs[key]
            atomic_write(self._targets, b"".join(encode({"key": k, "ref": r}) for k, r in self._refs.items()))
        return len(gone)

    # ------------------------------------------------------------ output

    def output_path(self, job: str, run: str) -> Path:
        return self.root / "output" / _folder(job) / f"{run}.jsonl"

    def open_output(self, job: str, run: str) -> Output:
        return Output(self.output_path(job, run))

    def outputs(self, job: str | None = None) -> list[Path]:
        return sorted((self.root / "output").glob(f"{_folder(job) if job is not None else '*'}/*.jsonl"))

    def run_lock(self, run: str) -> Lock:
        return Lock(self.root / "locks" / f"{run}.lock")
