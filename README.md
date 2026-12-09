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
| `python -m gns3_api topology validate <拓扑>` | 离线检查拓扑和设备配置文件的引用。 |
| `python -m gns3_api topology build <拓扑>` | 创建新工程、节点和链路，并下发配置。 |
| `python -m gns3_api topology configure <拓扑>` | 根据构建状态文件重新配置已有工程。 |
| `python -m gns3_api project list` | 列出工程及其 `project_id`。 |
| `python -m gns3_api project stop <项目ID>` | 停止指定工程。 |
| `python -m gns3_api project delete <项目ID>` | 停止并删除指定工程。传入 `--force` 可请求强制删除。 |
| `python -m gns3_api template list` | 列出模板及其 `template_id`。 |

`topology build` 以及 `project`、`template` 下的命令支持 `--server`。默认地址为 `http://127.0.0.1:3080/v2`，自定义地址也应包含 `/v2`。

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

- `build` 每次创建新工程。传入 `--no-config` 可暂缓下发设备配置。
- `build_state.json` 默认生成在拓扑文件所在目录。用 `build --state <路径>` 自定义位置后，重新配置时也要通过 `configure --state <路径>` 传入同一文件。
- `configure` 使用状态文件中的服务端地址和节点映射。

## Lab1 初始态

仓库包含 `topologies/lab1-start/topology.json` 和它引用的 6 个设备配置。构建会等待 IOS 确认保存 `startup-config`，随后按该拓扑的初始态设置关闭可关机节点。准备做实验时，在 GNS3 打开生成的工程并启动设备。

```powershell
python -m gns3_api topology validate lab1-start
python -m gns3_api topology build lab1-start
```

构建器先检查目标 VM 已安装的模板和镜像，再从本机缓存或校园网资源服务补齐缺失镜像。默认资源地址为 `http://172.29.7.84:11909`，可用 `--resource-url` 替换。Windows 默认缓存为 `%LOCALAPPDATA%\GNS3Course\cache`，可用 `--cache-dir` 改到其他位置。

缺少 Docker 镜像且需要配置 SSH 时，交互式 Windows 构建会引导核对 VM 指纹并安装公钥。官方 GNS3 VM 默认账号和密码都是 `gns3`。若已修改密码，请使用修改后的密码。高级连接可通过 `--ssh` 或 `--ssh-config` 指定。需要单独初始化时，可运行 `.\gns3_api\initialize_vm_ssh.ps1`。

`gns3_api/course_templates.json` 保存课程模板的可移植定义，例如模板类型、Docker 标签、QEMU 磁盘名和网卡参数。构建器只检查本次拓扑实际引用的模板。同一设备镜像可在多个阶段复用，其他阶段的镜像按其拓扑引用需要时才准备。资源服务开放一个阶段时，应发布该阶段依赖的镜像；当前提供的拓扑样例是 Lab1 初始态。

## 导出项目和模板

列表命令默认将 JSON 输出到终端。使用 `--output` 可写入文件。

```powershell
python -m gns3_api project list --output local_projects.json
python -m gns3_api template list --output local_templates.json
```
