"""Manage only the course VM imported through VMware Workstation."""

from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from uuid import uuid4

from .vm_bootstrap import PlatformUnavailable, VMError, VM_NAME, run, tool_path


def check_inventory(vmx):
    """Never associate a same-named Workstation entry pointing at another VM."""
    inventory = Path(os.environ["APPDATA"]) / "VMware/inventory.vmls"
    if not inventory.is_file():
        return
    entries = {}
    for number, key, value in re.findall(
            r'(?im)^vmlist(\d+)\.(config|displayname)\s*=\s*"([^"]*)"',
            inventory.read_text(encoding="utf-8-sig", errors="replace")):
        entries.setdefault(number, {})[key.lower()] = value
    for entry in entries.values():
        if entry.get("displayname") == VM_NAME and entry.get("config"):
            other = Path(entry["config"])
            if other.is_file() and other.resolve() != vmx.resolve():
                raise VMError(f"VMware 库中已存在同名的其他虚拟机：{other}。请先核对，未更改登记。")


def register_vm(folder, discover):
    """Ask Workstation to open the already running VMX and wait for GNS3 discovery."""
    driver = VMware(folder)
    if not driver.running() or driver._settings().get("displayname") != VM_NAME:
        raise VMError(f"请核对课程 VM 名称及运行状态：{driver.vmx}")
    app = driver.vmrun.with_name("vmware.exe")
    if not app.is_file():
        raise VMError(f"找不到 Workstation，请手动打开 {driver.vmx} 并重试")
    print(f"[VM] 正在用 VMware Workstation 登记 {driver.vmx}，如有提示请确认打开。", flush=True)
    subprocess.Popen([app, driver.vmx], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        time.sleep(2)
        count = sum(row["vmname"] == VM_NAME for row in discover())
        if count:
            check_inventory(driver.vmx)
            return count
    raise VMError(f"等待 VMware 登记超时。请在 Workstation 中打开 {driver.vmx} 后重试，无需重新导入。")


class VMware:
    def __init__(self, folder):
        self.folder = folder
        self.vmx = folder / f"{VM_NAME}.vmx"
        self.vmrun = tool_path("vmrun.exe", r"SOFTWARE\VMware, Inc.\VMware Workstation",
                               "InstallPath", r"VMware\VMware Workstation")
        self.leases = Path(os.environ["ProgramData"]) / "VMware" / "vmnetdhcp.leases"

    def _settings(self):
        return {key.lower(): value for key, value in re.findall(
            r'(?m)^([\w.]+)\s*=\s*"([^"]*)"', self.vmx.read_text(encoding="utf-8-sig")
        )}

    def _update(self, changes):
        lines = self.vmx.read_text(encoding="utf-8-sig").splitlines()
        result = [line for line in lines if line.partition("=")[0].strip().lower() not in changes]
        result.extend(f'{key} = "{value}"' for key, value in changes.items())
        temporary = self.vmx.with_suffix(".vmx.tmp")
        temporary.write_text("\n".join(result) + "\n", encoding="utf-8")
        temporary.replace(self.vmx)

    def create(self, image, cpus, memory):
        check_inventory(self.vmx)
        ovf = self.vmrun.parent / "OVFTool" / "ovftool.exe"
        if not ovf.is_file():
            ovf = shutil.which("ovftool.exe")
        if not ovf:
            raise PlatformUnavailable("需要 VMware OVF Tool 才能导入 OVA")
        if not self.leases.is_file():
            raise PlatformUnavailable("找不到 VMware DHCP 租约，请检查 Host-only 网络")
        self.folder.mkdir()
        run(ovf, f"--name={VM_NAME}", image, self.vmx, timeout=600)
        identity = str(uuid4())
        self._update({
            "guestinfo.gns3courseid": identity, "numvcpus": str(cpus), "memsize": str(memory),
            "ethernet0.connectiontype": "hostonly", "ethernet0.present": "TRUE",
            "ethernet1.connectiontype": "nat", "ethernet1.present": "TRUE",
        })
        return identity

    def verify(self, identity):
        if not self.vmx.is_file() or self._settings().get("guestinfo.gns3courseid") != identity:
            raise VMError(f"课程 VM 标识与保存记录不符，请核对 {self.vmx}")

    def running(self):
        paths = run(self.vmrun, "-T", "ws", "list").splitlines()[1:]
        return any(Path(path.strip()) == self.vmx for path in paths)

    def set_nested(self, enabled):
        if any(self.folder.glob("*.lck")) or any(self.folder.glob("*.vmss")):
            raise VMError(f"课程 VM 存在锁或挂起状态，请先核对 {self.vmx}")
        self._update({"vhv.enable": "TRUE" if enabled else "FALSE"})

    def start(self):
        run(self.vmrun, "-T", "ws", "start", self.vmx, "nogui", timeout=120)

    def address(self):
        settings = self._settings()
        mac = settings.get("ethernet0.generatedaddress") or settings.get("ethernet0.address")
        if not mac or not self.leases.is_file():
            return None
        leases = self.leases.read_text(encoding="utf-8", errors="replace")
        entries = re.findall(r"lease\s+([\d.]+)\s*\{([^}]*)\}", leases)
        seen = set()
        for ip, body in reversed(entries):
            if ip in seen:
                continue
            seen.add(ip)
            if f"hardware ethernet {mac.lower()};" not in body.lower():
                continue
            expiry = re.search(r"ends\s+\d\s+([\d/]+ [\d:]+);", body)
            if expiry:
                until = datetime.strptime(expiry[1], "%Y/%m/%d %H:%M:%S").replace(tzinfo=timezone.utc)
                if until > datetime.now(timezone.utc):
                    return ip
        return None
