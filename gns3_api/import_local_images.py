"""Import course images from local files and register templates on GNS3 2.2."""

import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import time
from urllib.parse import quote, urlsplit
from uuid import uuid4

import requests

from .vm_bootstrap import controller_session

ROOT = Path(__file__).resolve().parent
TOPOLOGY_ROOT = ROOT.parent / "topologies"
FIELDS = ("name", "template_type", "image", "adapters", "console_type",
          "start_command", "environment", "extra_volumes", "extra_hosts")
REUSED_STAGES = {"lab8": "lab7", "lab11": "lab9"}
TCG_OPTION = "-machine accel=tcg"
KVM_FAILURE = re.compile(
    r"kvm acceleration cannot be used|failed to initiali[sz]e kvm|"
    r"could not access kvm kernel module|kvm is not supported|"
    r"could not (?:open|initialize) /dev/kvm|invalid accelerator kvm",
    re.IGNORECASE,
)


def load_course_catalog():
    return {row["name"]: row for row in json.loads(
        (ROOT / "course_templates.json").read_text(encoding="utf-8")
    )}


def matching_template(spec, rows):
    matches = [row for row in rows if row["name"] == spec["name"]]
    if not matches:
        return False
    if len(matches) != 1:
        raise ValueError(f"同名模板不唯一: {spec['name']}")
    differences = [key for key, value in spec.items() if matches[0].get(key) != value]
    if differences:
        raise ValueError(f"同名模板配置冲突 {spec['name']}: {', '.join(differences)}")
    return True


def course_specs(compute_id, stages=()):
    paths = {path.parent.name: path for path in TOPOLOGY_ROOT.glob("*/topology.json")}
    selected = set()
    for stage in stages:
        dependency = REUSED_STAGES.get(stage, stage)
        if dependency not in paths:
            raise ValueError(f"未知实验阶段 {stage}，可用阶段: {', '.join(sorted(paths.keys() | REUSED_STAGES.keys()))}")
        selected.add(dependency)
    names = set()
    for stage in sorted(selected or paths.keys()):
        topology = json.loads(paths[stage].read_text(encoding="utf-8"))
        names.update(topology["templates"][node["template"]]["name"] for node in topology["nodes"])
    if not names:
        raise ValueError(f"未找到拓扑节点: {TOPOLOGY_ROOT}")
    catalog = load_course_catalog()
    if missing := names - catalog.keys():
        raise ValueError(f"课程模板定义缺失: {', '.join(sorted(missing))}")
    return specs_from_rows((catalog[name] for name in sorted(names)), compute_id)


def specs_from_rows(rows, compute_id):
    specs = []
    files = set()
    builtins = {}
    for row in rows:
        kind = row["template_type"]
        if row["builtin"]:
            builtins[row["name"]] = kind
            continue
        if kind == "docker":
            spec = {key: row[key] for key in FIELDS}
        else:
            spec = {key: value for key, value in row.items() if key not in ("template_id", "builtin")}
        spec["compute_id"] = compute_id
        if kind == "dynamips":
            files.add((kind, spec["image"]))
        elif kind == "qemu":
            for key, filename in spec.items():
                if (key.endswith("_disk_image") or key in ("cdrom_image", "bios_image", "kernel_image", "initrd")) and filename:
                    files.add((kind, filename))
        elif kind != "docker":
            raise ValueError(f"尚不支持课程模板类型 {kind}: {spec['name']}")
        specs.append(spec)
    return specs, files, builtins


def archive_tags(path, *, expected_tag=None):
    tags = {}
    with tarfile.open(path, "r:gz" if expected_tag else "r:*") as archive:
        def read_file(name):
            member = archive.getmember(name)
            if not member.isfile() or member.size > 16 * 1024 * 1024:
                raise ValueError(f"{path}: 归档元数据无效 {name}")
            stream = archive.extractfile(member)
            with stream:
                return stream.read()

        manifest = json.loads(read_file("manifest.json"))
        if expected_tag:
            if len(manifest) != 1 or manifest[0].get("RepoTags") != [expected_tag]:
                raise ValueError(f"{path}: 归档必须只包含 {expected_tag}")
            for layer in manifest[0]["Layers"]:
                if not archive.getmember(layer).isfile():
                    raise ValueError(f"{path}: Docker 归档缺少镜像层 {layer}")
        for entry in manifest:
            config = read_file(entry["Config"])
            metadata = json.loads(config)
            if (metadata.get("os"), metadata.get("architecture")) != ("linux", "amd64"):
                raise ValueError(f"{path}: 课程 Docker 镜像需要 linux/amd64")
            image_id = "sha256:" + hashlib.sha256(config).hexdigest()
            for tag in entry.get("RepoTags") or []:
                if tags.setdefault(tag, image_id) != image_id:
                    raise ValueError(f"{path}: 同一标签对应多个镜像: {tag}")
        if expected_tag:
            # tar ends before the gzip trailer. Consume it to catch truncated downloads and CRC errors.
            archive.fileobj.seek(0, 2)
    if not tags:
        raise ValueError(f"{path}: Docker 归档没有标签")
    return tags


def file_digest(path, algorithm):
    digest = hashlib.new(algorithm)
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def local_files(root, required):
    if not root.is_dir():
        raise ValueError(f"镜像目录不存在: {root}")
    by_name = {}
    for path in root.rglob("*"):
        if path.is_file():
            by_name.setdefault(path.name, []).append(path)
    result = {}
    for kind, filename in sorted(required):
        matches = by_name.get(filename, [])
        if len(matches) != 1:
            raise ValueError(f"{root}: {filename} 应有一个本地文件，实际找到 {len(matches)} 个")
        path = matches[0]
        result[kind, filename] = (path, path.stat().st_size, file_digest(path, "md5"))
    return result


def image_list_path(api, kind):
    return f"/computes/{quote(api.compute_id, safe='')}/{kind}/images"


def tcg_options(options):
    return f"{options} {TCG_OPTION}".strip()


def prepare_qemu(api, specs, rows):
    """Resolve binaries and check that existing templates only differ in managed fields."""
    binary_path = f"/computes/{quote(api.compute_id, safe='')}/qemu/binaries"
    binaries = {row["path"]: row["version"] for row in api.get(binary_path)
                if row["path"].rsplit("/", 1)[-1] == "qemu-system-x86_64"}
    if not binaries:
        raise ValueError("目标 compute 缺少 qemu-system-x86_64")
    for spec in specs:
        matches = [row for row in rows if row["name"] == spec["name"]]
        configured = spec["qemu_path"]
        binary = configured if configured in binaries else next(iter(sorted(binaries)))
        if not matches:
            spec["qemu_path"] = binary
            continue
        existing = matches[0]
        if len(matches) != 1 or existing["template_type"] != "qemu":
            matching_template(spec, rows)
        previous_path = existing["qemu_path"]
        # Debian-based GNS3 VMs may list the same executable under /bin and /usr/bin.
        equivalent = (
            {previous_path, binary} == {"/bin/qemu-system-x86_64", "/usr/bin/qemu-system-x86_64"}
            and previous_path in binaries and binaries[previous_path] == binaries[binary]
        )
        expected = dict(spec)
        if equivalent or previous_path == binary:
            binary = previous_path
            expected["qemu_path"] = previous_path
        if existing["options"] == tcg_options(spec["options"]):
            expected["options"] = existing["options"]
        matching_template(expected, rows)
        spec["qemu_path"] = binary


def verify_qemu(api, project, spec, *, kvm):
    """Start a disposable node and return the options to persist on the course template."""
    if kvm:
        try:
            command = api.boot_qemu(project, spec, spec["options"])
            if "-enable-kvm" in command.split():
                print(f"[qemu] {spec['name']}: KVM", flush=True)
                return spec["options"]
            print(f"[qemu] {spec['name']}: GNS3 未启用硬件加速，使用 TCG", flush=True)
        except requests.HTTPError as exc:
            if exc.response.status_code != 409 or not KVM_FAILURE.search(exc.response.text):
                raise
            print(f"[qemu] {spec['name']}: KVM 初始化失败，重试 TCG", flush=True)
    software = tcg_options(spec["options"])
    command = api.boot_qemu(project, spec, software)
    if TCG_OPTION not in command or "-enable-kvm" in command.split():
        raise ValueError(f"{spec['name']}: 未能确认实际 QEMU 启动命令使用 TCG")
    print(f"[qemu] {spec['name']}: TCG", flush=True)
    return software


def image_filename(row):
    # Windows local computes may return an absolute path even for a root-level image.
    return (row.get("filename") or row["path"]).replace("\\", "/").rsplit("/", 1)[-1]


def pending_files(api, files):
    inventory = {
        kind: api.get(image_list_path(api, kind)) for kind in sorted({kind for kind, _ in files})
    }
    pending = []
    for key, (_, size, checksum) in files.items():
        kind, filename = key
        matches = [row for row in inventory[kind] if image_filename(row) == filename]
        if not matches:
            pending.append(key)
        elif len(matches) != 1 or (matches[0]["filesize"], matches[0]["md5sum"]) != (size, checksum):
            raise ValueError(f"{kind} 镜像同名但内容不一致: {filename}")
    return pending


def pending_archives(archives, installed):
    pending = []
    for path, tags in archives.items():
        for tag, image_id in tags.items():
            if tag in installed and installed[tag] != image_id:
                raise ValueError(f"Docker 标签已存在但镜像 ID 不一致: {tag}")
        if not tags.keys() <= installed.keys():
            pending.append(path)
    return pending


def ssh_command(args, compute):
    host = compute["host"]
    if (sys.platform == "linux" and compute.get("compute_id") == "local"
            and host in (None, "", "localhost", "127.0.0.1", "::1", "0.0.0.0")
            and urlsplit(args.server).hostname in ("localhost", "127.0.0.1", "::1")
            and not args.ssh and not args.ssh_config):
        return []  # Empty transport means the controller's local Docker daemon.
    if host in (None, "", "localhost", "127.0.0.1", "::1"):
        host = urlsplit(args.server).hostname
    target = args.ssh or f"gns3@{host}"
    if not re.fullmatch(r"[\w@.:%\[\]-]+", target) or target.startswith("-"):
        raise ValueError("SSH 目标格式无效")
    config = args.ssh_config
    course_ssh = os.environ.get("GNS3_COURSE_SSH_DIR")
    if course_ssh and not config and not args.ssh:
        directory = Path(course_ssh).resolve()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        config = directory / "config"
        if not config.exists():
            with config.open("x", encoding="utf-8") as stream:
                stream.write(
                    "Host *\n    IdentitiesOnly yes\n"
                    f'    IdentityFile "{directory.as_posix()}/id_ed25519"\n'
                    f'    UserKnownHostsFile "{directory.as_posix()}/known_hosts"\n'
                    "    GlobalKnownHostsFile none\n"
                )
    options = ["-F", str(config)] if config else []
    return ["ssh", *options, "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", target]


def _ssh_identity(command):
    settings = subprocess.run([*command[:-1], "-G", command[-1]], check=True,
                              capture_output=True, text=True, errors="replace", timeout=15)
    fields = [line.split(maxsplit=1) for line in settings.stdout.splitlines()]
    user = next((parts[1] for parts in fields if len(parts) == 2 and parts[0] == "user"), None)
    keys = [Path(parts[1]).expanduser() for parts in fields if len(parts) == 2
            and parts[0] == "identityfile" and parts[1] != "none" and "%" not in parts[1]]
    if not user or not keys:
        raise ValueError("无法确定 SSH 账号和私钥，请检查 OpenSSH 的 User 和 IdentityFile")
    key = next((key for key in keys if key.is_file()),
               next((key for key in keys if key.name == "id_ed25519"), keys[0]))
    return user, key.resolve()


def _ssh_initializer_command(command):
    user, key = _ssh_identity(command)
    host = command[-1].rsplit("@", 1)[-1]
    initializer = ["powershell.exe", "-NoProfile", "-File", str(ROOT / "initialize_vm_ssh.ps1"),
                   "-VmHost", host, "-User", user, "-KeyPath", str(key)]
    if "-F" in command[:-1]:
        initializer.extend(["-SshConfig", command[command.index("-F") + 1]])
    return initializer


def ensure_docker_ssh(command):
    """Check SSH before downloading archives and recover only first-use authentication failures."""
    if command == []:
        try:
            subprocess.run(["docker", "--host", "unix:///var/run/docker.sock", "image", "ls", "--quiet"],
                           check=True, stdout=subprocess.DEVNULL, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("请检查 Docker 服务及当前用户对本机 Docker 的权限") from exc
        return
    probe = [*command[:-1], "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no",
             command[-1], "docker image ls --quiet"]
    result = subprocess.run(probe, stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, errors="replace", timeout=30)
    if result.returncode == 0:
        return
    detail = result.stderr.strip() or f"退出码 {result.returncode}"
    recoverable = result.returncode == 255 and re.search(
        r"^No [A-Z0-9-]+ host key is known for .+ and you have requested strict checking\."
        r"|^.*: Permission denied \((?:publickey|password|keyboard-interactive)[^\r\n]*\)\.$",
        detail, flags=re.MULTILINE,
    )
    if not recoverable or "REMOTE HOST IDENTIFICATION HAS CHANGED" in detail or "POSSIBLE DNS SPOOFING" in detail:
        raise ValueError(f"SSH / Docker 预检失败 ({command[-1]}): {detail}")
    if not sys.stdin.isatty():
        raise ValueError(f"SSH 需要首次初始化 ({command[-1]}): {detail}。"
                         "请在交互式终端重新运行 build。")

    print(f"[ssh] {command[-1]} 需要初始化。请按提示核对主机指纹并登录。", flush=True)
    try:
        if sys.platform == "win32":
            initialized = subprocess.run(_ssh_initializer_command(command), check=False)
        else:
            initialized = _initialize_posix_ssh(command)
    except KeyboardInterrupt:
        raise ValueError("用户已取消 SSH 初始化") from None
    if initialized.returncode:
        raise ValueError(f"SSH 初始化未完成 ({command[-1]})，退出码 {initialized.returncode}")
    result = subprocess.run(probe, stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, errors="replace", timeout=30)
    if result.returncode:
        raise ValueError(f"SSH 初始化后预检仍未通过 ({command[-1]}): {result.stderr.strip()}")
    print(f"[ssh] {command[-1]} 已验证，继续准备课程镜像。", flush=True)


def _initialize_posix_ssh(command):
    """Install a public key via interactive system OpenSSH on Linux and macOS."""
    import shlex

    user, key = _ssh_identity(command)
    public_key = Path(str(key) + ".pub")
    if not key.exists():
        if public_key.exists():
            raise ValueError(f"缺少与 {public_key} 配套的私钥")
        key.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        subprocess.run(["ssh-keygen", "-t", "ed25519", "-f", str(key), "-C", "gns3-course"], check=True)
    if public_key.exists():
        public = public_key.read_text(encoding="utf-8").strip()
    else:
        public = subprocess.check_output(["ssh-keygen", "-y", "-f", str(key)], text=True).strip()
    fields = public.split()
    if len(fields) < 2 or not re.fullmatch(r"[A-Za-z0-9+/]+=*", fields[1]):
        raise ValueError("无效的 SSH 公钥")
    entry = shlex.quote(" ".join(fields[:2]))
    install_key = (
        "umask 077 && mkdir -p ~/.ssh && chmod 700 ~/.ssh && "
        "touch ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys && "
        f"(grep -Fq -- {entry} ~/.ssh/authorized_keys || printf '%s\\n' {entry} >> ~/.ssh/authorized_keys)"
    )
    if user == "gns3":
        print("请输入 VM 账号密码。官方 GNS3 VM 的默认账号和密码都是 gns3。", flush=True)
    interactive = ["BatchMode=no" if arg == "BatchMode=yes" else arg for arg in command]
    return subprocess.run([*interactive[:-1], "-o", "StrictHostKeyChecking=ask",
                           interactive[-1], install_key], check=False)


def docker_command(ssh, *args):
    if ssh == []:
        return ["docker", "--host", "unix:///var/run/docker.sock", "image", *args]
    import shlex
    return [*ssh, shlex.join(["docker", "image", *args])]


def docker_ids(ssh, api, required):
    result = subprocess.run(
        docker_command(ssh, "ls", "--no-trunc", "--format", "{{.Repository}}:{{.Tag}} {{.ID}}"),
        check=True, capture_output=True, text=True, timeout=60,
    )
    installed = dict(line.split() for line in result.stdout.splitlines() if line.strip())
    if installed.keys() & required != api.images() & required:
        raise ValueError("SSH 与 GNS3 compute 的课程镜像清单不一致，请核对目标 VM")
    return installed


class LocalImportController:
    def __init__(self, server, compute_id, user):
        self.server = server.rstrip("/")
        self.compute_id = compute_id
        self.session = controller_session(server)
        if user:
            self.session.auth = (user, getpass.getpass("GNS3 API password: "))

    def request(self, method, path, payload=None):
        response = self.session.request(method, self.server + path, json=payload, timeout=(10, 60))
        response.raise_for_status()
        return response.json() if response.content else None

    def get(self, path):
        return self.request("GET", path)

    def images(self):
        return {row["image"] for row in self.get(image_list_path(self, "docker"))}

    def templates(self):
        return self.get("/templates")

    def create(self, spec):
        self.request("POST", "/templates", spec)

    def upload(self, kind, filename, path):
        endpoint = f"{self.server}{image_list_path(self, kind)}/{quote(filename, safe='')}"
        with path.open("rb") as stream:
            response = self.session.post(endpoint, data=stream, timeout=(10, 600))
        response.raise_for_status()

    def boot_qemu(self, project, spec, options):
        node_fields = ("name", "compute_id", "console_type", "console_auto_start", "symbol")
        ignored = (*node_fields, "template_type", "category", "usage", "default_name_format")
        node = self.request("POST", f"{project}/nodes", {
            **{key: spec[key] for key in node_fields},
            "node_type": "qemu",
            "properties": {**{key: value for key, value in spec.items() if key not in ignored},
                           "options": options},
        })
        path = f"{project}/nodes/{node['node_id']}"
        try:
            self.request("POST", f"{path}/start")
            for _ in range(20):
                status = self.get(path)
                if status["status"] == "started" and status.get("command_line"):
                    return status["command_line"]
                time.sleep(0.25)
            raise ValueError(f"{spec['name']}: 未能取得运行中的 QEMU 节点和启动命令")
        finally:
            self.request("DELETE", path)


def install_images(api, ssh, specs, files, archives):
    to_upload = pending_files(api, files)
    required = {spec["image"] for spec in specs if spec["template_type"] == "docker"}
    to_load = pending_archives(archives, docker_ids(ssh, api, required)) if archives else []

    for kind, filename in to_upload:
        if files[kind, filename][0] is None:
            raise ValueError(f"目标 compute 上的镜像已变化，请重试: {filename}")
        print(f"[upload] {kind}: {filename}", flush=True)
        api.upload(kind, filename, files[kind, filename][0])
    if to_upload and pending_files(api, files):
        raise ValueError("上传后目标 compute 仍缺少设备镜像")
    for path in to_load:
        print(f"[load] {path}", flush=True)
        with path.open("rb") as stream:
            subprocess.run(docker_command(ssh, "load"), stdin=stream, check=True, timeout=1800)
    if to_load and pending_archives(archives, docker_ids(ssh, api, required)):
        raise ValueError("加载后目标 compute 仍缺少 Docker 镜像")
    return to_upload, to_load


def install(api, ssh, specs, files, archives, builtins, *, reuse_ready=False):
    rows = api.templates()
    for name, kind in builtins.items():
        if not any(row["name"] == name and row["template_type"] == kind and row["builtin"] for row in rows):
            raise ValueError(f"缺少 GNS3 内置模板: {name}")
    by_name = {row["name"]: row for row in rows}
    qemu = [spec for spec in specs if spec["template_type"] == "qemu"]
    for spec in specs:
        if spec["template_type"] != "qemu":
            matching_template(spec, rows)
    kvm = False
    if qemu:
        prepare_qemu(api, qemu, rows)
        endpoint = f"/computes/{quote(api.compute_id, safe='')}/qemu/capabilities"
        kvm = "x86_64" in api.get(endpoint)["kvm"]
    to_upload, to_load = install_images(api, ssh, specs, files, archives)

    probe = []
    for spec in qemu:
        existing = by_name.get(spec["name"])
        if reuse_ready and existing and not kvm and existing["options"] == tcg_options(spec["options"]):
            spec["options"] = existing["options"]
        else:
            probe.append(spec)
    if probe:
        project = api.request("POST", "/projects", {"name": f"Course QEMU probe {uuid4()}"})
        path = f"/projects/{project['project_id']}"
        try:
            for spec in probe:
                spec["options"] = verify_qemu(api, path, spec, kvm=kvm)
        finally:
            api.request("DELETE", path)

    created = updated = 0
    for spec in specs:
        existing = by_name.get(spec["name"])
        if existing is None:
            try:
                api.create(spec)
            except requests.RequestException:
                if not matching_template(spec, api.templates()):
                    raise
            print(f"[created] {spec['name']}", flush=True)
            created += 1
        elif spec["template_type"] == "qemu":
            changes = {key: spec[key] for key in ("qemu_path", "options") if existing[key] != spec[key]}
            if changes:
                api.request("PUT", f"/templates/{existing['template_id']}", changes)
                print(f"[updated] {spec['name']}", flush=True)
                updated += 1
    rows = api.templates()
    if not all(matching_template(spec, rows) for spec in specs):
        raise ValueError("注册后部分模板未能读回")
    print(
        f"新增模板 {created}，更新模板 {updated}，复用模板 {len(specs) - created - updated}，"
        f"内置模板 {len(builtins)}，上传设备文件 {len(to_upload)}，加载 Docker 归档 {len(to_load)}"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image-dir", required=True, type=Path, help="QEMU、Dynamips 文件所在目录，递归查找")
    parser.add_argument("--docker-archive", default=[], type=Path, action="append",
                        help="docker image save 生成的 .tar 或 .tar.gz，可重复指定")
    parser.add_argument("--stage", default=[], action="append", help="仅导入指定实验阶段，例如 lab1-start，可重复指定")
    parser.add_argument("--server", default="http://127.0.0.1:3080/v2")
    parser.add_argument("--compute-id", default="vm")
    parser.add_argument("--api-user")
    parser.add_argument("--ssh", help="例如 gns3@192.168.56.102")
    parser.add_argument("--ssh-config", type=Path)
    parser.add_argument("--dry-run", action="store_true", help="校验本地文件与标签清单，无需连接 GNS3")
    args = parser.parse_args()

    specs, required_files, builtins = course_specs(args.compute_id, args.stage)
    required_tags = {spec["image"] for spec in specs if spec["template_type"] == "docker"}
    files = local_files(args.image_dir, required_files)
    archives = {path: archive_tags(path) for path in dict.fromkeys(args.docker_archive)}
    tags = {}
    for archive in archives.values():
        for tag, image_id in archive.items():
            if tags.setdefault(tag, image_id) != image_id:
                raise ValueError(f"多个归档提供了不同版本的镜像: {tag}")
    if tags.keys() != required_tags:
        raise ValueError(f"Docker 归档标签与课程清单不一致；缺少 {sorted(required_tags - tags.keys())}；"
                         f"额外 {sorted(tags.keys() - required_tags)}")
    if args.dry_run:
        print(f"本地清单: {len(files)} 个设备文件、{len(tags)} 个 Docker 标签、{len(specs)} 个课程模板")
        return

    api = LocalImportController(args.server, args.compute_id, args.api_user)
    compute = next((row for row in api.get("/computes") if row["compute_id"] == args.compute_id), None)
    if not compute or not compute["connected"]:
        raise ValueError(f"compute {args.compute_id} 未连接")
    ssh = ssh_command(args, compute) if required_tags else None
    install(api, ssh, specs, files, archives, builtins)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        sys.exit(f"[error] SSH / Docker 返回 {exc.returncode}: {(exc.stderr or '').strip()}")
    except requests.HTTPError as exc:
        sys.exit(f"[error] {exc}\n{exc.response.text.strip()}")
    except (ValueError, KeyError, OSError, requests.RequestException, subprocess.SubprocessError, tarfile.TarError) as exc:
        sys.exit(f"[error] {exc}")
