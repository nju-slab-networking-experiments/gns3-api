"""Import the course appliance using an existing Host-only DHCP network."""

from pathlib import Path
import re
import sys
import shutil
import time

from .vm_bootstrap import PlatformUnavailable, VMError, VM_NAME, run, tool_path


def _blocks(output):
    for block in re.split(r"\n\s*\n", output.strip()):
        fields = {}
        for line in block.splitlines():
            key, sep, value = line.partition(":")
            if sep:
                fields[key.strip()] = value.strip()
        yield fields


class VirtualBox:
    def __init__(self, folder):
        self.folder = folder
        self.identity = VM_NAME
        if sys.platform == "linux":
            self.exe = shutil.which("VBoxManage")
            if not self.exe:
                raise PlatformUnavailable("未找到 VBoxManage，请安装 VirtualBox")
            return
        self.exe = tool_path("VBoxManage.exe", r"SOFTWARE\Oracle\VirtualBox",
                             "InstallDir", r"Oracle\VirtualBox")

    def _info(self):
        text = run(self.exe, "showvminfo", self.identity, "--machinereadable")
        return {key: value.replace("\\\\", "\\") for key, value in re.findall(
            r'(?m)^([\w-]+)="(.*)"$', text
        )}

    def create(self, image, cpus, memory):
        if any(line.startswith(f'"{VM_NAME}" ') for line in run(self.exe, "list", "vms").splitlines()):
            raise VMError(f"VirtualBox 已有同名虚拟机 {VM_NAME}，请核对归属")
        networks = {item["NetworkName"] for item in _blocks(run(self.exe, "list", "dhcpservers"))
                    if item.get("Enabled") == "Yes"}
        adapter = next((item["Name"] for item in _blocks(run(self.exe, "list", "hostonlyifs"))
                        if item.get("VBoxNetworkName") in networks and item.get("Status") == "Up"), None)
        if not adapter:
            raise PlatformUnavailable("需要已启用 DHCP 的 VirtualBox Host-only 网卡，请由管理员准备")
        run(self.exe, "import", image, "--vsys", "0", "--vmname", VM_NAME, "--basefolder",
            self.folder, "--cpus", str(cpus), "--memory", str(memory), timeout=600)
        self.identity = self._info()["UUID"]
        self.verify(self.identity)
        run(self.exe, "modifyvm", self.identity, "--nic1", "hostonly", "--hostonlyadapter1",
            adapter, "--cableconnected1", "on", "--nic2", "nat", "--cableconnected2", "on")
        return self.identity

    def verify(self, identity):
        self.identity = identity
        info = self._info()
        expected = self.folder / VM_NAME / f"{VM_NAME}.vbox"
        if info["UUID"] != identity or Path(info["CfgFile"]) != expected:
            raise VMError(f"VirtualBox 课程 VM 路径或 UUID 不匹配，请核对 {expected}")

    def running(self):
        state = self._info()["VMState"]
        if state not in ("running", "poweroff"):
            raise VMError(f"VirtualBox 课程 VM 处于 {state} 状态，请先检查虚拟机")
        return state == "running"

    def needs_software_start(self):
        return self._info().get("nested-hw-virt") == "off"

    def set_nested(self, enabled):
        # A failed headless start can report poweroff before the write lock is released.
        deadline = time.monotonic() + 15
        while True:
            try:
                run(self.exe, "modifyvm", self.identity, "--nested-hw-virt", "on" if enabled else "off")
                return
            except VMError as exc:
                if enabled or "VBOX_E_INVALID_OBJECT_STATE" not in str(exc) or time.monotonic() >= deadline:
                    raise
                time.sleep(1)
                if self.running():
                    raise

    def start(self):
        run(self.exe, "startvm", self.identity, "--type", "headless", timeout=120)

    def publish_address(self, address):
        # The course OVA lacks Guest Additions. Desktop 2.2 reads this property
        # before trying NAT, which assumes eth0 is the Host-only interface.
        if self.address() != address:
            raise VMError("课程 VM 的 DHCP 地址已改变，请重试")
        key = "/VirtualBox/GuestInfo/Net/0/V4/IP"
        run(self.exe, "guestproperty", "set", self.identity, key, address)
        if run(self.exe, "guestproperty", "get", self.identity, key).strip() != f"Value: {address}":
            raise VMError("无法向 Desktop 提供课程 VM 的 Host-only 地址")

    def address(self):
        info = self._info()
        # During power transitions VBoxManage can return a partial machine description.
        if not info.get("macaddress1") or not info.get("hostonlyadapter1"):
            return None
        mac = ":".join(re.findall("..", info["macaddress1"]))
        try:
            result = run(self.exe, "dhcpserver", "findlease", "--interface",
                         info["hostonlyadapter1"], "--mac-address", mac)
        except VMError as exc:
            # On a fresh Windows install the DHCP service creates the lease
            # file only after the first request. Let wait_ready retry.
            detail = str(exc)
            if "Could not find a lease" in detail or (
                "VERR_FILE_NOT_FOUND" in detail and "-Dhcpd.leases" in detail
            ):
                return None
            raise
        match = re.search(r"IP Address:\s*([\d.]+)", result)
        return match[1] if match and re.search(r"State:\s*acked", result) else None
