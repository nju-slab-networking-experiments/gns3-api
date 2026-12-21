# gns3-api 操作手册

## 使用自带 Python 的课程包

按操作系统和 CPU 架构选择压缩包，完整解压到可写目录后进入该目录。包内已包含 Python 3.13.18 和运行依赖。Windows x64 在 PowerShell 中运行：

```powershell
.\start.ps1 lab1-start
```

Ubuntu 或 macOS 在终端运行：

```sh
./start.sh lab1-start
```

Windows 默认使用 GNS3 Desktop 2.2 当前用户的默认配置。直接运行 `.\start.ps1 lab1-start` 会构建或复用工程并打印本地 `.gns3` 路径。可在 Desktop 的 File → Open Project 中选择该文件。需要构建完成后启动 Desktop 时使用以下命令：

```powershell
.\start.ps1 lab1-start --open-desktop
```

已有 Desktop 窗口时请在原窗口手动打开，避免多开。若控制器已运行，脚本将保留它。否则脚本临时启动 Desktop 自带的本地服务并在构建后请求正常退出，关联 VM 会遵循 Desktop 的退出设置。脚本只在工程文件 ID 与控制器返回值一致时报告本地路径。

启动脚本也接受完整子命令，例如 `.\start.ps1 topology validate lab1-start`。首次准备 Docker 镜像需要系统 OpenSSH 客户端。打包版默认将 SSH 密钥和主机信任记录放在 Windows 的 `%LOCALAPPDATA%\GNS3Course\ssh` 或 Unix 的 `${XDG_DATA_HOME:-$HOME/.local/share}/GNS3Course/ssh` 下。显式传入 `--ssh` 或 `--ssh-config` 时使用自选的 SSH 连接设置。

运行时包包含工具、Lab1 初始态 JSON 拓扑以及打包时存在的 `gns3project/lab1.gns3project`。Windows x64 可以使用下文的本地 VM 创建流程。Ubuntu 和 macOS 需要可访问的 GNS3 控制器及匹配的计算节点，可通过 `--server http://<控制器地址>/v2` 指定。课程 OVA 和 Docker 镜像目前使用 x86-64 架构。

## 从源码运行

在仓库根目录运行 `python -m gns3_api <资源> <动作>`。使用 `python -m gns3_api --help` 查看资源列表，或在子命令后加 `--help` 查看参数。

## 环境准备

使用 Python 3.10–3.13。依赖清单在 Python 3.13 上额外安装兼容的 `standard-telnetlib`。启动 GNS3 Desktop 和配套的 GNS3 VM，确认目标计算节点已连接，且本机可以访问设备的 Telnet 控制台。Windows 首次导入 Docker 镜像还需要 OpenSSH 客户端。

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m gns3_api --help
```

## 命令速查

| 命令 | 用途 |
| --- | --- |
| `python -m gns3_api topology validate <拓扑>` | 离线检查拓扑和设备配置文件的引用。 |
| `python -m gns3_api topology build <拓扑>` | 打开已有工程，缺少时创建节点和链路并下发配置。 |
| `python -m gns3_api topology configure <拓扑>` | 根据构建状态文件重新配置已有工程。 |
| `python -m gns3_api project list` | 列出工程及其 `project_id`。 |
| `python -m gns3_api project stop <项目ID>` | 停止指定工程。 |
| `python -m gns3_api project delete <项目ID>` | 停止并删除指定工程。传入 `--force` 可请求强制删除。 |
| `python -m gns3_api template list` | 列出模板及其 `template_id`。 |

`topology build` 以及 `project`、`template` 下的命令支持 `--server`。默认地址为 `http://127.0.0.1:3080/v2`，自定义地址也应包含 `/v2`。

## Windows 本地创建课程 VM

安装 GNS3 Desktop 2.2.54 后无需先打开软件。解压课程包，进入目录执行 `.\start.ps1 lab1-start --open-desktop`。不加 `--open-desktop` 也会准备配置和工程，稍后可自行打开输出的 `.gns3` 文件。软件安装仍是独立步骤。

首次运行时，脚本仅为没有默认配置的用户创建本地服务器配置，监听 `127.0.0.1:3080`，使用随机生成的本机 API 密码。密码保存在当前用户的 `%APPDATA%\GNS3\2.2\gns3_server.ini`，请勿分享该文件。构建成功并核对工程文件后才会初始化 `gns3_gui.ini`，跳过 Setup Wizard。已有界面配置、旧版配置或系统统一配置会保留，原先启用的向导仍可能出现。需要手动配置时可从 Desktop 的 Help 菜单打开 Setup Wizard。

为避免首次联网时更新提示挡住工程加载窗口，脚本将新配置的首次自动更新检查推迟一个检查周期（7 天）。如果首次使用 `--open-desktop` 时已超过这个周期，脚本只刷新自己创建且从未使用、未经修改的初始配置。后续自动检查仍开启，也可在 Help 菜单中手动检查更新。

Windows x86-64 上可以直接使用已安装的 VMware Workstation（首次导入需要 OVF Tool）或 VirtualBox。需要可用的 Host-only 网络和 DHCP。使用本机课程版 GNS3 2.2.54 OVA 时，在仓库根目录运行：

```powershell
python -m gns3_api topology build lab1-start --ova "D:\course\GNS3 VM.ova"
```

也可以省略 `--ova`，直接运行 `python -m gns3_api topology build lab1-start`。只有新建 VM 时才需要 OVA。脚本依次检查显式指定的文件、`%LOCALAPPDATA%\GNS3Course\GNS3 VM.ova` 和缓存，缺少时从校园网资源服务的 `GNS3VM/GNS3%20VM.ova` 下载约 1 GB。默认缓存为 `%LOCALAPPDATA%\GNS3Course\cache\GNS3VM\GNS3 VM.ova`，可通过 `--resource-url` 和 `--cache-dir` 与设备镜像一起更改资源根地址及缓存目录。

导入前按课程版本校验 SHA-256。显式指定的文件缺失或手动放置的文件校验失败时会报错，不覆盖用户文件。缓存损坏时会重新下载，下载完整且校验通过后才替换缓存。

- 请先安装 GNS3 Desktop 2.2。Windows 自动接入读取 `%APPDATA%\GNS3\2.2\gns3_server.ini` 的本地 HTTP 端口。已启用的 GNS3 VM 由 Desktop 管理，脚本等待计算节点 `vm` 连接，不覆盖已有关联。连接失败时检查 Desktop 的 VM 设置。
- 尚未关联时，先复用脚本管理的课程 VM，否则依次尝试 VMware 和 VirtualBox。脚本通过本地控制器登记 VM，工程留在 Desktop 的项目目录。可用 `--hypervisor vmware` 或 `--hypervisor virtualbox` 指定平台，`--ova` 只在需要导入时使用。
- 显式 `--server` 直接使用指定控制器，跳过本地服务启动和 VM 关联，与 `--ova`、`--hypervisor`、`--open-desktop` 互斥。只有使用 Desktop 所连接的控制器，工程才会出现在其中。拓扑中的计算节点 ID 必须与目标控制器一致。
- 新 VM 名称为 `NJU-Network-Lab`，虚拟磁盘和登记信息位于 `%LOCALAPPDATA%\GNS3Course\vms`。先预留至少 8 GiB 磁盘空间。导入时按可用资源分配至多 4 个 vCPU 和 3–6 GiB 内存。网卡 1 用于 Host-only 管理，网卡 2 使用 NAT。遇到驱动、宿主权限或 BIOS 问题，请按报错检查环境后重跑。
- 对脚本导入的 VirtualBox 课程 VM，脚本会把已验证的 Host-only DHCP 地址写入该 VM 的地址属性，供 Desktop 发现。若网络发生变化后 Desktop 无法连接，请退出 Desktop 后重新执行构建命令刷新地址。
- 首次导入课程 VM 时优先启用嵌套虚拟化，识别到明确的嵌套兼容性错误时关闭该选项后重试一次。VM 运行中保持其电源与虚拟化设置。需要 QEMU 时，脚本根据实际启动命令选择 KVM 或 TCG；若 KVM 恢复，会重新探测并更新受管模板。如果 IOSv 在初始化期间断开控制台且使用 KVM 的节点已退出，脚本只对该节点重试一次 TCG。复用已有工程时保留其节点参数。
- 对新实验重复使用同一 VM 时可以省略 `--ova`。已建工程的再次配置请使用 `topology configure` 和原状态文件。

## 直接导入 .gns3project

将 GNS3 导出的便携工程包放在仓库根目录的 `gns3project/` 下。以 `gns3project/lab1.gns3project` 为例，在仓库根目录运行以下命令。

```powershell
python -m gns3_api topology validate lab1
python -m gns3_api topology build lab1
```

也可传入 `lab1.gns3project` 或完整文件路径。使用简名时优先查找同名工程包，再查找 `topologies/<简名>/topology.json`。

- `validate` 离线检查压缩包完整性、根目录的 `project.gns3`、节点和链路引用。
- `build` 将原包上传到 GNS3，工程名称取自包内的 `name`。设备配置随包导入，无需准备 `topology.json` 或单独下发配置。`--no-config` 不会移除包内配置。
- 导入后工具会打开工程，读取新的节点和链路 ID，并关闭可关机节点。默认状态文件为 `gns3project/lab1/build_state.json`，也可通过 `--state` 指定。开始实验时请在 GNS3 中启动设备。
- 如需向导入的工程重新下发外部配置，使用节点名匹配的 JSON 拓扑和导入时的状态文件。例如 `python -m gns3_api topology configure lab1-start --state gns3project/lab1/build_state.json`。此命令会修改设备配置。

工程包和 JSON 共用已有工程复用逻辑。优先按状态文件中的工程 ID 继续，否则校验唯一同名工程的节点和链路。设备或端口不匹配时保留原工程并报错，不删除重建。旧 IOSv 实验如需继续，可使用原工程关联的状态文件或直接在 Desktop 打开。新 Lab1 使用 Dynamips c3745，请勿将其 FastEthernet 配置下发给旧 IOSv 工程。

Windows 默认控制器下，工程包里的 Docker、QEMU、NAT 会触发 VM 准备，即便导出文件把它们标为 local。导入保留原包，由 GNS3 分配实际计算节点。只按课程镜像名或 Docker 标签补齐资源，不需要导出机的模板 ID，不注册新模板。c3745 需要 `Cisco路由器/c3745-adventerprisek9-mz.124-15.T14.image`。仅导入可信来源的工程包。

## 拓扑目录结构

```text
topologies/
└── example/
    ├── topology.json
    └── configs/
        └── pc1.cfg
```

## 校验、构建和重新配置

`<拓扑>` 接受 `topologies/` 下的目录名、拓扑目录路径或 `topology.json` 路径。以下命令中的路径请替换为实际路径。

```powershell
python -m gns3_api topology validate "path/to/topology.json"
python -m gns3_api topology build "path/to/topology.json"
python -m gns3_api topology configure "path/to/topology.json"
```

- `build` 优先按状态文件中的工程 ID 打开已有工程，直接保留学生配置。找不到关联时，按唯一同名工程核对原拓扑的节点和链路，匹配后恢复本地关联。只有不存在对应工程时才准备镜像并新建。新建时可传入 `--no-config` 暂缓下发配置。
- `build_state.json` 默认生成在拓扑文件所在目录。用 `build --state <路径>` 自定义位置后，重新配置时也要通过 `configure --state <路径>` 传入同一文件。
- `configure` 使用状态文件中的服务端地址和节点映射。

## Lab1 初始态

仓库包含 `topologies/lab1-start/topology.json` 和它引用的 6 个设备配置。构建会等待 IOS 确认保存 `startup-config`，随后按该拓扑的初始态设置关闭可关机节点。准备做实验时，在 GNS3 打开生成的工程并启动设备。

```powershell
python -m gns3_api topology validate lab1-start
python -m gns3_api topology build lab1-start
```

构建器先检查目标 VM 已安装的模板和镜像，再从本机缓存或校园网资源服务补齐缺失镜像。默认资源地址为 `http://172.29.7.84:11909`，可用 `--resource-url` 替换。Windows 默认缓存为 `%LOCALAPPDATA%\GNS3Course\cache`，可用 `--cache-dir` 改到其他位置。

缺少 Docker 镜像且需要配置 SSH 时，交互式构建会引导核对 VM 指纹并安装公钥。官方 GNS3 VM 默认账号和密码都是 `gns3`。若已修改密码，请使用修改后的密码。高级连接可通过 `--ssh` 或 `--ssh-config` 指定。Windows 单独初始化时可运行 `.\gns3_api\initialize_vm_ssh.ps1`。

`gns3_api/course_templates.json` 保存课程模板的可移植定义，例如模板类型、Docker 标签、QEMU 磁盘名和网卡参数。构建器只检查本次拓扑实际引用的模板。同一设备镜像可在多个阶段复用，其他阶段的镜像按其拓扑引用需要时才准备。资源服务开放一个阶段时，应发布该阶段依赖的镜像；当前提供的拓扑样例是 Lab1 初始态。

## 导出项目和模板

列表命令默认将 JSON 输出到终端。使用 `--output` 可写入文件。

```powershell
python -m gns3_api project list --output local_projects.json
python -m gns3_api template list --output local_templates.json
```

## 制作课程发布包

维护者在已安装 requests 的开发环境中执行 `python tools/package_runtime.py`，将从 Astral 的 python-build-standalone 和 PyPI 下载固定版本、校验 SHA-256 并输出到 `dist/`。可通过 `--target windows-x64` 只生成一个平台，或指定 `--inputs <依赖目录> --offline` 使用本地输入重建。学生运行时直接使用随包提供的解释器和依赖。
