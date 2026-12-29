# Windows x64 实验安装与使用

使用 Windows PowerShell 5.1 或更新版本。将课程工具包完整解压，进入解压目录。工具包附带 Python 3.13 和 Lab1 工程包。

## 检查和安装软件

在普通 PowerShell 中执行：

```powershell
.\tools\install_windows.ps1 -Mode Check
```

检查通过后可以直接进入实验构建。如果报告软件缺失，在管理员 PowerShell 中进入课程工具包目录执行：

```powershell
.\tools\install_windows.ps1 -Mode Install
```

只需先下载课程工具包。安装脚本按需获取固定版本，已安装的组件会跳过。VirtualBox、GNS3、VC++ 和 Wireshark 优先从校园网 Dragonfly 获取，失败时各自尝试官方地址。也可使用 `-Mode Prepare` 提前下载缺项，或用 `-SourceDir D:\packages` 提供已有安装包。

脚本校验安装包 SHA-256，复用已有软件，按需静默安装 VC++ 运行库、VirtualBox 和 Wireshark。已有 VMware Workstation 和 OVF Tool 时优先复用。GNS3 由官方图形向导安装，请保留 Desktop 和 Npcap，完成许可及安装确认。**在 Tools 中取消勾选 Wireshark**，避免向导再次联网下载。Npcap 1.78 随 GNS3 安装包提供，Wireshark 已由脚本单独准备。SolarWinds 附加工具可选 No，完成页取消勾选 Start GNS3。

若 OpenSSH 缺失，请从 Windows 可选功能安装 OpenSSH 客户端。若安装器要求重启，重启后重新执行 Check。检查通过后关闭管理员窗口。

## 构建和打开实验

在普通 PowerShell 中进入课程工具包目录，并连接校园网：

```powershell
.\start.ps1 topology validate lab1
.\start.ps1 lab1 --open-desktop
```

构建会按需创建或复用 GNS3 VM、下载镜像、导入工程。VMware 首次登记可能打开 Workstation 窗口，按提示确认即可。首次需要向 VM 导入 Docker 镜像时，按终端提示核对 SSH 主机指纹并使用 VM 账号登录。

再次执行同一命令会复用匹配的已有工程，保留学生进度。

## 可单独运行的阶段

| 操作 | 命令 |
|---|---|
| 准备并关联 VM | `.\start.ps1 vm prepare` |
| 下载及导入实验镜像 | `.\start.ps1 topology images lab1` |
| 构建工程 | `.\start.ps1 topology build lab1` |
| 构建并打开 Desktop | `.\start.ps1 topology build lab1 --open-desktop` |

已经手动安装环境时，可直接执行构建命令，缺失 VM 或镜像会按需准备。
