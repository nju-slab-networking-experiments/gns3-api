"""Use the controller and projects of the default GNS3 Desktop 2.2 profile."""

import configparser
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

import requests

from .vm_bootstrap import VMError, VM_NAME, controller_session, ensure_vm, tool_path

# Desktop can spend up to two 180-attempt loops finding a VirtualBox guest IP.
VM_READY_TIMEOUT = 480


def settings():
    ini = Path(os.environ["APPDATA"]) / "GNS3/2.2/gns3_server.ini"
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
    if server.get("protocol", "http") != "http" or server.getboolean("auth", False):
        raise VMError("Desktop 控制器启用了认证或 HTTPS，请通过 --server 显式指定连接")
    return f"http://{host}:{server.getint('port', 3080)}/v2", server


def executable(config):
    path = Path(config.get("path", ""))
    if not path.is_file():
        path = tool_path("gns3server.exe", r"SOFTWARE\GNS3", "InstallDir", "GNS3")
    if path.name.lower() != "gns3server.exe" or not path.with_name("gns3.exe").is_file():
        raise VMError("请先安装 GNS3 Desktop 2.2 并检查本地服务器路径")
    return path


def prepare_registered_vm(hypervisor, ova):
    """Refresh the managed VM before Desktop starts its own VM discovery."""
    profile = Path(os.environ["APPDATA"]) / "GNS3/2.2/gns3_controller.ini"
    if not profile.is_file():
        return
    current = json.loads(profile.read_text(encoding="utf-8-sig")).get("gns3vm", {})
    engine = current.get("engine")
    if not current.get("enable") or current.get("vmname") != VM_NAME or engine not in ("vmware", "virtualbox"):
        return
    if hypervisor and engine != hypervisor:
        raise VMError("Desktop 已关联其他虚拟化平台，保留已有设置，请去掉 --hypervisor")
    record = Path(os.environ["LOCALAPPDATA"]) / "GNS3Course/vms" / f"{engine}.json"
    if record.is_file():
        ensure_vm(engine, ova)


def api(session, server, path, method="GET", **kwargs):
    response = session.request(method, server + path, timeout=kwargs.pop("timeout", 10),
                               allow_redirects=False, **kwargs)
    if not 200 <= response.status_code < 300:
        raise VMError(f"Desktop {path} HTTP {response.status_code}: {response.text[:350]}")
    return response.json() if response.content else None


def wait_vm(session, server, timeout):
    deadline = time.monotonic() + timeout
    while True:
        computes = api(session, server, "/computes")
        vm = next((row for row in computes if row["compute_id"] == "vm"), None)
        if vm and vm.get("connected"):
            return vm
        if time.monotonic() >= deadline:
            raise VMError(f"Desktop 的 vm 未连接，请检查 GNS3 VM 设置。{(vm or {}).get('last_error') or ''}")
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
        wait_vm(session, server, VM_READY_TIMEOUT)
        return

    if current.get("vmname") and current["vmname"] != VM_NAME:
        raise VMError("Desktop 保留了未启用的 VM，请在首选项中确认并启用，已保留原设置")
    engine, address = ensure_vm(hypervisor, ova)
    vms = api(session, server, f"/gns3vm/engines/{engine}/vms", timeout=45)
    if sum(v["vmname"] == VM_NAME for v in vms) != 1:
        raise VMError(f"Desktop 未唯一识别 {VM_NAME}，请在 {engine} 中登记该 VM 后重试")
    if api(session, server, "/gns3vm") != current:
        raise VMError("准备期间 Desktop 的 VM 设置发生变化，请重新运行")
    updated = dict(current, enable=True, engine=engine, vmname=VM_NAME, port=80,
                   headless=True, allocate_vcpus_ram=False)
    try:
        print(f"[Desktop] 等待 {engine} 计算节点 vm 连接…", flush=True)
        api(session, server, "/gns3vm", "PUT", json=updated, timeout=VM_READY_TIMEOUT)
        vm = wait_vm(session, server, 90)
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
def controller(needs_vm, hypervisor, ova, project_name):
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
                if needs_vm:
                    prepare_registered_vm(hypervisor, ova)
                print(f"[Desktop] 启动本地控制器 {server}", flush=True)
                process = subprocess.Popen([binary, "--local", "--pid", pidfile],
                                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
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
            if needs_vm:
                connect_vm(session, server, hypervisor, ova)
            yield server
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


def open_project(path):
    # Avoid spawning a second GUI that could take over another session.
    tasklist = Path(os.environ["SystemRoot"]) / "System32/tasklist.exe"
    result = subprocess.run([tasklist, "/FI", "IMAGENAME eq gns3.exe", "/FO", "CSV", "/NH"],
                            capture_output=True, timeout=10)
    if result.returncode or b'"gns3.exe"' in result.stdout.lower():
        print("[Desktop] 请在已有 Desktop 窗口中打开上述工程文件")
        return
    subprocess.Popen([executable(settings()[1]).with_name("gns3.exe"), path],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
