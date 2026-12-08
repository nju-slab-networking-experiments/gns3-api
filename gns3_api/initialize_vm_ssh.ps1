param(
    [string]$Server = 'http://127.0.0.1:3080/v2',
    [string]$ComputeId = 'vm',
    [string]$VmHost,
    [ValidatePattern('^[a-zA-Z_][a-zA-Z0-9_-]*$')]
    [string]$User = 'gns3',
    [string]$KeyPath = (Join-Path $env:USERPROFILE '.ssh/id_ed25519'),
    [string]$SshConfig
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

try {
    $ssh = (Get-Command ssh.exe -ErrorAction Stop).Source
    $keygen = (Get-Command ssh-keygen.exe -ErrorAction Stop).Source

    if (!$VmHost) {
        $serverUri = [uri]$Server
        if (!$serverUri.IsAbsoluteUri -or $serverUri.Scheme -notin @('http', 'https')) {
            throw '请通过 -Server 给出 GNS3 控制器的完整 HTTP(S) 地址，例如 http://127.0.0.1:3080/v2。'
        }
        try {
            $computes = Invoke-RestMethod -Uri ($Server.TrimEnd('/') + '/computes') -TimeoutSec 8 -UseBasicParsing
        }
        catch {
            throw "读取 GNS3 控制器失败。请先启动 GNS3 和 VM，或通过 -VmHost 指定 VM 地址。$($_.Exception.Message)"
        }
        $compute = $computes | Where-Object compute_id -eq $ComputeId | Select-Object -First 1
        if (!$compute -or !$compute.connected) {
            throw "计算节点 $ComputeId 未连接。请在 GNS3 中启动目标 VM，或通过 -VmHost 指定 VM 地址。"
        }
        $VmHost = $compute.host
        if (!$VmHost -or $VmHost -in @('localhost', '127.0.0.1', '::1')) {
            $VmHost = $serverUri.DnsSafeHost
        }
    }
    if ($VmHost -notmatch '^[a-zA-Z0-9:][a-zA-Z0-9.:%_-]*$') {
        throw 'VM 地址格式无效。请通过 -VmHost 给出地址或 OpenSSH 主机别名。'
    }

    $target = "$User@$VmHost"
    $sshOptions = @('-T', '-o', 'ConnectTimeout=10')
    if ($SshConfig) {
        $sshOptions = @('-F', (Resolve-Path -LiteralPath $SshConfig).Path) + $sshOptions
    }
    $batchOptions = @('-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes')
    $dockerCheck = 'docker image ls --quiet >/dev/null'

    & $ssh -q @sshOptions @batchOptions $target 'true'
    if ($LASTEXITCODE -ne 0) {
        $KeyPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($KeyPath)
        $publicKey = "$KeyPath.pub"
        if (!(Test-Path -LiteralPath $KeyPath -PathType Leaf)) {
            if (Test-Path -LiteralPath $publicKey) {
                throw "已存在公钥 $publicKey，但找不到私钥。请恢复匹配的私钥，或用 -KeyPath 选择其他路径。"
            }
            New-Item -ItemType Directory -Path (Split-Path -Parent $KeyPath) -Force | Out-Null
            Write-Host "生成本机 SSH 密钥 $KeyPath。接下来的 passphrase 是私钥保护口令，可以留空。"
            Write-Host '如果设置了私钥口令，请将密钥加入 ssh-agent 供构建脚本使用。'
            & $keygen -t ed25519 -f $KeyPath -C 'gns3-course'
            if ($LASTEXITCODE -ne 0) { throw 'SSH 密钥生成失败。' }
        }
        if (!(Test-Path -LiteralPath $publicKey -PathType Leaf)) {
            $derivedKey = & $keygen -y -f $KeyPath
            if ($LASTEXITCODE -ne 0) { throw "无法从 $KeyPath 读取公钥。" }
            $derivedKey | Set-Content -LiteralPath $publicKey -Encoding ASCII
        }
        $keyText = (Get-Content -LiteralPath $publicKey -Raw).Trim()
        if ($keyText -notmatch '^(?<key>(?:ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)) [A-Za-z0-9+/]+={0,2})(?:[ \t]+[^\r\n]*)?$') {
            throw "公钥文件格式无效或密钥类型不受支持：$publicKey"
        }
        $key = $Matches['key']
        $installKey = "umask 077 && mkdir -p ~/.ssh && chmod 700 ~/.ssh && " +
            "touch ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys && " +
            "(grep -Fq -- '$key' ~/.ssh/authorized_keys || " +
            "printf '%s\n' '$key gns3-course' >> ~/.ssh/authorized_keys)"

        Write-Host "准备向 $target 安装公钥。首次连接时请与 VM 控制台核对主机指纹，再按 SSH 提示登录。"
        Write-Host '如果出现 password 提示，请输入 VM 账号的登录密码。'
        if ($User -eq 'gns3') {
            Write-Host '官方 GNS3 VM 的默认账号和密码都是 gns3。如果密码已改过，请输入修改后的密码。'
        }
        & $ssh @sshOptions -o BatchMode=no -o StrictHostKeyChecking=ask $target $installKey
        if ($LASTEXITCODE -ne 0) { throw '安装公钥失败。请核对 VM 账号及 SSH 登录方式。' }

        & $ssh @sshOptions @batchOptions $target 'true'
        if ($LASTEXITCODE -ne 0) {
            throw '公钥已写入，但免交互登录失败。请检查默认 SSH 是否会选择该私钥，有口令的私钥需加入 ssh-agent。'
        }
    }
    & $ssh @sshOptions @batchOptions $target $dockerCheck
    if ($LASTEXITCODE -ne 0) { throw "SSH 登录成功，但 $User 无法访问 VM 的 Docker。" }

    Write-Host "已验证 $target 可以免交互登录并访问 Docker。"
}
catch {
    Write-Error -Message $_.Exception.Message -ErrorAction Continue
    exit 1
}
