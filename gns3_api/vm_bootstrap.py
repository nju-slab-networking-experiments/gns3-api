"""Local, unprivileged desktop bootstrap for the course GNS3 appliance."""

from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
import hashlib
from ipaddress import IPv4Address, ip_address
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import time
from urllib.parse import urlsplit

import requests


DEFAULT_SERVER = "http://127.0.0.1:3080/v2"
DEFAULT_RESOURCE_URL = "http://172.29.7.84:11909"
OVA_RESOURCE = "GNS3VM/GNS3 VM.ova"
OVA_SHA256 = "1f20ec18db9287ce88e5923fba3d939fd5ee302c58053623671cbe1eff6f2b0c"
VM_NAME = "NJU-Network-Lab"
NESTED_ERROR = re.compile(
    r"virtualized (?:intel VT-x/EPT|AMD-V/RVI) is not supported|"
    r"nested (?:hardware )?virtualization is not supported|VERR_NEM_NOT_AVAILABLE_FOR_NESTED|"
    r"cannot enable nested VT-x/AMD-V without nested-paging|"
    r"nested (?:VT-x|AMD-V|HW virtualization).{0,80}(?:not supported|unavailable)|"
    r"不支持虚拟化的 (?:Intel VT-x/EPT|AMD-V/RVI)|不支持嵌套虚拟化", re.I
)


class VMError(ValueError):
    """A local setup error that must be reported to the operator."""


class PlatformUnavailable(VMError):
    """The selected backend cannot host a new VM. Trying another is safe."""


def controller_session(server, *, desktop_auth=True):
    """Keep local controller calls off HTTP proxies without changing the user's environment."""
    session = requests.Session()
    host = urlsplit(server).hostname or ""
    try:
        local = ip_address(host).is_private
    except ValueError:
        local = host == "localhost"
    if local:
        session.trust_env = False
    if (desktop_auth and sys.platform in ("win32", "linux") and host in ("127.0.0.1", "localhost", "::1")
            and urlsplit(server).path.rstrip("/") == "/v2" and (sys.platform == "linux" or os.environ.get("APPDATA"))):
        from .desktop import local_auth
        session.auth = local_auth(server)
    return session


def tool_path(exe, registry, value, folder):
    import winreg

    found = shutil.which(exe)
    if found:
        return Path(found)
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, registry, 0, winreg.KEY_READ | view) as key:
                candidate = Path(winreg.QueryValueEx(key, value)[0]) / exe
            if candidate.is_file():
                return candidate
        except FileNotFoundError:
            continue
    for env in ("ProgramFiles", "ProgramFiles(x86)"):
        if os.environ.get(env):
            candidate = Path(os.environ[env]) / folder / exe
            if candidate.is_file():
                return candidate
    raise PlatformUnavailable(f"找不到 {exe}，请检查虚拟化软件的安装和 PATH")


def run(*args, timeout=30):
    try:
        process = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise VMError(f"{Path(args[0]).name} 执行超时，请检查虚拟机状态后重试") from exc

    def decoded(data):
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return data.decode(errors="replace") if sys.platform != "win32" else data.decode("mbcs", errors="replace")

    if process.returncode:
        detail = "\n".join(filter(None, (decoded(process.stderr), decoded(process.stdout)))).strip()
        if re.search(r"access is denied|permission denied|requires elevation|拒绝访问|需要提升", detail, re.I):
            raise VMError(f"{Path(args[0]).name} 权限不足，请联系管理员检查安装和驱动。{detail[-500:]}")
        if re.search(r"disabled in the BIOS|VERR_(?:VMX|SVM)_DISABLED|BIOS.*禁用", detail, re.I):
            raise VMError(f"请检查 BIOS/UEFI 中的硬件虚拟化设置。{detail[-500:]}")
        raise VMError(f"{Path(args[0]).name} 执行失败 ({process.returncode}): {detail[-1500:]}")
    return decoded(process.stdout).replace("\r\n", "\n")


def verify_ova(path):
    if not path.is_file():
        raise VMError(f"请用 --ova 指定本地课程 GNS3 VM.ova，当前找不到 {path}")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != OVA_SHA256:
        raise VMError(f"OVA SHA-256 与课程 2.2.54 版本不一致: {path}")


@dataclass(frozen=True)
class CourseOVA:
    """Deferred until the selected backend actually needs an import."""
    resource_url: str = DEFAULT_RESOURCE_URL
    cache_dir: Path | None = None

    def resolve(self, home):
        from .course_resources import cached_resource

        local = home / "GNS3 VM.ova"
        if local.exists():
            verify_ova(local)
            return local
        try:
            path, _ = cached_resource(self.cache_dir or home / "cache", self.resource_url,
                                      OVA_RESOURCE, "ova", OVA_SHA256)
            return path
        except (ValueError, OSError) as exc:
            raise VMError(f"无法获取课程 OVA，请检查校园网连接或通过 --ova 指定本地文件。{exc}") from exc


def course_home():
    if sys.platform == "linux":
        return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "GNS3Course"
    return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "GNS3Course"


def vm_resources():
    if sys.platform == "linux":
        mem = {line.split(":")[0]: int(line.split()[1]) for line in Path("/proc/meminfo").read_text().splitlines()
               if line.startswith(("MemTotal:", "MemAvailable:"))}
        ram = min(6144, mem["MemTotal"] // 2048, mem["MemAvailable"] // 1024 - 1024)
        if ram < 3072:
            raise VMError("可用内存不足，无法创建课程 VM")
        return max(1, min(4, (os.cpu_count() or 2) // 2)), ram // 512 * 512

    class MemoryStatus(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                    ("total", ctypes.c_uint64), ("available", ctypes.c_uint64),
                    ("other", ctypes.c_uint64 * 5)]

    memory = MemoryStatus()
    memory.length = ctypes.sizeof(memory)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory)):
        raise VMError("无法读取 Windows 可用内存")
    available = memory.available // (1024 * 1024)
    ram = min(6144, memory.total // (2 * 1024 * 1024), available - 1024)
    if ram < 3072:
        raise VMError("可用物理内存不足，请先释放内存再创建课程 VM")
    return max(1, min(4, (os.cpu_count() or 2) // 2)), ram // 512 * 512


def start_vm(driver):
    if driver.running():
        return
    try:
        driver.set_nested(True)
        driver.start()
    except VMError as error:
        if not NESTED_ERROR.search(str(error)) or driver.running():
            raise
        print(f"[VM] 嵌套虚拟化不可用，关闭该 VM 的嵌套选项后重试一次。{error}", flush=True)
        try:
            driver.set_nested(False)
            driver.start()
        except VMError as retry:
            if NESTED_ERROR.search(str(retry)) and not driver.running():
                raise PlatformUnavailable(str(retry)) from retry
            raise


def wait_ready(driver, timeout=180):
    deadline = time.monotonic() + timeout
    detail = "等待 Host-only DHCP 地址"
    with requests.Session() as session:
        session.trust_env = False
        while time.monotonic() < deadline:
            address = driver.address()
            if address:
                url = f"http://{IPv4Address(address)}/v2"
                try:
                    version = session.get(url + "/version", timeout=4, allow_redirects=False)
                    version.raise_for_status()
                    if version.json().get("version") != "2.2.54":
                        raise VMError(f"{url} 返回了非课程版 GNS3，停止自动接入")
                    computes = session.get(url + "/computes", timeout=4, allow_redirects=False)
                    computes.raise_for_status()
                    if any(c["compute_id"] == "local" and c["connected"] for c in computes.json()):
                        print(f"[VM] GNS3 已就绪 {url}", flush=True)
                        return url
                    detail = "等待 local 计算节点连接"
                except (requests.ConnectionError, requests.Timeout) as exc:
                    detail = str(exc)
                except requests.HTTPError as exc:
                    if exc.response.status_code not in (502, 503, 504):
                        raise VMError(f"GNS3 接口错误: {exc}") from exc
                    detail = str(exc)
            time.sleep(3)
    raise VMError(f"课程 VM 启动后 GNS3 未就绪，{detail}。请检查虚拟机控制台和 Host-only 网络")


@contextmanager
def _exclusive(root):
    if sys.platform == "linux":
        import fcntl
        root.mkdir(parents=True, exist_ok=True)
        with (root / "bootstrap.lock").open("a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise VMError("另一个课程 VM 初始化正在进行") from exc
            yield
        return
    import msvcrt

    root.mkdir(parents=True, exist_ok=True)
    with (root / "bootstrap.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise VMError(f"课程 VM 目录无法锁定，请检查权限或等待其他初始化完成: {root}") from exc
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def ensure_vm(hypervisor, ova):
    from .virtualbox import VirtualBox
    from .vmware import VMware

    if sys.platform not in ("win32", "linux") or platform.machine().lower() not in ("amd64", "x86_64"):
        raise VMError("自动创建课程 VM 需要 Windows 或 Ubuntu x86-64，其他平台请通过 --server 指定 GNS3")
    home = course_home()
    root = home / "vms"
    backends = {"vmware": VMware, "virtualbox": VirtualBox}
    if sys.platform == "linux":
        if hypervisor == "vmware":
            raise VMError("Ubuntu 暂不自动创建 VMware VM，请在 Desktop 中关联已有 VM")
        backends = {"virtualbox": VirtualBox}
    with _exclusive(root):
        existing = [name for name in backends if (root / f"{name}.json").is_file()]
        choices = [hypervisor] if hypervisor else existing + [name for name in backends if name not in existing]
        preferred = root / "preferred"
        if not hypervisor and preferred.is_file():
            last = preferred.read_text(encoding="ascii").strip()
            if last in existing:
                choices = [last] + [name for name in choices if name != last]
        errors = []
        for name in choices:
            folder = root / name
            record = root / f"{name}.json"
            try:
                driver = backends[name](folder)
                if record.is_file():
                    state = json.loads(record.read_text(encoding="utf-8"))
                    if state["backend"] != name or state["ova"] != OVA_SHA256:
                        raise VMError(f"课程 VM 记录不匹配: {record}")
                    driver.verify(state["id"])
                    print(f"[VM] 复用 {name} 课程 VM", flush=True)
                else:
                    if folder.exists():
                        raise VMError(f"发现未登记的虚拟机目录，请检查上次导入结果: {folder}")
                    if shutil.disk_usage(root).free < 8 * 1024**3:
                        raise VMError(f"导入课程 VM 需要至少 8 GiB 可用磁盘空间: {root}")
                    if isinstance(ova, Path):
                        image = ova.resolve()
                        verify_ova(image)
                    else:
                        image = (ova or CourseOVA()).resolve(home)
                    print(f"[VM] 从 {image} 导入 {name} 课程 VM", flush=True)
                    identity = driver.create(image, *vm_resources())
                    state = {"backend": name, "ova": OVA_SHA256, "id": identity}
                    temporary = record.with_suffix(".tmp")
                    temporary.write_text(json.dumps(state), encoding="utf-8")
                    temporary.replace(record)
                start_vm(driver)
                server = wait_ready(driver)
                if name == "virtualbox":
                    driver.publish_address(urlsplit(server).hostname)
                preferred.write_text(name, encoding="ascii")
                return name, server
            except PermissionError as exc:
                raise VMError(f"{name} 权限不足，请检查课程目录及宿主机设置。{exc}") from exc
            except PlatformUnavailable as exc:
                errors.append(f"{name}: {exc}")
                if hypervisor:
                    raise
                print(f"[VM] {errors[-1]}", flush=True)
        raise VMError("没有可用的课程虚拟化平台。" + "；".join(errors))


@contextmanager
def select_server(topology, server, hypervisor, ova, *, resource_url=DEFAULT_RESOURCE_URL, cache_dir=None, prepare_only=False):
    if server is not None:
        if not server.strip() or hypervisor or ova:
            raise VMError("--server 不能为空，且与 --hypervisor、--ova 互斥")
        yield server
        return
    if sys.platform not in ("win32", "linux"):
        if hypervisor or ova:
            raise VMError("自动创建课程 VM 需要 Windows 或 Ubuntu x86-64")
        yield DEFAULT_SERVER
        return
    from .desktop import controller
    project_name = None if prepare_only else topology["project"]["name"]
    if "archive_images" in topology:
        # Portable exports often label every node local. Desktop remaps VM devices at import.
        needs_vm = any(node.get("compute_id") == "vm" or node["node_type"] in {"docker", "qemu", "nat"}
                       for node in topology["nodes"])
    else:
        needs_vm = any((node.get("compute_id") or topology["templates"][node["template"]].get("compute_id")) == "vm"
                       for node in topology["nodes"])
    if sys.platform == "linux":
        with controller(needs_vm or bool(hypervisor or ova), hypervisor,
                        ova or (CourseOVA(resource_url, cache_dir) if hypervisor else None),
                        project_name, topology=topology) as local:
            yield local
        return
    if needs_vm and ova is None:
        ova = CourseOVA(resource_url, cache_dir)
    with controller(needs_vm, hypervisor, ova, project_name) as local:
        yield local
