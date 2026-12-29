"""Unified GNS3 command-line entry point."""

import argparse
import json
import sys
import subprocess
from pathlib import Path

from .topology_build import (
    DEFAULT_GNS3_SERVER,
    DEFAULT_RESOURCE_URL,
    GNS3APIError,
    GNS3Client,
    build_topology,
    configure_existing,
    load_topology,
    prepare_images,
)
from .utils import RouterConfigError


TOPOLOGIES_DIR = Path(__file__).resolve().parents[1] / "topologies"
PROJECTS_DIR = TOPOLOGIES_DIR.parent / "gns3project"


def _topology_path(value: Path) -> Path:
    if value.suffix.lower() == ".gns3project":
        if len(value.parts) == 1 and not value.is_file():
            return PROJECTS_DIR / value
        return value
    if value.suffix.lower() == ".json":
        return value
    # A prior portable import can leave a same-named directory containing only build_state.json.
    if not value.is_absolute() and len(value.parts) == 1 and not (value / "topology.json").is_file():
        archive = PROJECTS_DIR / f"{value}.gns3project"
        if archive.is_file():
            return archive
        legacy = TOPOLOGIES_DIR / value / "topology.json"
        if not legacy.is_file():
            raise ValueError(f"未找到工程包 {archive} 或拓扑文件 {legacy}")
        return legacy
    return value / "topology.json"


def _add_server(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--server", default=DEFAULT_GNS3_SERVER, help="包含 /v2 的 GNS3 API 地址"
    )


def _add_listing(parser: argparse.ArgumentParser) -> None:
    _add_server(parser)
    parser.add_argument("--output", type=Path, help="将 JSON 写入文件，省略时输出到终端")


def _vm_options(command):
    command.add_argument("--hypervisor", choices=("vmware", "virtualbox"), help="使用指定平台的课程 VM")
    command.add_argument("--ova", type=Path, help="指定本地课程版 OVA；省略时新建 VM 会按需下载")
    command.add_argument("--resource-url", default=DEFAULT_RESOURCE_URL, help="课程镜像 HTTP(S) 根地址")
    command.add_argument("--cache-dir", type=Path, help="本地课程镜像缓存目录")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m gns3_api", description="管理 GNS3 网络实验")
    groups = parser.add_subparsers(dest="group", required=True)

    topology = groups.add_parser("topology", help="校验、构建或配置拓扑")
    topology_commands = topology.add_subparsers(dest="action", required=True)
    for action, help_text in (
        ("images", "只准备镜像，不创建或修改实验工程"),
        ("validate", "离线校验拓扑和配置文件"),
        ("build", "打开已有工程，缺少时创建并配置"),
        ("configure", "重新配置已有工程"),
    ):
        command = topology_commands.add_parser(action, help=help_text)
        command.add_argument("topology", type=Path, help="实验目录名、.gns3project 或 topology.json 路径")
        if action in ("build", "configure"):
            command.add_argument("--state", type=Path, help="覆盖 build_state.json 路径")
        if action in ("build", "images"):
            _add_server(command)
            command.set_defaults(server=None)
            _vm_options(command)
        if action == "build":
            command.add_argument("--no-config", action="store_true", help="跳过外部配置，保留包内配置")
            command.add_argument("--open-desktop", action="store_true", help="构建后用本机 Desktop 打开工程")
            command.add_argument("--no-browser", action="store_true", help=argparse.SUPPRESS)
        if action in ("build", "images"):
            command.add_argument("--ssh", help="加载 Docker 镜像所用的 SSH 地址或别名")
            command.add_argument("--ssh-config", type=Path, help="可选 OpenSSH 配置文件")
    vm = groups.add_parser("vm", help="单独准备 GNS3 VM")
    vm_actions = vm.add_subparsers(dest="action", required=True)
    _vm_options(vm_actions.add_parser("prepare", help="创建或复用 VM 并关联本机 Desktop"))
    project = groups.add_parser("project", help="列出、停止或删除 GNS3 工程")
    project_commands = project.add_subparsers(dest="action", required=True)
    _add_listing(project_commands.add_parser("list", help="列出工程或导出 JSON"))
    for action, help_text in (("stop", "停止工程"), ("delete", "停止并删除工程")):
        command = project_commands.add_parser(action, help=help_text)
        command.add_argument("project_id", help="GNS3 工程 ID")
        _add_server(command)
        if action == "delete":
            command.add_argument("--force", action="store_true", help="请求 GNS3 强制删除")

    template = groups.add_parser("template", help="查询 GNS3 模板")
    template_commands = template.add_subparsers(dest="action", required=True)
    _add_listing(template_commands.add_parser("list", help="列出模板或导出 JSON"))

    return parser


def _run_topology(args: argparse.Namespace) -> None:
    topology = _topology_path(args.topology)
    if args.action == "validate":
        path, _ = load_topology(topology)
        print(f"[OK] 拓扑定义校验通过: {path}")
    elif args.action == "images":
        prepare_images(topology, server=args.server, hypervisor=args.hypervisor, ova=args.ova,
                       resource_url=args.resource_url, cache_dir=args.cache_dir,
                       ssh=args.ssh, ssh_config=args.ssh_config)
        print("[OK] 实验镜像已就绪")
    elif args.action == "build":
        if args.open_desktop and (args.server or sys.platform not in ("win32", "linux")):
            raise ValueError("--open-desktop 仅支持 Windows 或 Ubuntu 默认 Desktop 控制器")
        state = build_topology(
            topology, server=args.server, state_path=args.state,
            apply_config=not args.no_config,
            resource_url=args.resource_url, cache_dir=args.cache_dir,
            hypervisor=args.hypervisor, ova=args.ova,
            ssh=args.ssh, ssh_config=args.ssh_config,
        )
        if "desktop_file" in state:
            print(f"[Desktop] 工程文件: {state['desktop_file']}")
            if args.open_desktop:
                from .desktop import open_project
                try:
                    needs_vm = any(node.get("compute_id") == "vm" for node in state["nodes"].values())
                    open_project(state["desktop_file"], needs_vm=needs_vm)
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    print(f"[WARN] 请手动打开上述工程文件: {exc}")
    else:
        configure_existing(topology, state_path=args.state)


def _run_server_command(args: argparse.Namespace) -> None:
    client = GNS3Client(args.server)
    if args.action == "list":
        items = client.list_projects() if args.group == "project" else client.list_templates()
        data = json.dumps(items, ensure_ascii=False, indent=2)
        if args.output is None:
            print(data)
        else:
            args.output.write_text(data + "\n", encoding="utf-8")
            print(f"[OK] 已导出 {len(items)} 条记录：{args.output}")
    elif args.action == "stop":
        client.stop_project(args.project_id)
        print(f"[OK] 已停止工程：{args.project_id}")
    elif args.action == "delete":
        client.remove_project(args.project_id, force=args.force)
        print(f"[OK] 已删除工程：{args.project_id}")


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = _build_parser().parse_args(argv)
    try:
        if args.group == "vm":
            from .desktop import controller
            from .vm_bootstrap import CourseOVA
            if sys.platform not in ("win32", "linux"):
                raise ValueError("本地 VM 准备仅支持 Windows 和 Linux")
            with controller(True, args.hypervisor, args.ova or CourseOVA(args.resource_url, args.cache_dir), None):
                print("[OK] GNS3 VM 已关联并验证连接")
        elif args.group == "topology":
            _run_topology(args)
        else:
            _run_server_command(args)
    except (GNS3APIError, RouterConfigError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
