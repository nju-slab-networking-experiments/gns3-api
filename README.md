# topology-builder 操作手册

在仓库根目录运行 `python -m gns3_api <资源> <动作>`。使用 `python -m gns3_api --help` 查看资源列表，或在子命令后加 `--help` 查看参数。

## 环境准备

使用 Python 3.10–3.12。启动 GNS3 Desktop 和配套的 GNS3 VM，确认目标计算节点已连接，且本机可以访问设备的 Telnet 控制台。Windows 首次导入 Docker 镜像还需要 OpenSSH 客户端。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install requests
python -m gns3_api --help
```

## 命令速查

| 命令 | 用途 |
| --- | --- |
| `python -m gns3_api topology validate <拓扑>` | 离线校验工程包或 JSON 拓扑。 |
| `python -m gns3_api topology build <拓扑>` | 直接导入工程包，或按 JSON 拓扑创建工程。 |
| `python -m gns3_api topology configure <JSON 拓扑>` | 通过状态文件向已有工程重新下发外部配置。 |
| `python -m gns3_api project list` | 列出工程及其 `project_id`。 |
| `python -m gns3_api project stop <项目ID>` | 停止指定工程。 |
| `python -m gns3_api project delete <项目ID>` | 停止并删除指定工程。传入 `--force` 可请求强制删除。 |
| `python -m gns3_api template list` | 列出模板及其 `template_id`。 |

`topology build` 以及 `project`、`template` 下的命令支持 `--server`。默认地址为 `http://127.0.0.1:3080/v2`，自定义地址也应包含 `/v2`。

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

**同名项目处理**适用于两种构建方式。`lab1` 工程包和 `lab1-start` JSON 示例的工程名相同。遇到同名项目时，输入 `yes` 或 `y` 会删除原项目及其配置再重建，输入 `no` 或 `n` 会保留原项目并退出。

确认覆盖后，若 GNS3 报告项目根目录缺失，工具会尝试强制删除残留记录。若本机 GNS3 仍报同一错误，工具会核对已关闭项目的名称和路径，补建以项目 UUID 命名的空目录，再由 GNS3 删除。确认旧记录和同名项目均不存在后才会重建。

## 使用 JSON 拓扑

```text
topologies/
└── example/
    ├── topology.json
    └── configs/
        └── pc1.cfg
```

JSON 模式接受 `topologies/` 下的目录名、拓扑目录路径或 `topology.json` 路径。以下命令中的路径请替换为实际路径。

```powershell
python -m gns3_api topology validate "path/to/topology.json"
python -m gns3_api topology build "path/to/topology.json"
python -m gns3_api topology configure "path/to/topology.json"
```

- 传入 `--no-config` 可暂缓下发设备配置。
- `build_state.json` 默认生成在拓扑文件所在目录。用 `build --state <路径>` 自定义位置后，重新配置时也要通过 `configure --state <路径>` 传入同一文件。
- `configure` 使用状态文件中的服务端地址和节点映射。

### Lab1 初始态

仓库包含 `topologies/lab1-start/topology.json` 和它引用的 6 个设备配置。构建会等待 IOS 确认保存 `startup-config`，随后按该拓扑的初始态设置关闭可关机节点。准备做实验时，在 GNS3 打开生成的工程并启动设备。

```powershell
python -m gns3_api topology validate lab1-start
python -m gns3_api topology build lab1-start
```

## 课程镜像准备

导入工程包时，构建器按节点引用的镜像名或 Docker 标签匹配课程镜像，无需源机器的模板 ID，也不会注册模板。未匹配到的第三方镜像由 GNS3 处理，请确认工程包或目标计算节点中已有相应镜像。JSON 模式仍会检查并准备模板。

缺失的课程镜像会从本机缓存或校园网资源服务补齐。默认资源地址为 `http://172.29.7.84:11909`，可用 `--resource-url` 替换。Windows 默认缓存为 `%LOCALAPPDATA%\GNS3Course\cache`，可用 `--cache-dir` 改到其他位置。

缺少 Docker 镜像且需要配置 SSH 时，交互式 Windows 构建会引导核对 VM 指纹并安装公钥。官方 GNS3 VM 默认账号和密码都是 `gns3`。若已修改密码，请使用修改后的密码。高级连接可通过 `--ssh` 或 `--ssh-config` 指定。需要单独初始化时，可运行 `.\gns3_api\initialize_vm_ssh.ps1`。

`gns3_api/course_templates.json` 保存课程模板的可移植定义，例如模板类型、Docker 标签、QEMU 磁盘名和网卡参数。构建器只检查本次拓扑实际引用的模板。同一设备镜像可在多个阶段复用，其他阶段的镜像按其拓扑引用需要时才准备。资源服务开放一个阶段时，应发布该阶段依赖的镜像；当前提供的拓扑样例是 Lab1 初始态。

## 导出项目和模板

列表命令默认将 JSON 输出到终端。使用 `--output` 可写入文件。

```powershell
python -m gns3_api project list --output local_projects.json
python -m gns3_api template list --output local_templates.json
```
