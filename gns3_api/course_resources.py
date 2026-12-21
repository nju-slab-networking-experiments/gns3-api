"""Prepare the image dependencies of a local course topology."""

import hashlib
import json
from pathlib import Path
import re
import tarfile
import tempfile
from types import SimpleNamespace
from urllib.parse import quote, urlsplit

import requests

from .vm_bootstrap import controller_session
from .import_local_images import (
    LocalImportController, archive_tags, ensure_docker_ssh, file_digest, image_filename, image_list_path, install,
    install_images, load_course_catalog, specs_from_rows, ssh_command,
)


DEVICE_FOLDERS = {"Cisco IOSv": "IOSv", "Cisco IOSvL2": "二层交换机", "c3745": "Cisco路由器"}
DOCKER_TAG = re.compile(r"ghcr\.io/myywee/([a-z0-9][a-z0-9_-]*):(lab[0-9]+)(-[a-zA-Z0-9][a-zA-Z0-9_.-]*)")


def docker_path(tag):
    match = DOCKER_TAG.fullmatch(tag)
    if not match:
        raise ValueError(f"Docker 标签不符合课程发布规则: {tag}")
    repository, lab, suffix = match.groups()
    return f"docker/{lab}/{repository}-{lab}{suffix}.tar.gz"


def _cache_path(cache_dir, name):
    parts = name.split("/")
    if any(not part or part in (".", "..") or re.search(r'[\\:*?"<>|\x00-\x1f]', part)
           or part.endswith((" ", ".")) for part in parts):
        raise ValueError(f"无效的课程镜像路径: {name}")
    root = Path(cache_dir).resolve()
    destination = root.joinpath(*parts)
    if not destination.resolve().is_relative_to(root):
        raise ValueError(f"镜像缓存路径超出缓存目录: {name}")
    return destination


def _metadata_path(path):
    return path.with_name(path.name + ".json")


def _metadata(path):
    try:
        data = json.loads(_metadata_path(path).read_text(encoding="utf-8"))
        if isinstance(data, dict) and {"size", "identity", "sha256"} <= data.keys():
            return data
    except (OSError, ValueError):
        pass
    return None


def _identify(path, kind, expected):
    if kind == "docker":
        return archive_tags(path, expected_tag=expected)[expected]
    with path.open("rb") as stream:
        magic = stream.read(4)
    if ((expected.endswith(".qcow2") and magic != b"QFI\xfb")
            or (kind == "dynamips" and magic != b"\x7fELF")):
        raise ValueError(f"{expected}: 设备镜像格式不符")
    return file_digest(path, "md5")


def cached_resource(cache_dir, resource_url, name, kind, expected):
    path = _cache_path(cache_dir, name)
    # The course OVA has a trusted, version-pinned digest, independent of cache metadata.
    pinned = expected if kind == "ova" else None
    if pinned and path.is_file() and file_digest(path, "sha256") == pinned:
        print(f"[cache] {name}", flush=True)
        return path, pinned
    metadata = None if pinned else _metadata(path)
    if (metadata and path.is_file() and path.stat().st_size == metadata["size"]
            and file_digest(path, "sha256") == metadata["sha256"]):
        print(f"[cache] {name}", flush=True)
        return path, metadata["identity"]

    base = urlsplit(resource_url)
    if base.scheme not in ("http", "https") or not base.hostname or base.query or base.fragment:
        raise ValueError(f"无效的课程镜像服务器地址: {resource_url}")
    url = resource_url.rstrip("/") + "/" + quote(name, safe="/")
    path.parent.mkdir(parents=True, exist_ok=True)
    part = metadata_part = None
    try:
        print(f"[download] {url}", flush=True)
        with (controller_session(url, desktop_auth=False) if pinned else requests.Session()) as session, session.get(
            url, stream=True, timeout=(10, 60), allow_redirects=False,
            headers={"Accept-Encoding": "identity"}
        ) as response:
            response.raise_for_status()
            if response.status_code != 200:
                raise ValueError(f"{name}: HTTP {response.status_code}")
            length = int(response.headers.get("Content-Length", "0"))
            if length <= 0:
                raise ValueError(f"{name}: 缺少有效的 Content-Length")
            size = 0
            next_percent = 10
            digest = hashlib.sha256()
            with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".part", delete=False) as stream:
                part = Path(stream.name)
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    size += len(chunk)
                    if size > length:
                        raise ValueError(f"{name}: 下载长度超过 {length}")
                    stream.write(chunk)
                    digest.update(chunk)
                    if pinned and size * 100 >= next_percent * length:
                        print(f"[download] {name} {size * 100 // length}%", flush=True)
                        next_percent = (size * 100 // length // 10 + 1) * 10
        if size != length:
            raise ValueError(f"{name}: 下载长度为 {size}，预期 {length}")
        if pinned:
            if digest.hexdigest() != pinned:
                raise ValueError("课程 OVA 的 SHA-256 校验失败")
            part.replace(path)
            return path, pinned
        if metadata and digest.hexdigest() != metadata["sha256"]:
            raise ValueError(f"{name}: 服务器内容与此前缓存的 SHA-256 不一致")
        identity = _identify(part, kind, expected)
        data = {"size": size, "sha256": digest.hexdigest(), "identity": identity}
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".part", delete=False) as stream:
            metadata_part = Path(stream.name)
            stream.write(json.dumps(data).encode("utf-8"))
        part.replace(path)
        metadata_part.replace(_metadata_path(path))
        return path, identity
    except (requests.RequestException, tarfile.TarError, KeyError, EOFError, OSError, ValueError) as exc:
        raise ValueError(f"{name}: {exc}") from exc
    finally:
        for temporary in (part, metadata_part):
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def _dependencies(topology, catalog, installed):
    groups = {}
    assigned = {}
    for node in topology["nodes"]:
        ref = topology["templates"][node["template"]]
        pinned = next((row for row in installed if ref.get("template_id")
                       and row["template_id"] == ref["template_id"]), None)
        name = pinned["name"] if pinned else ref.get("name")
        row = catalog.get(name)
        managed = row and (row["builtin"] or name in DEVICE_FOLDERS
                           or DOCKER_TAG.fullmatch(row.get("image", "")))
        matching = [item for item in installed if item["name"] == name]
        if not managed or (pinned and len(matching) > 1):
            if pinned or len(matching) == 1:
                continue
            if len(matching) > 1:
                raise ValueError(f"同名模板不唯一: {name}")
            raise ValueError(f"GNS3 中找不到模板: {name or ref.get('template_id')}")
        if len(matching) > 1:
            raise ValueError(f"同名模板不唯一: {name}")
        existing = matching[0] if len(matching) == 1 else {}
        compute = (node.get("compute_id") or ref.get("compute_id")
                   or existing.get("compute_id") or row.get("compute_id") or "local")
        if not row["builtin"] and assigned.setdefault(name, compute) != compute:
            raise ValueError(f"同一个课程模板不能同时绑定多个 compute: {name}")
        groups.setdefault(compute, {})[name] = row
    return groups


def _archive_dependencies(topology, catalog):
    """Match portable nodes by image, since template IDs belong to the exporter."""
    by_image = {}
    for row in catalog.values():
        kind = row["template_type"]
        if kind == "docker" and DOCKER_TAG.fullmatch(row["image"]):
            by_image[kind, row["image"]] = row
        elif row["name"] in DEVICE_FOLDERS:
            key = "hda_disk_image" if kind == "qemu" else "image"
            by_image[kind, row[key]] = row

    groups = {}
    for node in topology["nodes"]:
        kind = node["node_type"]
        properties = node.get("properties", {})
        image = properties.get("hda_disk_image" if kind == "qemu" else "image")
        row = by_image.get((kind, image))
        if row is None:
            continue
        # Portable exports use "local". GNS3 2.2 moves Docker and QEMU to the VM
        # when it exists. Keep these separate until we know the compute inventory.
        compute = None if kind in {"docker", "qemu"} else node.get("compute_id") or "local"
        groups.setdefault(compute, {})[row["name"]] = row
    return groups


def prepare_resources(topology, server, resource_url, cache_dir, ssh=None, ssh_config=None):
    catalog = load_course_catalog()
    api = LocalImportController(server, "local", None)
    is_archive = "archive_images" in topology
    groups = (_archive_dependencies(topology, catalog) if is_archive
              else _dependencies(topology, catalog, api.templates()))
    if not groups:
        return
    computes = {c["compute_id"]: c for c in api.get("/computes")}
    if None in groups:
        target = "vm" if "vm" in computes else "local"
        groups.setdefault(target, {}).update(groups.pop(None))
    for compute_id, rows in groups.items():
        if not computes.get(compute_id, {}).get("connected"):
            raise ValueError(f"目标 compute 未连接: {compute_id}")
        api.compute_id = compute_id
        specs, required_files, builtins = specs_from_rows(rows.values(), compute_id)
        if is_archive:
            referenced = {
                (node["node_type"], value)
                for node in topology["nodes"]
                for value in node.get("properties", {}).values() if isinstance(value, str)
            }
            required_files = {
                (kind, filename) for kind, filename in required_files & referenced
                if f"images/{kind}/{filename}" not in topology["archive_images"]
            }
        required_tags = {spec["image"] for spec in specs if spec["template_type"] == "docker"}
        installed_tags = {item["image"]: item for item in api.get(image_list_path(api, "docker"))} if required_tags else {}
        command = None
        if required_tags - installed_tags.keys():
            command = ssh_command(SimpleNamespace(server=server, ssh=ssh, ssh_config=ssh_config),
                                  computes[compute_id])
            ensure_docker_ssh(command)

        folder_by_file = {}
        for spec in specs:
            if spec["template_type"] in ("dynamips", "qemu"):
                _, spec_files, _ = specs_from_rows([dict(spec, builtin=False)], compute_id)
                for key in spec_files:
                    folder_by_file[key] = DEVICE_FOLDERS[spec["name"]]
        files = {}
        inventory = {kind: api.get(image_list_path(api, kind)) for kind in sorted({key[0] for key in required_files})}
        for kind, filename in sorted(required_files):
            name = f"{folder_by_file[kind, filename]}/{filename}"
            matches = [item for item in inventory[kind] if image_filename(item) == filename]
            if len(matches) > 1:
                raise ValueError(f"目标 compute 上镜像名称不唯一: {filename}")
            if matches:
                installed = matches[0]
                metadata = _metadata(_cache_path(cache_dir, name))
                if metadata and (metadata["size"], metadata["identity"]) != (installed["filesize"], installed["md5sum"]):
                    raise ValueError(f"目标 compute 上设备镜像与缓存不一致: {filename}")
                files[kind, filename] = (None, installed["filesize"], installed["md5sum"])
            else:
                path, checksum = cached_resource(cache_dir, resource_url, name, kind, filename)
                files[kind, filename] = (path, path.stat().st_size, checksum)
        archives = {}
        for tag in sorted(required_tags):
            if tag in installed_tags:
                identity = installed_tags[tag].get("image_id")
                if identity:
                    metadata = _metadata(_cache_path(cache_dir, docker_path(tag)))
                    if metadata and metadata["identity"] != identity:
                        raise ValueError(f"目标 compute 上 Docker 镜像与缓存不一致: {tag}")
                continue
            path, identity = cached_resource(cache_dir, resource_url, docker_path(tag), "docker", tag)
            archives[path] = {tag: identity}
        if is_archive:
            install_images(api, command, specs, files, archives)
        else:
            install(api, command, specs, files, archives, builtins, reuse_ready=True)
        if required_tags and required_tags - api.images():
            raise ValueError("目标 compute 上仍缺少 Docker 镜像，请重试")
