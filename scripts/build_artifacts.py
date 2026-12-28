"""Build the wheel and source archive from one checked input tree. No uploading."""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path, PurePosixPath
import gzip
import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
EPOCH = 1798329600


def require(condition, message):
    if not condition:
        raise ValueError(message)


def contents(blob, root, *, verify=False):
    members = {}
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as source:
        for member in source:
            key = member.name
            path = PurePosixPath(key)
            require(path.parts and path.parts[0] == root and str(path) == key, "unexpected source path")
            require(".." not in path.parts and key not in members, "ambiguous source path")
            require(member.isdir() or member.isreg(), "unexpected source file type")
            if verify:
                require(not (member.uname or member.gname or member.uid or member.gid or member.pax_headers),
                        "non-neutral tar headers")
                require(member.mtime == EPOCH, "inconsistent source timestamp")
            members[key] = None if member.isdir() else source.extractfile(member).read()
    return members


def normalize(blob, root):
    members = contents(blob, root)
    buffer = io.BytesIO()
    with gzip.GzipFile(filename="", fileobj=buffer, mode="wb", mtime=EPOCH) as stream:
        with tarfile.open(fileobj=stream, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            for name, data in sorted(members.items()):
                entry = tarfile.TarInfo(name)
                entry.mtime = EPOCH
                entry.type = tarfile.DIRTYPE if data is None else tarfile.REGTYPE
                entry.mode = 0o755 if data is None else 0o644
                entry.size = 0 if data is None else len(data)
                archive.addfile(entry, None if data is None else io.BytesIO(data))
    clean = buffer.getvalue()
    require(clean[3] == 0 and contents(clean, root, verify=True) == members, "archive mismatch")
    return clean


def build(dest):
    require(dest.is_absolute() and not dest.exists() and not dest.is_symlink(), "choose a new absolute path")
    require(not dest.resolve().is_relative_to(ROOT), "choose a directory outside the checkout")
    src = ROOT / "core"
    paths = set()
    for line in (src / "MANIFEST.in").read_text().splitlines():
        if line.startswith("include "):
            paths.update(line.split()[1:])
    require({"LICENSE", "NOTICE", "pyproject.toml", "README.md", "MANIFEST.in"} <= paths, "incomplete manifest")
    for name in ("LICENSE", "NOTICE"):
        require((ROOT / name).read_text() == (src / name).read_text(), "inconsistent credits")
    env = dict(os.environ, SOURCE_DATE_EPOCH=str(EPOCH), PIP_NO_INDEX="1", PYTHONNOUSERSITE="1")
    with tempfile.TemporaryDirectory() as scratch:
        stage = Path(scratch) / "input"
        output = Path(scratch) / "output"
        for name in sorted(paths):
            item = src / name
            require(item.is_relative_to(src) and item.resolve() == item and item.is_file(), "unexpected input")
            (stage / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(item, stage / name)
        subprocess.run([sys.executable, "-IB", "-m", "build", "--sdist", "--wheel", "--no-isolation",
                        "--outdir", str(output)], cwd=stage, env=env, check=True)
        whl, = output.glob("*.whl")
        sdist, = output.glob("*.tar.gz")
        root = sdist.name.removesuffix(".tar.gz")
        clean = normalize(sdist.read_bytes(), root)
        members = contents(clean, root, verify=True)
        expected = paths | {"setup.cfg", "PKG-INFO", "src/gunsmith_core.egg-info/SOURCES.txt"}
        require({k[len(root)+1:] for k,v in members.items() if v is not None} == expected, "sdist contents")
        with zipfile.ZipFile(whl) as archive:
            metadata = root + ".dist-info/"
            names = {n[4:] for n in paths if n.startswith("src/")}
            names.update(metadata + n for n in ("METADATA", "WHEEL", "entry_points.txt", "RECORD",
                                                 "top_level.txt", "licenses/LICENSE", "licenses/NOTICE"))
            require(len(names) == len(archive.namelist()) and names == set(archive.namelist()), "wheel contents")
            require(not archive.testzip() and not archive.comment, "wheel integrity")
            require(all(not m.extra and not m.comment for m in archive.infolist()), "extra wheel metadata")
            require(archive.read(metadata+"METADATA") == members[root+"/PKG-INFO"], "metadata mismatch")
            for name in paths:
                payload = (src / name).read_bytes()
                require(members[root+"/"+name] == payload, "source mismatch")
                if name.startswith("src/"):
                    require(archive.read(name[4:]) == payload, "module mismatch")
                if name in ("LICENSE", "NOTICE"):
                    require(archive.read(metadata+"licenses/"+name) == payload, "credit mismatch")
        dest.mkdir(mode=0o700)
        for filename, data in ((whl.name, whl.read_bytes()), (sdist.name, clean)):
            with (dest / filename).open("xb") as artifact:
                artifact.write(data)
            print(sha256(data).hexdigest(), filename, sep="  ")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python scripts/build_artifacts.py /absolute/new/directory")
    os.umask(0o077)
    build(Path(sys.argv[1]))
