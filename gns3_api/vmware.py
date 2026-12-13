"""Manage only the course VM imported through VMware Workstation."""

from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shutil
from uuid import uuid4

from .vm_bootstrap import PlatformUnavailable, VMError, VM_NAME, run, tool_path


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
