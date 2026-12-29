"""Build offline course archives from checksum-pinned CPython and universal wheels."""

import argparse
import hashlib
from io import BytesIO
import os
from pathlib import Path
import tarfile
import tempfile
import zipfile

import requests


ROOT = Path(__file__).resolve().parents[1]
RELEASE = "20261211"
PYTHON = "3.13.18"
RUNTIMES = {
    "windows-x64": ("x86_64-pc-windows-msvc", "4a00e4412e88a7fd2ca85331432f975f1da007e125b304a36c5b21a7a443bdfc"),
    "ubuntu-x64": ("x86_64-unknown-linux-gnu", "611aa9224aa2888f72cb561e68938a16fd6fdfef92a2bbdaee439adf54b61dca"),
    "ubuntu-arm64": ("aarch64-unknown-linux-gnu", "6e0b9d535850b27141d953ebeec44a92e6bef5fe4e72987b14527e4942b1e6f9"),
    "macos-x64": ("x86_64-apple-darwin", "55b6910ea46be6277d7076bae8a837f941907af146cba5327076a6d3e22d63ae"),
    "macos-arm64": ("aarch64-apple-darwin", "20f92cc152f5aa46ea47acace237833feb7c1b2a538e7845cca186aa69f99041"),
}
WHEELS = {
    "requests-2.34.2-py3-none-any.whl": "2a0d60c172f83ac6ab31e4554906c0f3b3588d37b5cb939b1c061f4907e278e0",
    "standard_telnetlib-3.13.0-py3-none-any.whl": "b268060a3220c80c7887f2ad9df91cd81e865f0c5052332b81d80ffda8677691",
    "urllib3-2.8.0-py3-none-any.whl": "0cf3cae568d36aa9576b28dfb35f11328f1cb974ca7647d9475ebb86c75ac6e3",
    "certifi-2026.11.20-py3-none-any.whl": "7422df25243767b9877031a2248cb14d09ddac9beee846f4cef3d5c9191d488f",
    "charset_normalizer-3.5.3-py3-none-any.whl": "96e268b0cbda016ac519513294fcd17032264085b600abaac58b93049477e132",
    "idna-3.22-py3-none-any.whl": "31a31af1332d71003834bba75d6ace36b5c68932a27e803d745d3fb0e78988e4",
}


def fetch(path, digest, offline):
    if not path.is_file():
        if offline:
            raise FileNotFoundError(f"缺少离线打包输入: {path}")
        if path.suffix == ".whl":
            name, version = path.name.split("-")[:2]
            info = requests.get(f"https://pypi.org/pypi/{name}/{version}/json", timeout=30)
            info.raise_for_status()
            url = next(item["url"] for item in info.json()["urls"] if item["filename"] == path.name)
        else:
            url = f"https://github.com/astral-sh/python-build-standalone/releases/download/{RELEASE}/{path.name}"
        data = requests.get(url, timeout=(15, 120))
        data.raise_for_status()
        if hashlib.sha256(data.content).hexdigest() != digest:
            raise ValueError(f"下载文件摘要不符: {path.name}")
        path.write_bytes(data.content)
    if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError(f"打包输入摘要不符: {path.name}")
    return path


def course_files(wheels, target):
    windows = target == "windows-x64"
    files = ["README.md", "requirements.txt", "launch.py", "start.ps1" if windows else "start.sh"]
    if windows:
        files.extend(("tools/install_windows.ps1", "WINDOWS-QUICKSTART.md"))
    if target.startswith("ubuntu-"):
        files.append("tools/install_ubuntu.sh")
    for pattern in ("gns3_api/*.py", "gns3_api/course_templates.json", "gns3_api/initialize_vm_ssh.ps1",
                    "gns3project/lab1.gns3project", "topologies/lab1-start/topology.json", "topologies/lab1-start/configs/*.cfg"):
        files.extend(p.relative_to(ROOT).as_posix() for p in sorted(ROOT.glob(pattern)))
    for name in files:
        data = (ROOT / name).read_bytes()
        if name.endswith(".sh"):
            data = data.replace(b"\r\n", b"\n")
        yield name, data
    for wheel in wheels:
        with zipfile.ZipFile(wheel) as archive:
            for item in archive.infolist():
                if not item.is_dir():
                    yield "runtime/packages/" + item.filename, archive.read(item)


def build(target, inputs, output, wheels, offline):
    triple, digest = RUNTIMES[target]
    filename = f"cpython-{PYTHON}+{RELEASE}-{triple}-install_only_stripped.tar.gz"
    archive = fetch(inputs / filename, digest, offline)
    windows = target == "windows-x64"
    suffix = ".zip" if windows else ".tar.gz"
    destination = output / f"gns3-course-{target}{suffix}"
    with tempfile.TemporaryDirectory(dir=output) as scratch, tarfile.open(archive) as source:
        temporary = Path(scratch) / destination.name
        if windows:
            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
                for item in source:
                    if item.isfile():
                        bundle.writestr("runtime/" + item.name, source.extractfile(item).read())
                for name, data in course_files(wheels, target):
                    bundle.writestr(name, data)
        else:
            with tarfile.open(temporary, "w:gz", compresslevel=4) as bundle:
                for item in source:
                    stream = source.extractfile(item) if item.isfile() else None
                    item.name = "runtime/" + item.name
                    bundle.addfile(item, stream)
                for name, data in course_files(wheels, target):
                    item = tarfile.TarInfo(name)
                    item.mode = 0o755 if name.endswith(".sh") else 0o644
                    item.size = len(data)
                    bundle.addfile(item, BytesIO(data))
        os.replace(temporary, destination)
    print(destination, destination.stat().st_size, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", type=Path, default=ROOT / "build" / "inputs")
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    parser.add_argument("--target", choices=RUNTIMES, action="append")
    parser.add_argument("--offline", action="store_true", help="所有输入均从本机读取")
    args = parser.parse_args()
    args.inputs.mkdir(parents=True, exist_ok=True)
    args.output.mkdir(parents=True, exist_ok=True)
    wheels = [fetch(args.inputs / name, digest, args.offline) for name, digest in WHEELS.items()]
    for target in args.target or RUNTIMES:
        build(target, args.inputs, args.output, wheels, args.offline)


if __name__ == "__main__":
    main()
