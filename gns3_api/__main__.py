"""Unified GNS3 command-line entry point."""

import argparse
import json
import sys
from pathlib import Path

from .topology_build import (
    DEFAULT_GNS3_SERVER,
    DEFAULT_RESOURCE_URL,
    GNS3APIError,
    GNS3Client,
    build_topology,
    configure_existing,
    load_topology,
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
    if not value.is_absolute() and len(value.parts) == 1 and not value.is_dir():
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


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m gns3_api", description="管理 GNS3 网络实验")
    groups = parser.add_subparsers(dest="group", required=True)

    topology = groups.add_parser("topology", help="校验、构建或配置拓扑")
    topology_commands = topology.add_subparsers(dest="action", required=True)
    for action, help_text in (
        ("validate", "离线校验工程包或拓扑定义"),
        ("build", "导入工程包或按拓扑定义创建工程"),
        ("configure", "使用 topology.json 重新配置已有工程"),
    ):
        command = topology_commands.add_parser(action, help=help_text)
        source_help = "实验目录名或 topology.json 路径"
        if action != "configure":
            source_help = "工程包名、.gns3project 路径、" + source_help
        command.add_argument("topology", type=Path, help=source_help)
        if action != "validate":
            command.add_argument("--state", type=Path, help="覆盖 build_state.json 路径")
        if action == "build":
            _add_server(command)
            command.add_argument("--no-config", action="store_true", help="跳过外部设备配置，保留工程包内置配置")
            command.add_argument("--resource-url", default=DEFAULT_RESOURCE_URL, help="课程镜像 HTTP(S) 根地址")
            command.add_argument("--cache-dir", type=Path, help="本地课程镜像缓存目录")
            command.add_argument("--ssh", help="加载 Docker 镜像所用的 SSH 地址或别名")
            command.add_argument("--ssh-config", type=Path, help="可选 OpenSSH 配置文件")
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


def _confirm_replace(name: str) -> bool:
    print(f'项目“{name}”已存在。重新生成会删除原项目及其配置。')
    while True:
        try:
            answer = input("是否重新生成项目？[yes/no] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return False
        if answer in ("yes", "y"):
            return True
        if answer in ("no", "n"):
            return False
        print("请输入 yes 或 y 确认，输入 no 或 n 取消。")


def _run_topology(args: argparse.Namespace) -> None:
    topology = _topology_path(args.topology)
    if args.action == "validate":
        path, _ = load_topology(topology)
        print(f"[OK] 拓扑定义校验通过: {path}")
    elif args.action == "build":
        build_topology(
            topology, server=args.server, state_path=args.state,
            apply_config=not args.no_config,
            resource_url=args.resource_url, cache_dir=args.cache_dir,
            ssh=args.ssh, ssh_config=args.ssh_config,
            confirm_replace=_confirm_replace,
        )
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
        if args.group == "topology":
            _run_topology(args)
        else:
            _run_server_command(args)
    except (GNS3APIError, RouterConfigError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
