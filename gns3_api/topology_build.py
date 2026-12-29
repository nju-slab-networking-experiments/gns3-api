"""Import portable GNS3 projects or build them from declarative topology files."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import tarfile
import sys
import time
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import urlsplit
from uuid import uuid4

import requests
from .course_resources import prepare_resources
from .vm_bootstrap import DEFAULT_RESOURCE_URL, DEFAULT_SERVER, controller_session, select_server
from .utils import ConsoleDisconnected, config_raw, config_router

DEFAULT_GNS3_SERVER = DEFAULT_SERVER
SUPPORTED_CONFIG_DRIVERS = {"docker_start", "ios", "vpcs", "raw"}
STOPPABLE_NODE_TYPES = {
    "docker",
    "dynamips",
    "iou",
    "qemu",
    "traceng",
    "virtualbox",
    "vmware",
    "vpcs",
}


class TopologyError(ValueError):
    """Raised when a topology document is invalid."""


class GNS3APIError(RuntimeError):
    """Raised when the GNS3 API returns an unexpected response."""

    def __init__(self, message: str, *, status_code: int | None = None, details: str = ""):
        super().__init__(message)
        self.status_code = status_code
        self.details = details


def _require_mapping(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TopologyError(f"{field} 必须是 JSON 对象")
    return value


def _require_non_empty_string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TopologyError(f"{field} 必须是非空字符串")
    return value.strip()


def _require_port_number(value: Any, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise TopologyError(f"{field} 必须是大于等于 0 的整数")
    return value


def _load_archive(path: Path) -> dict[str, Any]:
    """Read the portable project without extracting or rewriting its files."""
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            if names.count("project.gns3") != 1:
                raise TopologyError("工程包根目录必须包含唯一的 project.gns3")
            document = json.loads(archive.read("project.gns3").decode("utf-8"))
            # Check all device files before offering to replace an existing project.
            damaged = archive.testzip()
            if damaged is not None:
                raise TopologyError(f"工程包内文件损坏: {damaged}")
    except (zipfile.BadZipFile, zlib.error, RuntimeError, UnicodeError, json.JSONDecodeError) as exc:
        raise TopologyError(f"无法读取 GNS3 工程包 {path}: {exc}") from exc

    project = _require_mapping(document, "project.gns3")
    _require_non_empty_string(project.get("project_id"), "project_id")
    name = _require_non_empty_string(project.get("name"), "name")
    if name != project["name"] or name in {".", ".."} or any(c in name for c in "/\\\0"):
        raise TopologyError(f"工程名称无效: {name!r}")
    topology = _require_mapping(project.get("topology"), "topology")
    nodes, links = topology.get("nodes"), topology.get("links")
    if not isinstance(nodes, list) or not isinstance(links, list):
        raise TopologyError("工程包的 topology.nodes 和 topology.links 必须是数组")
    ids, node_names = set(), set()
    for index, node in enumerate(nodes):
        prefix = f"nodes[{index}]"
        _require_mapping(node, prefix)
        node_id = _require_non_empty_string(node.get("node_id"), f"{prefix}.node_id")
        node_name = _require_non_empty_string(node.get("name"), f"{prefix}.name")
        _require_non_empty_string(node.get("node_type"), f"{prefix}.node_type")
        _require_mapping(node.get("properties", {}), f"{prefix}.properties")
        if node_id in ids or node_name in node_names:
            raise TopologyError(f"工程包节点名称或 ID 重复: {node_name}")
        ids.add(node_id)
        node_names.add(node_name)
    names_by_id = {node["node_id"]: node["name"] for node in nodes}
    for index, link in enumerate(links):
        endpoints = _require_mapping(link, f"links[{index}]").get("nodes")
        if not isinstance(endpoints, list) or len(endpoints) != 2:
            raise TopologyError(f"links[{index}] 必须包含两个端点")
        for endpoint in endpoints:
            if _require_mapping(endpoint, "endpoint").get("node_id") not in ids:
                raise TopologyError(f"links[{index}] 引用了不存在的节点")
        link["endpoints"] = [
            {"node": names_by_id[end["node_id"]],
             "adapter": _require_port_number(end.get("adapter_number"), "adapter_number"),
             "port": _require_port_number(end.get("port_number"), "port_number")}
            for end in endpoints
        ]
    return {
        "project": {"name": name, "auto_start": False},
        "nodes": nodes,
        "links": links,
        "archive_images": {p for p in names if p.startswith("images/")},
    }


def load_topology(topology_path: str | Path) -> tuple[Path, dict[str, Any]]:
    path = Path(topology_path).resolve()
    try:
        if path.suffix.lower() == ".gns3project":
            return path, _load_archive(path)
        with path.open("r", encoding="utf-8") as file:
            topology = json.load(file)
    except FileNotFoundError as exc:
        raise TopologyError(f"拓扑文件不存在: {path}") from exc
    except json.JSONDecodeError as exc:
        raise TopologyError(
            f"拓扑 JSON 格式错误: {path}:{exc.lineno}:{exc.colno}: {exc.msg}"
        ) from exc

    validate_topology(topology, path.parent)
    return path, topology


def validate_topology(topology: Any, base_dir: Path) -> None:
    """Validate topology structure and all local config file references."""
    root = _require_mapping(topology, "topology")
    version = root.get("version")
    if version != 1:
        raise TopologyError(f"version 仅支持 1，当前值为 {version!r}")

    project = _require_mapping(root.get("project"), "project")
    _require_non_empty_string(project.get("name"), "project.name")
    if "auto_start" in project and not isinstance(project["auto_start"], bool):
        raise TopologyError("project.auto_start 必须是布尔值")
    if "stop_after_build" in project and not isinstance(
        project["stop_after_build"], bool
    ):
        raise TopologyError("project.stop_after_build 必须是布尔值")

    templates = _require_mapping(root.get("templates"), "templates")
    if not templates:
        raise TopologyError("templates 不能为空")
    for alias, template in templates.items():
        _require_non_empty_string(alias, "templates 的别名")
        spec = _require_mapping(template, f"templates.{alias}")
        if not spec.get("name") and not spec.get("template_id"):
            raise TopologyError(f"templates.{alias} 至少需要 name 或 template_id 之一")
        if spec.get("name") is not None:
            _require_non_empty_string(spec["name"], f"templates.{alias}.name")
        if spec.get("template_id") is not None:
            _require_non_empty_string(
                spec["template_id"], f"templates.{alias}.template_id"
            )

    nodes = root.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        raise TopologyError("nodes 必须是非空数组")

    node_names: set[str] = set()
    for index, node in enumerate(nodes):
        prefix = f"nodes[{index}]"
        spec = _require_mapping(node, prefix)
        name = _require_non_empty_string(spec.get("name"), f"{prefix}.name")
        if name in node_names:
            raise TopologyError(f"节点名称重复: {name}")
        node_names.add(name)

        template_alias = _require_non_empty_string(
            spec.get("template"), f"{prefix}.template"
        )
        if template_alias not in templates:
            raise TopologyError(f"节点 {name} 引用了不存在的模板别名: {template_alias}")

        position = _require_mapping(spec.get("position"), f"{prefix}.position")
        for coordinate in ("x", "y"):
            value = position.get(coordinate)
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise TopologyError(f"{prefix}.position.{coordinate} 必须是数字")

        if "properties" in spec:
            _require_mapping(spec["properties"], f"{prefix}.properties")

        if "config" in spec:
            config = _require_mapping(spec["config"], f"{prefix}.config")
            driver = _require_non_empty_string(
                config.get("driver"), f"{prefix}.config.driver"
            )
            if driver not in SUPPORTED_CONFIG_DRIVERS:
                supported = ", ".join(sorted(SUPPORTED_CONFIG_DRIVERS))
                raise TopologyError(
                    f"{prefix}.config.driver 不支持 {driver!r}，可选值: {supported}"
                )
            has_file = "file" in config
            has_commands = "commands" in config
            if has_file == has_commands:
                raise TopologyError(
                    f"{prefix}.config 必须且只能包含 file 或 commands 之一"
                )
            if has_file:
                config_file = _require_non_empty_string(
                    config["file"], f"{prefix}.config.file"
                )
                resolved = (base_dir / config_file).resolve()
                if not resolved.is_file():
                    raise TopologyError(f"节点 {name} 的配置文件不存在: {resolved}")
                _read_commands(config, base_dir)
            else:
                commands = config["commands"]
                if not isinstance(commands, list) or not commands:
                    raise TopologyError(f"{prefix}.config.commands 必须是非空数组")
                for command_index, command in enumerate(commands):
                    _require_non_empty_string(
                        command, f"{prefix}.config.commands[{command_index}]"
                    )

    links = root.get("links")
    if not isinstance(links, list):
        raise TopologyError("links 必须是数组")

    used_endpoints: set[tuple[str, int, int]] = set()
    for link_index, link in enumerate(links):
        prefix = f"links[{link_index}]"
        link_spec = _require_mapping(link, prefix)
        endpoints = link_spec.get("endpoints")
        if not isinstance(endpoints, list) or len(endpoints) != 2:
            raise TopologyError(f"{prefix}.endpoints 必须恰好包含两个端点")
        for endpoint_index, endpoint in enumerate(endpoints):
            endpoint_prefix = f"{prefix}.endpoints[{endpoint_index}]"
            endpoint_spec = _require_mapping(endpoint, endpoint_prefix)
            node_name = _require_non_empty_string(
                endpoint_spec.get("node"), f"{endpoint_prefix}.node"
            )
            if node_name not in node_names:
                raise TopologyError(
                    f"{endpoint_prefix} 引用了不存在的节点: {node_name}"
                )
            adapter = _require_port_number(
                endpoint_spec.get("adapter"), f"{endpoint_prefix}.adapter"
            )
            port = _require_port_number(
                endpoint_spec.get("port"), f"{endpoint_prefix}.port"
            )
            endpoint_key = (node_name, adapter, port)
            if endpoint_key in used_endpoints:
                raise TopologyError(
                    f"端口被重复连接: {node_name} adapter={adapter} port={port}"
                )
            used_endpoints.add(endpoint_key)


def _read_commands(config: dict[str, Any], base_dir: Path) -> list[str]:
    if "commands" in config:
        return [command.strip() for command in config["commands"]]

    config_path = (base_dir / config["file"]).resolve()
    commands: list[str] = []
    with config_path.open("r", encoding="utf-8") as file:
        for line in file:
            command = line.strip()
            if command and not command.startswith("#"):
                commands.append(command)
    if not commands:
        raise TopologyError(f"配置文件没有可执行命令: {config_path}")
    return commands


class GNS3Client:
    def __init__(
        self,
        server: str = DEFAULT_GNS3_SERVER,
        session: requests.Session | None = None,
        timeout: int = 30,
    ) -> None:
        self.server = server.rstrip("/")
        self.session = session or controller_session(server)
        self.timeout = timeout

    def _request(
        self,
        method: str,
        path: str,
        *,
        expected: tuple[int, ...],
        payload: dict[str, Any] | None = None,
        archive: BinaryIO | None = None,
    ) -> requests.Response:
        options = (
            {"data": archive, "headers": {"Content-Type": "application/octet-stream"},
             "timeout": (self.timeout, 600)}
            if archive is not None else {"json": payload, "timeout": self.timeout}
        )
        try:
            response = self.session.request(
                method,
                f"{self.server}{path}",
                **options,
            )
        except requests.RequestException as exc:
            raise GNS3APIError(f"无法连接 GNS3 服务 {self.server}: {exc}") from exc
        if response.status_code not in expected:
            details = response.text.strip()
            raise GNS3APIError(
                f"GNS3 API {method} {path} 返回 {response.status_code}: {details}",
                status_code=response.status_code,
                details=details,
            )
        return response

    def list_templates(self) -> list[dict[str, Any]]:
        return self._request("GET", "/templates", expected=(200,)).json()

    def list_projects(self) -> list[dict[str, Any]]:
        return self._request("GET", "/projects", expected=(200,)).json()

    def get_project(self, project_id: str) -> dict[str, Any]:
        return self._request("GET", f"/projects/{project_id}", expected=(200,)).json()

    def open_project(self, project_id: str) -> None:
        self._request("POST", f"/projects/{project_id}/open", expected=(200, 201, 204))

    def list_nodes(self, project_id: str) -> list[dict[str, Any]]:
        return self._request("GET", f"/projects/{project_id}/nodes", expected=(200,)).json()

    def list_links(self, project_id: str) -> list[dict[str, Any]]:
        return self._request("GET", f"/projects/{project_id}/links", expected=(200,)).json()

    def create_project(self, name: str) -> dict[str, Any]:
        return self._request(
            "POST", "/projects", expected=(201,), payload={"name": name}
        ).json()

    def import_project(self, path: Path) -> dict[str, Any]:
        # Reusing the exported UUID would trigger GNS3's snapshot restore mode.
        project_id = str(uuid4())
        with path.open("rb") as stream:
            project = self._request(
                "POST", f"/projects/{project_id}/import", expected=(200, 201), archive=stream
            ).json()
        if project.get("project_id") != project_id:
            raise GNS3APIError("GNS3 返回的工程 ID 与请求导入的 ID 不一致")
        return project

    def delete_project(self, project_id: str) -> None:
        try:
            self.remove_project(project_id, missing_ok=True)
        except GNS3APIError as exc:
            print(f"[WARN] 自动清理项目失败: {exc}")

    def stop_project(self, project_id: str, *, missing_ok: bool = False) -> None:
        expected = (200, 204, 409, 404) if missing_ok else (200, 204, 409)
        self._request("POST", f"/projects/{project_id}/stop", expected=expected)

    def remove_project(
        self, project_id: str, *, force: bool = False, missing_ok: bool = False
    ) -> None:
        if missing_ok or self.get_project(project_id).get("status") != "closed":
            self.stop_project(project_id, missing_ok=missing_ok)
        path = f"/projects/{project_id}"
        if force:
            path += "?force=true"
        expected = (204, 404) if missing_ok else (204,)
        self._request("DELETE", path, expected=expected)

    def create_node_from_template(
        self,
        project_id: str,
        template_id: str,
        node: dict[str, Any],
        compute_id: str | None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": node["name"],
            "x": node["position"]["x"],
            "y": node["position"]["y"],
        }
        if compute_id:
            payload["compute_id"] = compute_id
        return self._request(
            "POST",
            f"/projects/{project_id}/templates/{template_id}",
            expected=(201,),
            payload=payload,
        ).json()

    def create_link(
        self,
        project_id: str,
        link: dict[str, Any],
        nodes_by_name: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        endpoints = []
        for endpoint in link["endpoints"]:
            endpoints.append(
                {
                    "node_id": nodes_by_name[endpoint["node"]]["node_id"],
                    "adapter_number": endpoint["adapter"],
                    "port_number": endpoint["port"],
                }
            )
        return self._request(
            "POST",
            f"/projects/{project_id}/links",
            expected=(201,),
            payload={"nodes": endpoints},
        ).json()

    def update_node_properties(
        self,
        project_id: str,
        node_id: str,
        properties: dict[str, Any],
    ) -> dict[str, Any]:
        return self._request(
            "PUT",
            f"/projects/{project_id}/nodes/{node_id}",
            expected=(200,),
            payload={"properties": properties},
        ).json()

    def start_node(self, project_id: str, node_id: str) -> None:
        self._request(
            "POST",
            f"/projects/{project_id}/nodes/{node_id}/start",
            expected=(200, 409),
        )

    def stop_node(self, project_id: str, node_id: str) -> None:
        self._request(
            "POST",
            f"/projects/{project_id}/nodes/{node_id}/stop",
            expected=(200, 204, 409),
        )


def _resolve_templates(
    topology: dict[str, Any], available: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    by_id = {template.get("template_id"): template for template in available}
    by_name: dict[str, list[dict[str, Any]]] = {}
    for template in available:
        by_name.setdefault(template.get("name", ""), []).append(template)

    resolved: dict[str, dict[str, Any]] = {}
    used = {node["template"] for node in topology["nodes"]}
    for alias, spec in topology["templates"].items():
        if alias not in used:
            continue
        template = None
        if spec.get("template_id"):
            template = by_id.get(spec["template_id"])
        if template is None and spec.get("name"):
            matches = by_name.get(spec["name"], [])
            if len(matches) > 1:
                raise TopologyError(
                    f"模板名称 {spec['name']!r} 不唯一，请在 topology.json 中指定 template_id"
                )
            if matches:
                template = matches[0]
        if template is None:
            identity = spec.get("template_id") or spec.get("name")
            raise TopologyError(f"GNS3 中找不到模板 {alias}: {identity}")
        resolved[alias] = template
    return resolved


def _runtime_node(node: dict[str, Any]) -> dict[str, Any]:
    return {
        key: node.get(key)
        for key in (
            "node_id",
            "name",
            "node_type",
            "console",
            "console_host",
            "console_type",
            "compute_id",
        )
    }


def _write_state(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with state_path.open("w", encoding="utf-8") as file:
        json.dump(state, file, ensure_ascii=False, indent=2)
        file.write("\n")


def _docker_start_command(commands: list[str]) -> str:
    script = "; ".join(["set -e", *commands, "exec /bin/bash"])
    return f"/bin/bash -lc {shlex.quote(script)}"


def configure_docker_start_commands(
    client: GNS3Client,
    project_id: str,
    topology: dict[str, Any],
    topology_dir: Path,
    nodes_by_name: dict[str, dict[str, Any]],
    *,
    restart: bool = False,
) -> None:
    docker_nodes = [
        node
        for node in topology["nodes"]
        if node.get("config", {}).get("driver") == "docker_start"
    ]
    if not docker_nodes:
        return

    print("\n开始写入 Docker Start command...")
    for node_spec in docker_nodes:
        name = node_spec["name"]
        runtime = nodes_by_name.get(name)
        if runtime is None:
            raise TopologyError(f"运行状态中缺少节点: {name}")
        if runtime.get("node_type") != "docker":
            raise TopologyError(
                f"节点 {name} 使用 docker_start 驱动，但实际类型不是 docker"
            )

        commands = _read_commands(node_spec["config"], topology_dir)
        start_command = _docker_start_command(commands)
        if restart:
            client.stop_node(project_id, runtime["node_id"])
        updated = client.update_node_properties(
            project_id,
            runtime["node_id"],
            {"start_command": start_command},
        )
        nodes_by_name[name] = {**runtime, **updated}
        if restart:
            client.start_node(project_id, runtime["node_id"])
        action = "已更新并重启" if restart else "已写入"
        print(f"  [OK] {name}: {action}，{len(commands)} 条命令")
    print("[OK] Docker Start command 已应用")


def configure_nodes(
    topology: dict[str, Any],
    topology_dir: Path,
    nodes_by_name: dict[str, dict[str, Any]],
    *,
    client: GNS3Client | None = None,
    project_id: str | None = None,
) -> None:
    configurable_nodes = [
        node
        for node in topology["nodes"]
        if node.get("config")
        and node["config"].get("driver") != "docker_start"
    ]
    if not configurable_nodes:
        return

    print("\n开始应用设备配置...")
    for node_spec in configurable_nodes:
        name = node_spec["name"]
        runtime = nodes_by_name.get(name)
        if runtime is None:
            raise TopologyError(f"运行状态中缺少节点: {name}")
        console = runtime.get("console")
        if console is None:
            raise TopologyError(f"节点 {name} 没有可用的 console 端口")
        host = runtime.get("console_host") or "127.0.0.1"
        if host in {"0.0.0.0", "::", "[::]"} and client is not None:
            host = urlsplit(client.server).hostname or host
        config = node_spec["config"]
        commands = _read_commands(config, topology_dir)
        driver = config["driver"]
        print(f"  - {name}: {driver}, {len(commands)} 条命令")
        if (client is not None and runtime.get("node_type") in STOPPABLE_NODE_TYPES
                and runtime.get("status") != "started"):
            client.start_node(project_id, runtime["node_id"])
            runtime["status"] = "started"
            print(f"  [OK] 已启动待配置节点: {name}")
        if driver == "ios":
            try:
                config_router(console, commands, host=host)
            except ConsoleDisconnected:
                if client is None or runtime.get("node_type") != "qemu":
                    raise
                # QEMU can exit after a successful KVM probe but before the IOS prompt.
                from .import_local_images import tcg_options, TCG_OPTION
                for _ in range(5):
                    time.sleep(1)
                    node = next(n for n in client.list_nodes(project_id) if n["node_id"] == runtime["node_id"])
                    if node["status"] == "stopped":
                        break
                options = node["properties"].get("options") or ""
                if (node["status"] != "stopped" or "-enable-kvm" not in (node.get("command_line") or "").split()
                        or TCG_OPTION in options):
                    raise
                print(f"[qemu] {name} 在 KVM 启动期间退出，仅对该节点重试 TCG", flush=True)
                client.update_node_properties(project_id, runtime["node_id"], {"options": tcg_options(options)})
                client.start_node(project_id, runtime["node_id"])
                config_router(console, commands, host=host)
            if client is not None:
                client.stop_node(project_id, runtime["node_id"])
                runtime["status"] = "stopped"
                print(f"  [OK] 配置已保存并关闭: {name}")
        else:
            # Both VPCS and raw scripts already contain the complete command sequence.
            config_raw(console, commands, host=host)
    print("[OK] 所有设备配置已应用")


def stop_nodes(
    client: GNS3Client,
    project_id: str,
    nodes_by_name: dict[str, dict[str, Any]],
) -> tuple[list[str], list[str]]:
    stopped: list[str] = []
    always_running: list[str] = []
    print("\n开始关闭节点...")
    for name, node in reversed(list(nodes_by_name.items())):
        if node.get("node_type") not in STOPPABLE_NODE_TYPES:
            always_running.append(name)
            print(f"  [SKIP] 常驻节点无需关闭: {name}")
            continue
        if node.get("status") != "stopped":
            client.stop_node(project_id, node["node_id"])
            node["status"] = "stopped"
        stopped.append(name)
        print(f"  [OK] 已关闭: {name}")
    print("[OK] 所有可关机节点均已关闭")
    return stopped, always_running


def _expected_links(topology):
    return {frozenset((e["node"], e["adapter"], e["port"]) for e in link["endpoints"])
            for link in topology["links"]}


def _link_set(nodes, links):
    names = {node["node_id"]: node["name"] for node in nodes}
    return {frozenset((names[e["node_id"]], e["adapter_number"], e["port_number"]) for e in link["nodes"])
            for link in links}


def _import_archive(client, path, topology):
    name = topology["project"]["name"]
    project = client.import_project(path)
    project_id = project["project_id"]
    try:
        if project["name"] != name:
            raise GNS3APIError(f"导入后项目名称发生变化: {name} -> {project['name']}")
        if project.get("status") != "opened":
            client.open_project(project_id)
        nodes = client.list_nodes(project_id)
        links = client.list_links(project_id)
        by_name = {node["name"]: node for node in nodes}
        if len(nodes) != len(by_name) or by_name.keys() != {n["name"] for n in topology["nodes"]}:
            raise GNS3APIError("导入后的节点与工程包不一致")
        if (len(links) != len(topology["links"])
                or _link_set(nodes, links) != _expected_links(topology)):
            raise GNS3APIError("导入后的链路数量与工程包不一致")
        for spec in topology["nodes"]:
            if by_name[spec["name"]]["node_type"] != spec["node_type"]:
                raise GNS3APIError(f"导入后节点类型变化: {spec['name']}")
        for node in nodes:
            _require_non_empty_string(node.get("node_id"), "node_id")
        for link in links:
            _require_non_empty_string(link.get("link_id"), "link_id")
    except Exception:
        client.delete_project(project_id)
        raise
    print(f"[OK] 已导入工程: {name} ({project_id})，{len(nodes)} 个节点，{len(links)} 条链路")
    return project_id, by_name, links


def _create_from_templates(client, topology, topology_dir, apply_config):
    resolved_templates = _resolve_templates(topology, client.list_templates())
    project = client.create_project(topology["project"]["name"])
    project_id = project["project_id"]
    nodes_by_name: dict[str, dict[str, Any]] = {}
    links: list[dict[str, Any]] = []
    print(f"[OK] 项目已创建: {topology['project']['name']} ({project_id})")

    try:
        for node_spec in topology["nodes"]:
            template_spec = topology["templates"][node_spec["template"]]
            template = resolved_templates[node_spec["template"]]
            compute_id = node_spec.get("compute_id") or template_spec.get("compute_id")
            node = client.create_node_from_template(
                project_id, template["template_id"], node_spec, compute_id
            )
            if node_spec.get("properties"):
                updated = client.update_node_properties(
                    project_id, node["node_id"], node_spec["properties"]
                )
                node.update(updated)
            nodes_by_name[node_spec["name"]] = node
            print(f"  [OK] 节点: {node_spec['name']} <- {template['name']}")

        if apply_config:
            configure_docker_start_commands(
                client,
                project_id,
                topology,
                topology_dir,
                nodes_by_name,
            )

        for link_spec in topology["links"]:
            link = client.create_link(project_id, link_spec, nodes_by_name)
            links.append(link)
            left, right = link_spec["endpoints"]
            print(
                "  [OK] 链路: "
                f"{left['node']}[{left['adapter']}/{left['port']}] <-> "
                f"{right['node']}[{right['adapter']}/{right['port']}]"
            )

        if topology["project"].get("auto_start", True):
            print("\n开始启动节点...")
            deferred = {
                spec["name"] for spec in topology["nodes"]
                if spec.get("config", {}).get("driver") == "ios"
            } if apply_config else set()
            for name, node in nodes_by_name.items():
                if name in deferred:
                    continue
                client.start_node(project_id, node["node_id"])
                node["status"] = "started"
                print(f"  [OK] 已启动: {name}")
    except Exception:
        client.delete_project(project_id)
        raise

    return project_id, nodes_by_name, links


def _reuse_project(client, topology, topology_file, runtime_path, server):
    name = topology["project"]["name"]
    saved = {}
    if runtime_path.is_file():
        saved = _require_mapping(json.loads(runtime_path.read_text(encoding="utf-8")), "build_state")
        if saved.get("project_name") != name:
            saved = {}

    projects = client.list_projects()
    project = next((row for row in projects if row["project_id"] == saved.get("project_id")), None)
    if project is None:
        matches = [row for row in projects if row["name"] == name]
        if not matches:
            return None
        if len(matches) > 1:
            raise TopologyError(f"存在多个同名工程 {name}，请指定对应的 --state 文件")
        project = matches[0]
        saved = {}

    project_id = project["project_id"]
    if project["status"] == "closed":
        client.open_project(project_id)
    elif project["status"] != "opened":
        raise TopologyError(f"工程 {name} 当前状态为 {project['status']}，请稍后重试")

    nodes = client.list_nodes(project_id)
    links = client.list_links(project_id)
    if not saved:
        # A name alone can refer to a different project. Allow student additions.
        names = {node["node_id"]: node["name"] for node in nodes}
        expected_nodes = {node["name"] for node in topology["nodes"]}
        expected_links = _expected_links(topology)
        actual_links = _link_set(nodes, links)
        if "archive_images" in topology:
            types = {n["name"]: n["node_type"] for n in nodes}
            if any(types.get(n["name"]) != n["node_type"] for n in topology["nodes"]):
                raise TopologyError(f"同名工程 {name} 的设备与工程包不符，已保留原工程")
        if not expected_nodes.issubset(names.values()) or not expected_links.issubset(actual_links):
            raise TopologyError(f"同名工程 {name} 的节点或链路与拓扑不符，请核对工程和 --state 文件")
        saved = {"schema_version": 1, "topology_file": topology_file.name,
                 "project_id": project_id, "project_name": name, "configured": None}

    saved.update(server=server, nodes={node["name"]: _runtime_node(node) for node in nodes},
                 link_ids=[link["link_id"] for link in links])
    _write_state(runtime_path, saved)
    print(f"[OK] 已打开已有工程: {project['name']} ({project_id})，保留当前设备配置")
    if saved.get("configuration_error"):
        print(f"[WARN] 上次配置未完成: {saved['configuration_error']}。可用 topology configure 显式重试。")
    return saved


def build_topology(
    topology_path: str | Path,
    *,
    server: str | None = None,
    hypervisor: str | None = None,
    ova: Path | None = None,
    state_path: str | Path | None = None,
    apply_config: bool = True,
    resource_url: str | None = None,
    cache_dir: Path | None = None,
    ssh: str | None = None,
    ssh_config: Path | None = None,
) -> dict[str, Any]:
    topology_file, topology = load_topology(topology_path)
    if state_path is not None:
        target = Path(state_path).resolve()
        if target == topology_file or target.suffix.lower() == ".gns3project" or target.is_dir() or target.parent.is_file():
            raise TopologyError("状态文件不能覆盖拓扑源文件或工程包，且必须是有效文件路径")
    desktop = server is None and sys.platform in ("win32", "linux")
    if resource_url is None and (hypervisor or ova):
        resource_url = DEFAULT_RESOURCE_URL
    with select_server(topology, server, hypervisor, ova, resource_url=resource_url or DEFAULT_RESOURCE_URL,
                       cache_dir=cache_dir) as target:
        client = GNS3Client(target)
        state = _build_project(client, target, topology_file, topology, state_path, apply_config,
                               resource_url, cache_dir, ssh, ssh_config)
        if desktop:
            from .desktop import project_file
            project = client.get_project(state["project_id"])
            state["desktop_file"] = str(project_file(project))
        return state


def prepare_images(topology_path, *, server=None, hypervisor=None, ova=None,
                   resource_url=DEFAULT_RESOURCE_URL, cache_dir=None, ssh=None, ssh_config=None):
    _, topology = load_topology(topology_path)
    with select_server(topology, server, hypervisor, ova, resource_url=resource_url,
                       cache_dir=cache_dir, prepare_only=True) as target:
        _prepare_images(topology, target, resource_url, cache_dir, ssh, ssh_config)


def _prepare_images(topology, server, resource_url, cache_dir, ssh, ssh_config):
    if resource_url is not None:
        if cache_dir is None:
            cache_root = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME")
            cache_dir = (Path(cache_root) if cache_root else Path.home() / ".cache") / "GNS3Course" / "cache"
        try:
            prepare_resources(topology, server, resource_url, cache_dir, ssh, ssh_config)
        except (ValueError, OSError, requests.RequestException, subprocess.SubprocessError, tarfile.TarError) as exc:
            raise TopologyError(f"实验镜像准备失败: {exc}") from exc


def _build_project(client, server, topology_file, topology, state_path, apply_config,
                   resource_url, cache_dir, ssh, ssh_config):
    is_archive = "archive_images" in topology
    topology_dir = topology_file.with_suffix("") if is_archive else topology_file.parent
    runtime_path = (
        Path(state_path).resolve()
        if state_path is not None
        else topology_dir / "build_state.json"
    )
    existing = _reuse_project(client, topology, topology_file, runtime_path, server)
    if existing is not None:
        return existing
    _prepare_images(topology, server, resource_url, cache_dir, ssh, ssh_config)
    if is_archive:
        project_id, nodes_by_name, links = _import_archive(client, topology_file, topology)
    else:
        project_id, nodes_by_name, links = _create_from_templates(client, topology, topology_dir, apply_config)
    state = {
        "schema_version": 1,
        "topology_file": topology_file.name,
        "project_id": project_id,
        "project_name": topology["project"]["name"],
        "server": server,
        "built_at": datetime.now(timezone.utc).isoformat(),
        "nodes": {name: _runtime_node(node) for name, node in nodes_by_name.items()},
        "link_ids": [link.get("link_id") for link in links],
        "configured": False,
    }
    _write_state(runtime_path, state)
    print(f"[OK] 运行状态已写入: {runtime_path}")

    configuration_failure = None
    if apply_config:
        try:
            if not is_archive:
                configure_nodes(topology, topology_dir, nodes_by_name,
                                client=client, project_id=project_id)
        except Exception as exc:
            configuration_failure = exc
            state["configuration_error"] = str(exc)
            state["configuration_failed_at"] = datetime.now(timezone.utc).isoformat()
            _write_state(runtime_path, state)
            print("[WARN] 配置失败；项目已保留，可修正后使用 configure 子命令重试")
        else:
            state["configured"] = True
            state["configured_at"] = datetime.now(timezone.utc).isoformat()
            _write_state(runtime_path, state)

    if topology["project"].get("stop_after_build", True):
        try:
            stopped, always_running = stop_nodes(
                client,
                project_id,
                nodes_by_name,
            )
        except Exception as stop_error:
            print("[WARN] 节点关闭失败；项目已保留，请在 GNS3 中检查节点状态")
            if configuration_failure is not None:
                raise TopologyError(f"配置失败: {configuration_failure}。关闭节点也失败: {stop_error}") from configuration_failure
            raise
        state["nodes_stopped"] = True
        state["stopped_at"] = datetime.now(timezone.utc).isoformat()
        state["stopped_nodes"] = stopped
        state["always_running_nodes"] = always_running
        _write_state(runtime_path, state)

    if configuration_failure is not None:
        raise configuration_failure
    if apply_config and not topology["project"].get("stop_after_build", True):
        for node in nodes_by_name.values():
            if node.get("status") == "stopped":
                client.start_node(project_id, node["node_id"])
                node["status"] = "started"
    return state


def configure_existing(
    topology_path: str | Path,
    *,
    state_path: str | Path | None = None,
) -> dict[str, Any]:
    topology_file, topology = load_topology(topology_path)
    if "archive_images" in topology:
        raise TopologyError("重新配置需要 JSON 拓扑，工程包自带配置")
    runtime_path = (
        Path(state_path).resolve()
        if state_path is not None
        else topology_file.parent / "build_state.json"
    )
    try:
        with runtime_path.open("r", encoding="utf-8") as file:
            state = json.load(file)
    except FileNotFoundError as exc:
        raise TopologyError(f"运行状态文件不存在: {runtime_path}") from exc

    project_id = _require_non_empty_string(
        state.get("project_id"), "build_state.project_id"
    )
    server = state.get("server") or DEFAULT_GNS3_SERVER
    _require_non_empty_string(server, "build_state.server")
    nodes = _require_mapping(state.get("nodes"), "build_state.nodes")
    # An old Lab1 state may still point at IOSv. Reject the mismatch before
    # stopping any device or sending c3745 interface commands.
    for spec in topology["nodes"]:
        template = topology["templates"][spec["template"]]
        if template.get("name") == "c3745" and nodes.get(spec["name"], {}).get("node_type") != "dynamips":
            raise TopologyError(f"{spec['name']} 不匹配 c3745，已保留原工程配置")
    client = GNS3Client(server)
    state["configured"] = False
    state.pop("configured_at", None)
    state.pop("configuration_error", None)
    state["configuration_started_at"] = datetime.now(timezone.utc).isoformat()
    _write_state(runtime_path, state)

    failure = None
    try:
        configure_docker_start_commands(
            client,
            project_id,
            topology,
            topology_file.parent,
            nodes,
            restart=True,
        )

        # Quiesce IOS nodes first, including nodes left running by a previous run.
        for node_spec in topology["nodes"]:
            config = node_spec.get("config")
            if not config or config.get("driver") != "ios":
                continue
            runtime = nodes[node_spec["name"]]
            if runtime.get("node_type") in STOPPABLE_NODE_TYPES:
                client.stop_node(project_id, runtime["node_id"])
                runtime["status"] = "stopped"

        configure_nodes(topology, topology_file.parent, nodes,
                        client=client, project_id=project_id)
        if not topology["project"].get("stop_after_build", True):
            for node in nodes.values():
                if node.get("status") == "stopped":
                    client.start_node(project_id, node["node_id"])
                    node["status"] = "started"
        state["configured"] = True
        state["configured_at"] = datetime.now(timezone.utc).isoformat()
    except Exception as exc:
        failure = exc
        state["configuration_error"] = str(exc)
        state["configuration_failed_at"] = datetime.now(timezone.utc).isoformat()
    finally:
        state["nodes"] = {
            name: _runtime_node(node) for name, node in nodes.items()
        }
        _write_state(runtime_path, state)
        if topology["project"].get("stop_after_build", True):
            try:
                stopped, always_running = stop_nodes(client, project_id, nodes)
            except Exception as stop_error:
                if failure is not None:
                    raise TopologyError(f"配置失败: {failure}。关闭节点也失败: {stop_error}") from failure
                raise
            state["nodes_stopped"] = True
            state["stopped_at"] = datetime.now(timezone.utc).isoformat()
            state["stopped_nodes"] = stopped
            state["always_running_nodes"] = always_running
            _write_state(runtime_path, state)

    if failure is not None:
        raise failure
    return state


