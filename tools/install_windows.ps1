#Requires -Version 5.1
<#
.SYNOPSIS
独立检查、准备或安装课程使用的 Windows x64 软件。默认只检查。
.EXAMPLE
.\tools\install_windows.ps1
.EXAMPLE
.\tools\install_windows.ps1 -Mode Prepare -Component GNS3 -SourceDir D:\packages
.EXAMPLE
.\tools\install_windows.ps1 -Mode Install -BaseUrl http://server/installers/windows
.EXAMPLE
.\tools\install_windows.ps1 -Mode Install -Component GNS3 -SourceDir D:\packages
.NOTES
GNS3 始终使用官方图形向导。请在 Tools 中保留 Npcap 和 Wireshark，并完成许可确认。
2.2.54 向导内置 Npcap 1.78，新装 Wireshark 4.4.6 需要联网。脚本不单独获取这两个组件。
-Interactive 仅用于让其余安装程序也显示界面。
Prepare 指定组件时即使已安装也会校验对应安装包。未指定组件时只准备缺项。
Install 仅安装缺失项，不自动提权或重启。安装需要管理员权限。
退出码 0 成功，1 错误，2 缺少软件，3010 需要重启后重试。
#>
[CmdletBinding()]
param(
    [ValidateSet('Check','Prepare','Install')][string]$Mode = 'Check',
    [ValidateSet('GNS3','VirtualBox','VCRedist','OpenSSH')][string[]]$Component,
    [string]$SourceDir,
    [uri]$BaseUrl,
    [string]$CacheDir = (Join-Path $env:LOCALAPPDATA 'GNS3Course\cache\installers'),
    [switch]$Interactive
)
$ErrorActionPreference = 'Stop'

# GNS3 matches the course OVA.
# Remaining hashes are from the corresponding x64
# Microsoft winget-pkgs manifests. Never accept checksums from the download host.
$packages = [ordered]@{
    VCRedist = @{
        File = 'VC_redist.x64.exe'
        Hash = '9C02C9ED120F671B900E6B9471D890E3B2414117A7E53F4AE2E855466FA2B7C9'
        Switches = '/install /quiet /norestart'
    }
    VirtualBox = @{
        File = 'VirtualBox-7.2.22-175245-Win.exe'
        Hash = 'AFD0FF1656CBE04ED88CE619594AE021419D97CCE89FA9BDC443E9A963F1713F'
        Switches = '--silent -msiparams REBOOT=ReallySuppress'
    }
    GNS3 = @{
        File = 'GNS3-2.2.54-all-in-one.exe'
        Hash = '99F365FEC79627BFB4FF77F3C15878F23C1300447A9741B1BAD05FBC99E5DB61'
        Wizard = $true
    }
}

function Get-CourseRegistryValue($Key,$Name) {
    foreach ($prefix in 'HKLM:\SOFTWARE','HKLM:\SOFTWARE\WOW6432Node') {
        $item = Get-ItemProperty -LiteralPath "$prefix\$Key" -Name $Name -ErrorAction SilentlyContinue
        if ($item.$Name) { return $item.$Name }
    }
}

function Find-CourseProgram($File,$Directories) {
    foreach ($dir in $Directories) {
        if (!$dir) { continue }
        $path = Join-Path $dir $File
        if (Test-Path -LiteralPath $path -PathType Leaf) { return $path }
    }
    $app = Get-Command $File -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    return $app.Source
}

function Get-CourseNpcap {
    if (!(Test-Path 'HKLM:\SYSTEM\CurrentControlSet\Services\npcap')) { return }
    if ($PSVersionTable.PSEdition -eq 'Desktop') { Add-Type -AssemblyName System.ServiceProcess }
    $service = [System.ServiceProcess.ServiceController]::new('npcap')
    try {
        $dll = "$env:SystemRoot\System32\Npcap\wpcap.dll"
        if ($service.Status -eq 'Running' -and (Test-Path -LiteralPath $dll -PathType Leaf)) {
            return $dll
        }
        Write-Warning "Npcap 服务状态为 $($service.Status)，请检查驱动和 wpcap.dll，必要时重启。"
    } finally {
        $service.Dispose()
    }
}

function Get-CourseSoftware {
    $uninstall = 'Microsoft\Windows\CurrentVersion\Uninstall'
    $gnsDir = Get-CourseRegistryValue "$uninstall\GNS3" 'UninstallString'
    if ($gnsDir) { $gnsDir = Split-Path -Parent $gnsDir.Trim('"') }
    $gns = Find-CourseProgram 'gns3.exe' @($gnsDir,"$env:ProgramFiles\GNS3")
    $gnsVersion = Get-CourseRegistryValue "$uninstall\GNS3" 'DisplayVersion'
    $gnsIssue = $null
    if ($gns) {
        $gnsVersion = (Get-Item -LiteralPath $gns).VersionInfo.FileVersion
        if ($gnsVersion -notmatch '^2\.2\.54(\.|$)' -or
            !(Test-Path -LiteralPath (Join-Path (Split-Path $gns) 'gns3server.exe') -PathType Leaf)) {
            $gnsIssue = "已有 GNS3 $gnsVersion 与课程版本 2.2.54 不匹配或缺少 gns3server.exe。请检查安装，脚本不会覆盖。"
        }
    } elseif ($gnsVersion) {
        $gnsIssue = "发现 GNS3 $gnsVersion 注册记录但找不到程序，请先修复安装。"
    }
    $wsDir = Get-CourseRegistryValue "$uninstall\Wireshark" 'InstallLocation'
    $vbDir = Get-CourseRegistryValue 'Oracle\VirtualBox' 'InstallDir'
    $vmDir = Get-CourseRegistryValue 'VMware, Inc.\VMware Workstation' 'InstallPath'
    $vmrun = Find-CourseProgram 'vmrun.exe' @($vmDir,"${env:ProgramFiles(x86)}\VMware\VMware Workstation","$env:ProgramFiles\VMware\VMware Workstation")
    $ovf = $null
    if ($vmrun) { $ovf = Find-CourseProgram 'ovftool.exe' @((Join-Path (Split-Path $vmrun) 'OVFTool')) }
    $vc = Get-CourseRegistryValue 'Microsoft\VisualStudio\14.0\VC\Runtimes\x64' 'Version'
    $vcReady = (Get-CourseRegistryValue 'Microsoft\VisualStudio\14.0\VC\Runtimes\x64' 'Installed') -eq 1
    if (!$vcReady -or !$vc -or [version]$vc.TrimStart('v') -lt [version]'14.30') { $vc = $null }
    $npcap = if (!$Component -or $Component -contains 'GNS3') { Get-CourseNpcap }
    return @{
        Npcap = $npcap
        GNS3 = $gns
        GNS3Issue = $gnsIssue
        Wireshark = Find-CourseProgram 'Wireshark.exe' @($wsDir,"$env:ProgramFiles\Wireshark")
        VirtualBox = Find-CourseProgram 'VBoxManage.exe' @($vbDir,"$env:ProgramFiles\Oracle\VirtualBox")
        VMware = $vmrun
        OVFTool = $ovf
        VCRedist = $vc
        OpenSSH = Find-CourseProgram 'ssh.exe' @("$env:SystemRoot\System32\OpenSSH")
        Keygen = Find-CourseProgram 'ssh-keygen.exe' @("$env:SystemRoot\System32\OpenSSH")
    }
}

function Get-MissingGnsComponents($Inventory) {
    foreach ($tool in 'GNS3','Wireshark','Npcap') {
        if (!$Inventory[$tool]) { $tool }
    }
}

function Get-CoursePlan($Inventory) {
    $wanted = @($Component)
    if (!$Component) {
        $wanted = @('GNS3','OpenSSH')
        if ($Inventory.VMware -and $Inventory.OVFTool) {
            Write-Host "[VMware] 复用 $($Inventory.VMware) 和 OVF Tool"
        } else {
            $wanted += 'VirtualBox'
        }
    }
    if ($wanted -contains 'VirtualBox' -and !$Inventory.VirtualBox) { $wanted += 'VCRedist' }
    foreach ($name in @($packages.Keys) + 'OpenSSH') {
        if ($name -notin $wanted) { continue }
        if ($name -eq 'GNS3' -and $Inventory.GNS3Issue -and $Mode -ne 'Prepare') {
            throw $Inventory.GNS3Issue
        }
        $present = $Inventory[$name] -and ($name -ne 'OpenSSH' -or $Inventory.Keygen)
        if ($name -eq 'GNS3') {
            $missing = @(Get-MissingGnsComponents $Inventory)
            if ($missing.Count) { Write-Host "[缺失] $($missing -join ', ')" }
            else { Write-Host "[OK] GNS3、Wireshark、Npcap" }
            if ($missing.Count -or ($Mode -eq 'Prepare' -and $Component -contains 'GNS3')) { $name }
            continue
        }
        if ($present) { Write-Host "[OK] $name $($Inventory[$name])" }
        else { Write-Host "[缺失] $name" }
        if (!$present -or ($Mode -eq 'Prepare' -and $Component -contains $name -and $name -ne 'OpenSSH')) {
            $name
        }
    }
}

function Assert-CourseInstaller($Path,$Package) {
    $stream = [IO.File]::OpenRead((Get-Item -LiteralPath $Path).FullName)
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $hash = [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-','')
    } finally {
        $sha.Dispose()
        $stream.Dispose()
    }
    if ($hash -ne $Package.Hash) {
        throw "SHA-256 不匹配，停止使用 $Path"
    }
}

function Get-CourseInstaller($Package) {
    $file = $Package.File
    if ($SourceDir) {
        $local = Join-Path $SourceDir $file
        if (Test-Path -LiteralPath $local -PathType Leaf) {
            Assert-CourseInstaller $local $Package
            return (Get-Item -LiteralPath $local).FullName
        }
    }
    $path = Join-Path $CacheDir $file
    if (Test-Path -LiteralPath $path -PathType Leaf) {
        Assert-CourseInstaller $path $Package
        return (Get-Item -LiteralPath $path).FullName
    }
    if (!$BaseUrl) { throw "缺少 $file，请指定 -SourceDir 或 -BaseUrl 安装包目录。" }
    if (!$BaseUrl.IsAbsoluteUri -or $BaseUrl.Scheme -notin 'http','https' -or
        $BaseUrl.UserInfo -or $BaseUrl.Query -or $BaseUrl.Fragment) { throw '请提供 HTTP(S) 安装包目录地址' }
    $url = $BaseUrl.AbsoluteUri.TrimEnd('/') + '/' + $file
    New-Item -ItemType Directory -Force -Path $CacheDir | Out-Null
    $tempFile = "$path.$([guid]::NewGuid()).part"
    try {
        Write-Host "[下载] $url"
        $ProgressPreference = 'SilentlyContinue'
        Invoke-WebRequest -UseBasicParsing -Uri $url -MaximumRedirection 0 -TimeoutSec 900 -OutFile $tempFile
        Assert-CourseInstaller $tempFile $Package
        [IO.File]::Move($ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($tempFile),
                        $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($path))
    } finally {
        if (Test-Path -LiteralPath $tempFile) { Remove-Item -LiteralPath $tempFile }
    }
    return (Get-Item -LiteralPath $path).FullName
}

function Test-CourseAdmin {
    $user = [Security.Principal.WindowsIdentity]::GetCurrent()
    return ([Security.Principal.WindowsPrincipal]::new($user)).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Invoke-CourseInstaller($Path,$Package) {
    Assert-CourseInstaller $Path $Package
    $params = @{ FilePath=$Path; Wait=$true; PassThru=$true }
    if ($Package.Wizard) {
        Write-Host '[GNS3] 请在安装向导中选择 GNS3 Desktop，并在 Tools 中保留 Wireshark 和 Npcap，完成各组件的许可确认。'
        Write-Host '[GNS3] 安装包内置 Npcap 1.78。向导需联网下载 Wireshark 4.4.6，下载失败请检查网络并重试。'
        Write-Host '[GNS3] 完成时请取消勾选 Start GNS3，以便立即复查。'
        # -Wait also waits for the browser spawned by the finish page.
        $wizard = Start-Process -FilePath $Path -PassThru
        try {
            $null = $wizard.Handle
            $wizard.WaitForExit()
            return $wizard.ExitCode
        } finally {
            $wizard.Dispose()
        }
    } elseif (!$Interactive) { $params.ArgumentList = $Package.Switches }
    return (Start-Process @params).ExitCode
}

function Invoke-CourseSetup {
    if (![Environment]::Is64BitProcess -or $env:PROCESSOR_ARCHITECTURE -ne 'AMD64') {
        throw '请使用 Windows x64 的 64 位 PowerShell'
    }
    $plan = @(Get-CoursePlan (Get-CourseSoftware))
    if (!$plan.Count) { return 0 }
    if ($plan -contains 'OpenSSH') {
        Write-Warning '请从 Windows 可选功能安装 OpenSSH 客户端，确保 ssh.exe 和 ssh-keygen.exe 可用，再重新运行。'
    }
    if ($Mode -eq 'Check') { return 2 }
    if ($Mode -eq 'Install' -and ($plan | Where-Object { $_ -ne 'OpenSSH' }) -and !(Test-CourseAdmin)) {
        throw '安装软件需要管理员权限。请在管理员 PowerShell 中重新运行，脚本不会自动提权。'
    }
    $files = [ordered]@{}
    foreach ($name in $plan) {
        if ($name -eq 'OpenSSH') { continue }
        $files[$name] = Get-CourseInstaller $packages[$name]
        Write-Host "[已校验] $($files[$name])"
    }
    if ($Mode -eq 'Install') {
        foreach ($name in $files.Keys) {
            $inventory = Get-CourseSoftware
            if ($name -eq 'GNS3' -and $inventory.GNS3Issue) { throw $inventory.GNS3Issue }
            if ($name -eq 'GNS3') {
                if (!(Get-MissingGnsComponents $inventory)) { continue }
                if ($inventory.GNS3) { Write-Warning '已有 GNS3，向导可能提示重新安装。请确认保留现有配置。' }
            } elseif ($inventory[$name]) { continue }
            Write-Host "[安装] $name"
            $code = Invoke-CourseInstaller $files[$name] $packages[$name]
            if ($name -eq 'GNS3' -and $code -eq 1) { throw 'GNS3 安装向导已取消或中止。' }
            if ($code -in 3010,1641) { Write-Warning '安装程序请求重启，请重启后再次运行。'; return 3010 }
            if ($code -ne 0) { throw "$name 安装失败，退出码 $code" }
            $after = Get-CourseSoftware
            if ($name -eq 'GNS3') {
                if ($after.GNS3Issue) { throw $after.GNS3Issue }
                $missing = @(Get-MissingGnsComponents $after)
                if ($missing.Count) {
                    Write-Warning "安装未完成，缺少或未就绪的组件有 $($missing -join ', ')。请检查网络和 Tools 选项，如提示重启请先重启。"
                    return 2
                }
                Write-Host '[OK] GNS3、Wireshark、Npcap 复查通过'
            } elseif (!$after[$name]) {
                throw "$name 安装后复查失败，请检查安装日志，必要时使用 -Interactive。"
            }
        }
    }
    if ($plan -contains 'OpenSSH') { return 2 }
    return 0
}

if ($MyInvocation.InvocationName -ne '.') {
    try { exit (Invoke-CourseSetup) }
    catch { [Console]::Error.WriteLine("[ERROR] $($_.Exception.Message)"); exit 1 }
}
