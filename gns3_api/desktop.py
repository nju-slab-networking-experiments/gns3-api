"""Use the controller and projects of the default GNS3 Desktop 2.2 profile."""

import configparser
from contextlib import contextmanager
import json
import os
import platform
from pathlib import Path
import secrets
import shutil
import sys
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

import requests

from .vm_bootstrap import VMError, VM_NAME, controller_session, ensure_vm, tool_path, course_home

# Desktop can spend up to two 180-attempt loops finding a VirtualBox guest IP.
VM_READY_TIMEOUT = 480


def config_name(kind):
    suffix = "conf" if sys.platform == "linux" else "ini"
    return f"gns3_{kind}.{suffix}"


def profile_dir():
    if sys.platform == "linux":
        return Path.home() / ".config/GNS3/2.2"
    return Path(os.environ["APPDATA"]) / "GNS3/2.2"


def create_setting(filename, content):
    """Publish a complete, new profile file only. Never replace Desktop's files."""
    path = profile_dir() / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as staging:
        tmp = Path(staging) / filename
        tmp.write_text(content, encoding="utf-8")
        if os.name == "posix":
            tmp.chmod(0o600)
        try:
            if os.name == "nt":
                tmp.rename(path)  # On Windows this fails if the destination exists.
            else:
                os.link(tmp, path)
        except FileExistsError:
            return False
    return True


def fresh_gui():
    root = profile_dir()
    # Leave migration and machine-wide settings to GNS3.
    locations = [root, root.parent, Path.cwd()]
    if sys.platform == "linux":
        locations.append(Path("/etc/xdg/GNS3"))
    for key in ("PROGRAMDATA", "COMMON_APPDATA"):
        if os.environ.get(key):
            locations.append(Path(os.environ[key]) / "GNS3")
    return not any((folder / config_name("gui")).exists() for folder in locations)


def initialize_server(binary):
    root = profile_dir()
    if (root / config_name("server")).exists() or not fresh_gui():
        return
    if (root.parent / config_name("server")).exists():
        raise VMError("发现旧版服务器配置，请先启动 Desktop 完成配置迁移")
    # Match Desktop's local authenticated server. Keep the password out of URLs and build state.
    content = (f"[Server]\npath = {binary}\nhost = 127.0.0.1\nport = 3080\n"
               f"protocol = http\nauto_start = True\nauth = True\nuser = admin\n"
               f"password = {secrets.token_hex(24)}\n")
    if not create_setting(config_name("server"), content):
        raise VMError("Desktop 配置已发生变化，请重新运行")
    return True


def _initial_gui(version, now):
    # Avoid a modal update prompt racing the initial project load. Keep the
    # normal weekly check enabled and leave existing preferences untouched.
    gui = {"type": "settings", "version": version,
           "MainWindow": {"hide_setup_wizard": True, "last_check_for_update": now}}
    return json.dumps(gui, indent=4)


def initialize_gui(version):
    if not fresh_gui() or not (profile_dir() / config_name("server")).is_file():
        return
    if create_setting(config_name("gui"), _initial_gui(version, int(time.time()))):
        print("[Desktop] 已完成首次配置，可直接打开实验工程")


def _defer_first_update():
    """A student may first open Desktop weeks after the initial build."""
    root = profile_dir()
    path = root / config_name("gui")
    if not path.is_file() or (root / "gns3_gui.log").exists() or path.is_symlink():
        return
    try:
        original = path.read_text(encoding="utf-8")
        data = json.loads(original)
        version = data["version"]
        previous = data["MainWindow"].get("last_check_for_update")
    except (ValueError, TypeError, KeyError, AttributeError):
        return
    # Only our exact, unused seed (including the pre-fix form) is eligible.
    legacy = json.dumps({"type": "settings", "version": version,
                         "MainWindow": {"hide_setup_wizard": True}}, indent=4)
    now = int(time.time())
    if original != legacy and (not isinstance(previous, int) or now - previous < 604800
                               or original != _initial_gui(version, previous)):
        return
    with tempfile.TemporaryDirectory(dir=root) as staging:
        tmp = Path(staging) / path.name
        tmp.write_text(_initial_gui(version, now), encoding="utf-8")
        if not (root / "gns3_gui.log").exists() and path.read_text(encoding="utf-8") == original:
            tmp.replace(path)


def settings():
    ini = profile_dir() / config_name("server")
    config = configparser.ConfigParser(interpolation=None)
    try:
        config.read(ini, encoding="utf-8-sig")
    except configparser.Error as exc:
        raise VMError(f"无法读取 {ini}: {exc}") from exc
    server = config["Server"] if config.has_section("Server") else config["DEFAULT"]
    host = server.get("host", "127.0.0.1").lower()
    if host not in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
        raise VMError("Desktop 使用非本机控制器，请通过 --server 显式指定地址")
    host = "[::1]" if host == "::1" else "127.0.0.1"
    if server.get("protocol", "http") != "http":
        raise VMError("Desktop 控制器启用了 HTTPS，请通过 --server 显式指定连接")
    if server.getboolean("auth", False) and not (server.get("user") and server.get("password")):
        raise VMError("Desktop 控制器认证配置不完整，请先在 Desktop 检查本地服务器设置")
    return f"http://{host}:{server.getint('port', 3080)}/v2", server


def local_auth(server):
    """Only send Desktop credentials to the configured loopback API."""
    if not (profile_dir() / config_name("server")).is_file():
        return None
    try:
        endpoint, config = settings()
    except VMError:
        return None  # Explicit --server may be independent of the Desktop settings.
    if server.rstrip("/") in (endpoint, endpoint.replace("127.0.0.1", "localhost")):
        if config.getboolean("auth", False):
            return config["user"], config["password"]
    return None


def executable(config):
    if sys.platform == "linux":
        binary = shutil.which(config.get("path") or "gns3server")
        if not binary:
            raise VMError("找不到 gns3server，请安装 GNS3 2.2 或通过 --server 指定已运行的控制器")
        return Path(binary)
    path = Path(config.get("path", ""))
    if not path.is_file():
        path = tool_path("gns3server.exe", r"SOFTWARE\GNS3", "InstallDir", "GNS3")
    if path.name.lower() != "gns3server.exe" or not path.with_name("gns3.exe").is_file():
        raise VMError("请先安装 GNS3 Desktop 2.2 并检查本地服务器路径")
    return path


def server_environment(binary):
    # Match the Windows Desktop launcher's bundled tool search path, for this child only.
    if sys.platform == "linux":
        return os.environ.copy()
    tools = [binary.parent / name for name in ("", "dynamips", "ubridge", "vpcs", "traceng")]
    env = os.environ.copy()
    env["PATH"] = os.pathsep.join([str(path) for path in tools if path.is_dir()] + [env.get("PATH", "")])
    return env


def prepare_registered_vm(hypervisor, ova, *, before_gui=False):
    """Refresh the managed VM before Desktop starts its own VM discovery."""
    profile = profile_dir() / config_name("controller")
    if not profile.is_file():
        return
    current = json.loads(profile.read_text(encoding="utf-8-sig")).get("gns3vm", {})
    engine = current.get("engine")
    if not current.get("enable") or current.get("vmname") != VM_NAME or engine not in ("vmware", "virtualbox"):
        return
    if hypervisor and engine != hypervisor:
        raise VMError("Desktop 已关联其他虚拟化平台，保留已有设置，请去掉 --hypervisor")
    record = course_home() / "vms" / f"{engine}.json"
    if record.is_file():
        if before_gui:
            # Desktop 2.2 turns nested virtualization back on for a powered-off
            # VirtualBox VM. Start our own fallback VM first to preserve TCG.
            if engine != "virtualbox":
                return
            from .virtualbox import VirtualBox
            driver = VirtualBox(record.parent / engine)
            driver.verify(json.loads(record.read_text(encoding="utf-8"))["id"])
            if driver.running() or not driver.needs_software_start():
                return
        ensure_vm(engine, ova)


def api(session, server, path, method="GET", **kwargs):
    response = session.request(method, server + path, timeout=kwargs.pop("timeout", 10),
                               allow_redirects=False, **kwargs)
    if not 200 <= response.status_code < 300:
        raise VMError(f"Desktop {path} HTTP {response.status_code}: {response.text[:350]}")
    return response.json() if response.content else None


def wait_compute(session, server, timeout, compute_id="vm"):
    deadline = time.monotonic() + timeout
    while True:
        computes = api(session, server, "/computes")
        compute = next((row for row in computes if row["compute_id"] == compute_id), None)
        if compute and compute.get("connected"):
            return compute
        if time.monotonic() >= deadline:
            detail = (compute or {}).get("last_error") or ""
            raise VMError(f"Desktop 计算节点 {compute_id} 未连接，请检查服务器设置。{detail}")
        time.sleep(2)


def connect_vm(session, server, hypervisor, ova):
    current = api(session, server, "/gns3vm")
    if current["enable"] and current.get("vmname"):
        if hypervisor and current["engine"] != hypervisor:
            raise VMError("Desktop 已关联其他虚拟化平台，保留已有设置，请去掉 --hypervisor")
        computes = api(session, server, "/computes")
        vm = next((c for c in computes if c["compute_id"] == "vm"), None)
        if vm and vm["connected"]:
            return
        if not vm or vm.get("last_error"):
            # GNS3 retries a stopped VM when the same settings are submitted.
            api(session, server, "/gns3vm", "PUT", json=current, timeout=VM_READY_TIMEOUT)
        wait_compute(session, server, VM_READY_TIMEOUT)
        return

    if sys.platform == "linux" and not hypervisor and not ova:
        if platform.machine().lower() not in ("x86_64", "amd64"):
            raise VMError("课程镜像需要 x86-64 计算节点，请通过 --server 指定兼容控制器")
        print("[Ubuntu] 使用本机 local 计算节点")
        return "local"
    if current.get("vmname") and current["vmname"] != VM_NAME:
        raise VMError("Desktop 保留了未启用的 VM，请在首选项中确认并启用，已保留原设置")
    engine, address = ensure_vm(hypervisor, ova)
    def discover():
        return api(session, server, f"/gns3vm/engines/{engine}/vms", timeout=45)

    count = sum(v["vmname"] == VM_NAME for v in discover())
    if engine == "vmware" and sys.platform == "win32":
        from .vmware import check_inventory, register_vm
        folder = course_home() / "vms/vmware"
        check_inventory(folder / f"{VM_NAME}.vmx")
        if not count:
            count = register_vm(folder, discover)
    if count != 1:
        raise VMError(f"Desktop 在 {engine} 中找到 {count} 个 {VM_NAME}，请核对登记名称和路径")
    if api(session, server, "/gns3vm") != current:
        raise VMError("准备期间 Desktop 的 VM 设置发生变化，请重新运行")
    updated = dict(current, enable=True, engine=engine, vmname=VM_NAME, port=80,
                   headless=True, allocate_vcpus_ram=False)
    try:
        print(f"[Desktop] 等待 {engine} 计算节点 vm 连接…", flush=True)
        api(session, server, "/gns3vm", "PUT", json=updated, timeout=VM_READY_TIMEOUT)
        vm = wait_compute(session, server, 90)
        if vm["host"] != urlsplit(address).hostname:
            raise VMError("Desktop 连接的 VM 地址与课程 VM 不一致")
    except (VMError, requests.RequestException):
        if api(session, server, "/gns3vm") == updated:
            # A fresh profile returns null, but 2.2 only accepts strings on PUT.
            restore = dict(current, vmname=current.get("vmname") or "")
            api(session, server, "/gns3vm", "PUT", json=restore, timeout=120)
        raise
    print(f"[Desktop] 已关联 {engine} 虚拟机 {VM_NAME}")


@contextmanager
def controller(needs_vm, hypervisor, ova, project_name, *, topology=None):
    server, config = settings()
    process = None
    with controller_session(server) as session, tempfile.TemporaryDirectory() as folder:
        pidfile = Path(folder) / "server.pid"
        try:
            try:
                version = api(session, server, "/version", timeout=5)
            except requests.ConnectionError as exc:
                if not any(code in str(exc) for code in ("10061", "actively refused", "Connection refused")):
                    raise
                if not config.getboolean("auto_start", True):
                    raise VMError("Desktop 禁用了本地自动启动，请先启动指定的控制器") from exc
                binary = executable(config)
                if initialize_server(binary):
                    _, config = settings()
                    session.auth = (config["user"], config["password"])
                if needs_vm:
                    prepare_registered_vm(hypervisor, ova)
                print(f"[Desktop] 启动本地控制器 {server}", flush=True)
                process = subprocess.Popen([binary, "--local", "--pid", pidfile],
                                           env=server_environment(binary),
                                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                deadline = time.monotonic() + 180
                while True:
                    if process.poll() is not None or time.monotonic() >= deadline:
                        raise VMError("Desktop 控制器未启动成功，请检查 GNS3 本地服务器设置")
                    time.sleep(1)
                    try:
                        version = api(session, server, "/version", timeout=5)
                        break
                    except (requests.ConnectionError, requests.Timeout):
                        continue
            if not version.get("version", "").startswith("2.2.") or not version.get("local"):
                raise VMError("自动接入需要 GNS3 Desktop 2.2")
            # /version can respond before the controller has connected to its own compute.
            wait_compute(session, server, 60, "local")
            if needs_vm:
                target = connect_vm(session, server, hypervisor, ova)
                if target == "local" and topology is not None and "archive_images" not in topology:
                    for spec in [*topology["templates"].values(), *topology["nodes"]]:
                        if spec.get("compute_id") == "vm":
                            spec["compute_id"] = "local"
            yield server
            # The caller has verified the .gns3 file and its project ID.
            if project_name is not None:
                initialize_gui(version["version"])
        except requests.RequestException as exc:
            raise VMError(f"Desktop 控制器连接失败: {exc}") from exc
        finally:
            if process and process.poll() is None:
                if pidfile.is_file() and pidfile.read_text().strip() == str(process.pid):
                    try:
                        projects = api(session, server, "/projects")
                        if any(p["status"] == "opened" and p["name"] != project_name for p in projects):
                            print("[Desktop] 有其他工程打开，保留本地服务")
                        elif process.poll() is None:
                            api(session, server, "/shutdown", "POST", timeout=90)
                            process.wait(timeout=90)
                    except (VMError, requests.RequestException, subprocess.TimeoutExpired) as exc:
                        print(f"[WARN] 请检查本地 GNS3 服务退出状态: {exc}")


def project_file(project):
    path = Path(project["path"]) / project["filename"]
    if not path.is_file() or path.suffix.lower() != ".gns3":
        raise VMError(f"找不到 Desktop 工程文件: {path}")
    if json.loads(path.read_text(encoding="utf-8-sig")).get("project_id") != project["project_id"]:
        raise VMError(f"Desktop 工程 ID 不匹配: {path}")
    return path


def open_project(path, *, needs_vm=False):
    # Avoid spawning a second GUI that could take over another session.
    if sys.platform == "linux":
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            raise VMError("当前终端没有图形会话")
        gui = shutil.which("gns3")
        if not gui:
            raise VMError("找不到 gns3，请安装 GNS3 Desktop")
        pid_file = profile_dir() / "gns3_gui.pid"
        running = False
        if pid_file.is_file():
            pid = pid_file.read_text().strip()
            cmdline = Path("/proc") / pid / "cmdline"
            if pid.isdecimal() and cmdline.is_file():
                running = any(arg.endswith(b"/gns3") or arg == b"gns3"
                              for arg in cmdline.read_bytes().split(bytes(1)))
    else:
        gui = executable(settings()[1]).with_name("gns3.exe")
        tasklist = Path(os.environ["SystemRoot"]) / "System32/tasklist.exe"
        result = subprocess.run([tasklist, "/FI", "IMAGENAME eq gns3.exe", "/FO", "CSV", "/NH"],
                                capture_output=True, timeout=10)
        running = result.returncode or b'"gns3.exe"' in result.stdout.lower()
    if running:
        print("[Desktop] 请在已有 Desktop 窗口中打开上述工程文件")
        return
    if needs_vm:
        prepare_registered_vm(None, None, before_gui=True)
    _defer_first_update()
    subprocess.Popen([gui, path], start_new_session=sys.platform == "linux",
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
