"""Entry point for the offline distribution, run by start.ps1 or start.sh."""

import os
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parent


def launch():
    runtime = ROOT / "runtime"
    if sys.version_info[:2] != (3, 13) or not Path(sys.executable).resolve().is_relative_to(runtime):
        raise SystemExit("请使用完整课程包中的 start.ps1 或 start.sh 启动。")
    sys.path[:0] = [str(runtime / "packages"), str(ROOT)]
    # Local QA copies can opt into a sibling profile. Never shipped in releases.
    if os.name == "nt" and (ROOT / ".isolated-profile").is_file():
        profile = ROOT.parent / "profile"
        if not (profile / "Roaming/GNS3/2.2/gns3_server.ini").is_file():
            raise SystemExit("隔离配置不存在，已停止，避免误用默认配置。")
        os.environ["APPDATA"] = str(profile / "Roaming")
        os.environ["LOCALAPPDATA"] = str(profile / "Local")
    from gns3_api.__main__ import main

    # The CLI only reads this when a build needs to load Docker images.
    data = os.environ.get("LOCALAPPDATA") if os.name == "nt" else os.environ.get("XDG_DATA_HOME")
    base = Path(data) if data else Path.home() / ".local" / "share"
    os.environ["GNS3_COURSE_SSH_DIR"] = str(base / "GNS3Course" / "ssh")
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print("用法: start.ps1 或 start.sh <实验目录名或拓扑路径> [构建选项]")
        return main(["topology", "build", "--help"])
    if args[0] not in ("project", "template", "topology", "vm"):
        args = ["topology", "build", *args]
    return main(args)


if __name__ == "__main__":
    raise SystemExit(launch())
