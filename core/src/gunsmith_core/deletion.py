"""Remove one identifier from a project's output, its target references, its ledger and the shared state."""

from __future__ import annotations

from .envelope import ProjectStorage, encode, read_records, trim
from .files import atomic_write
from .keys import BadUrl, digest, normalize_url
from .optout import OptOut
from .state import SharedState


def forget(identifier: str, storage: ProjectStorage, state: SharedState | None = None) -> dict[str, int]:
    """Counts of what went. Put the identifier on the project's opt-out list first, or the next run may
    find it again. The identifier means what it means on that list: an address with a query is that
    address only. A page is found by the address that was asked for and by every address it was redirected
    to. An item that was only listed on a forgotten page stays, without its link to that page. External archives
    are untouched. What was spent stays counted."""
    storage.check_state(state)
    who = OptOut([identifier])
    paths = storage.outputs()
    locks = []
    try:
        for path in paths:
            lock = storage.run_lock(path.stem)
            if not lock.acquire():
                raise RuntimeError("a run is writing to this project; stop it first")
            locks.append(lock)
            trim(path)

        # First find every key, in all files. A record may hold a key and nothing else that matches.
        targets = {key for key, ref in storage.references().items() if who.matches(storage.addresses(ref), ref["params"])}
        for path in paths:
            for r in read_records(path):
                if r["type"] == "target" and r["key"] and who.matches(r["source"]):
                    targets.add(r["key"])
                elif r["type"] in {"item", "source"} and r["source"] and who.matches(r["source_url"]):
                    targets.add(r["source"])
        addresses = {url for key in targets if storage.reference(key) for url in storage.addresses(storage.reference(key))}
        items: set[str] = set()
        for path in paths:
            own = set()
            for r in read_records(path):
                if r["type"] == "header":
                    project, job = r["project"], r["job"]
                    own = {digest("item", project, job, u) for u in _normalized(addresses)}     # the page itself, kept as an item
                elif ((r["type"] in {"item", "source"} and r["key"] in own)
                      or (r["type"] == "item" and who.matches(r["data"]))):
                    items.add(r["key"])

        records = 0
        for path in paths:
            before = list(read_records(path))
            after = list(_retained(before, who, targets, items))
            if after != before:
                records += len(before) - len(after)
                atomic_write(path, b"".join(encode(r) for r in after))
        references = storage.forget_references(targets)
        rows = storage.ledger.forget(targets, items)
        shared = 0
        if state is not None:
            shared = state.forget_targets(targets)
            for gid in [gid for gid, label in state.labels().items() if who.matches(label)]:
                shared, rows = shared + state.forget_group(gid), rows + storage.ledger.forget_group(gid)
            state.settle_files()
        storage.ledger.settle_files()
        return {"items": len(items), "targets": len(targets), "records": records, "references": references,
                "ledger_rows": rows, "shared_rows": shared}
    finally:
        for lock in locks:
            lock.release()


def _retained(records, who, targets, items):
    """Keep evidence and the original observation counts for retained records."""
    for record in records:
        kept = _without(record, who, targets, items)
        if kept is not None:
            yield kept


def _normalized(addresses: set[str]):
    for url in addresses:
        try:
            yield normalize_url(url)
        except BadUrl:
            continue


def _without(record: dict, who: OptOut, targets: set[str], items: set[str]) -> dict | None:
    """The record as it may stay, or None."""
    kind = record["type"]
    if kind == "target":
        return None if record["key"] in targets else record
    if kind == "event":
        return None if who.matches(record.get("group")) else record
    if kind == "source":
        return None if record["key"] in items or record["source"] in targets else record
    if kind == "item":
        if record["key"] in items:
            return None
        if record["source"] in targets:
            return record | {"source": None, "source_url": None}
    return record
