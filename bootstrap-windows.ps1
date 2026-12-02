#requires -Version 5.1
[CmdletBinding()]
param(
    [switch]$CheckOnly
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$BootstrapRoot = Join-Path $ProjectRoot '.bootstrap'
$DownloadsDir = Join-Path $BootstrapRoot 'downloads'
$PythonVersion = '3.12.10'
$PythonInstallDir = Join-Path $BootstrapRoot "python-$PythonVersion-amd64"
$PythonDownloadBase = 'https://www.python.org/ftp/python'
$NodeIndexUrl = 'https://nodejs.org/dist/index.json'

Set-Location -LiteralPath $ProjectRoot
$env:PYTHONUTF8 = '1'

function New-Directory {
    param([Parameter(Mandatory = $true)][string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) {
        New-Item -ItemType Directory -Path $Path -Force | Out-Null
    }
}

function Write-Step {
    param([Parameter(Mandatory = $true)][string]$Message)
    Write-Host "[启动引导] $Message"
}

function Get-UsablePython {
    param([string]$Candidate)

    if ([string]::IsNullOrWhiteSpace($Candidate)) {
        return $null
    }
    if (-not (Test-Path -LiteralPath $Candidate -PathType Leaf)) {
        return $null
    }

    try {
        $actualOutput = & $Candidate -c "import sys; print(sys.executable)" 2>$null
        if ($LASTEXITCODE -ne 0) {
            return $null
        }
        $versionOutput = & $Candidate -c "import sys; print(str(sys.version_info[0]) + '.' + str(sys.version_info[1]))" 2>$null
        if ($LASTEXITCODE -ne 0) {
            return $null
        }

        $parts = ([string]$versionOutput).Trim().Split('.')
        if ($parts.Length -lt 2) {
            return $null
        }
        $major = [int]$parts[0]
        $minor = [int]$parts[1]
        if ($major -lt 3 -or ($major -eq 3 -and $minor -lt 10)) {
            return $null
        }

        $actualPath = ([string]$actualOutput).Trim()
        if ([string]::IsNullOrWhiteSpace($actualPath) -or -not (Test-Path -LiteralPath $actualPath -PathType Leaf)) {
            return $null
        }
        return $actualPath
    }
    catch {
        return $null
    }
}

function Resolve-ExistingPython {
    $projectPython = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
    $found = Get-UsablePython $projectPython
    if ($found) {
        return $found
    }

    $bootstrapPython = Join-Path $PythonInstallDir 'python.exe'
    $found = Get-UsablePython $bootstrapPython
    if ($found) {
        return $found
    }

    $pathPython = Get-Command python.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($pathPython) {
        $found = Get-UsablePython $pathPython.Source
        if ($found) {
            return $found
        }
    }

    $pyLauncher = Get-Command py.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($pyLauncher) {
        try {
            $actualOutput = & $pyLauncher.Source -3 -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0) {
                $found = Get-UsablePython ([string]$actualOutput).Trim()
                if ($found) {
                    return $found
                }
            }
        }
        catch {
            # 继续检查常见安装目录。
        }
    }

    $patterns = @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python3*\python.exe'),
        (Join-Path $env:ProgramFiles 'Python3*\python.exe')
    )
    foreach ($pattern in $patterns) {
        if ([string]::IsNullOrWhiteSpace($pattern)) {
            continue
        }
        $candidates = Get-ChildItem -Path $pattern -File -ErrorAction SilentlyContinue |
            Sort-Object -Property FullName -Descending
        foreach ($candidate in $candidates) {
            $found = Get-UsablePython $candidate.FullName
            if ($found) {
                return $found
            }
        }
    }

    return $null
}

function Invoke-Download {
    param(
        [Parameter(Mandatory = $true)][string]$Uri,
        [Parameter(Mandatory = $true)][string]$Destination
    )

    New-Directory (Split-Path -Parent $Destination)
    Write-Step "正在下载 $Uri"
    try {
        Invoke-WebRequest -Uri $Uri -OutFile $Destination -UseBasicParsing -TimeoutSec 600
    }
    catch {
        if (Test-Path -LiteralPath $Destination) {
            Remove-Item -LiteralPath $Destination -Force -ErrorAction SilentlyContinue
        }
        throw ("下载失败：" + $Uri + [Environment]::NewLine + "请确认当前网络能访问该地址；公司代理环境请先设置 HTTPS_PROXY，或改用离线安装。详细错误：" + $_.Exception.Message)
    }
}

function Assert-PythonInstallerSignature {
    param([Parameter(Mandatory = $true)][string]$Installer)

    $signature = Get-AuthenticodeSignature -LiteralPath $Installer
    if ([string]$signature.Status -ne 'Valid') {
        throw ("Python 安装包数字签名无效，状态：" + [string]$signature.Status)
    }
    if (-not $signature.SignerCertificate -or $signature.SignerCertificate.Subject -notmatch 'Python Software Foundation') {
        throw "Python 安装包签名主体不是 Python Software Foundation，已拒绝执行。"
    }
}

function Install-BootstrapPython {
    if (-not [Environment]::Is64BitOperatingSystem) {
        throw "自动安装目前仅支持 64 位 Windows；请手工安装 Python 3.10+ 后重试。"
    }

    New-Directory $BootstrapRoot
    New-Directory $DownloadsDir
    $installer = Join-Path $DownloadsDir "python-$PythonVersion-amd64.exe"
    $installerUri = "$PythonDownloadBase/$PythonVersion/python-$PythonVersion-amd64.exe"

    if (-not (Test-Path -LiteralPath $installer -PathType Leaf)) {
        Invoke-Download -Uri $installerUri -Destination $installer
    }

    try {
        Assert-PythonInstallerSignature $installer
    }
    catch {
        Remove-Item -LiteralPath $installer -Force -ErrorAction SilentlyContinue
        Invoke-Download -Uri $installerUri -Destination $installer
        Assert-PythonInstallerSignature $installer
    }

    New-Directory $PythonInstallDir
    Write-Step "正在安装项目专用 Python $PythonVersion（无需管理员权限）..."
    $arguments = @(
        '/quiet',
        'InstallAllUsers=0',
        ('TargetDir="' + $PythonInstallDir + '"'),
        'Include_pip=1',
        'Include_test=0',
        'Include_doc=0',
        'Include_launcher=0',
        'InstallLauncherAllUsers=0',
        'PrependPath=0',
        'Shortcuts=0',
        'AssociateFiles=0',
        'CompileAll=0'
    )
    $process = Start-Process -FilePath $installer -ArgumentList $arguments -Wait -PassThru -WindowStyle Hidden
    if ($process.ExitCode -ne 0 -and $process.ExitCode -ne 3010) {
        throw ("Python 安装器退出码：" + $process.ExitCode + "。安装目录：" + $PythonInstallDir)
    }

    $python = Get-UsablePython (Join-Path $PythonInstallDir 'python.exe')
    if (-not $python) {
        throw ("Python 安装完成后仍无法运行：" + (Join-Path $PythonInstallDir 'python.exe'))
    }
    return $python
}

function Get-UsableNode {
    param([string]$Candidate)

    if ([string]::IsNullOrWhiteSpace($Candidate)) {
        return $null
    }
    if (-not (Test-Path -LiteralPath $Candidate -PathType Leaf)) {
        return $null
    }
    try {
        $version = & $Candidate --version 2>$null
        if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace([string]$version)) {
            return $null
        }
        return (Resolve-Path -LiteralPath $Candidate).Path
    }
    catch {
        return $null
    }
}

function Resolve-ExistingNode {
    $pathNode = Get-Command node.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($pathNode) {
        $found = Get-UsableNode $pathNode.Source
        if ($found) {
            return $found
        }
    }

    $nodePattern = Join-Path $BootstrapRoot 'node-v*-win-*\node.exe'
    $candidates = Get-ChildItem -Path $nodePattern -File -ErrorAction SilentlyContinue |
        Sort-Object -Property FullName -Descending
    foreach ($candidate in $candidates) {
        $found = Get-UsableNode $candidate.FullName
        if ($found) {
            return $found
        }
    }

    return $null
}

function Get-ExpectedNodeHash {
    param(
        [Parameter(Mandatory = $true)][string]$ShasumsPath,
        [Parameter(Mandatory = $true)][string]$FileName
    )

    $lines = Get-Content -LiteralPath $ShasumsPath
    $match = $lines |
        Where-Object { $_ -match ('\s+' + [regex]::Escape($FileName) + '\s*$') } |
        Select-Object -First 1
    if (-not $match) {
        throw ("官方 SHA256 清单中找不到：" + $FileName)
    }
    $parts = ([string]$match).Trim() -split '\s+'
    $expected = [string]$parts[0]
    if ($expected -notmatch '^[0-9a-fA-F]{64}$') {
        throw ("官方 SHA256 清单格式无效：" + $FileName)
    }
    return $expected.ToLowerInvariant()
}

function Install-BootstrapNode {
    New-Directory $BootstrapRoot
    New-Directory $DownloadsDir
    Write-Step "未找到 Node.js，正在查询官方 LTS 版本..."
    try {
        $releases = Invoke-RestMethod -Uri $NodeIndexUrl -UseBasicParsing -TimeoutSec 60
    }
    catch {
        throw ("无法读取 Node.js 官方版本清单，请确认能访问 " + $NodeIndexUrl + "。详细错误：" + $_.Exception.Message)
    }

    $release = $releases |
        Where-Object { $_.lts -ne $false -and [string]$_.version -match '^v\d+\.\d+\.\d+$' } |
        Select-Object -First 1
    if (-not $release) {
        throw "Node.js 官方清单中没有找到可用的 LTS 版本。"
    }

    $nodeVersion = [string]$release.version
    $archiveName = "node-$nodeVersion-win-x64.zip"
    $targetDir = Join-Path $BootstrapRoot "node-$nodeVersion-win-x64"
    $targetNode = Join-Path $targetDir 'node.exe'
    if (Test-Path -LiteralPath $targetNode -PathType Leaf) {
        return (Get-UsableNode $targetNode)
    }

    $baseUri = "https://nodejs.org/dist/$nodeVersion"
    $shasumsPath = Join-Path $DownloadsDir "node-$nodeVersion-SHASUMS256.txt"
    $archivePath = Join-Path $DownloadsDir $archiveName
    if (-not (Test-Path -LiteralPath $shasumsPath -PathType Leaf)) {
        Invoke-Download -Uri "$baseUri/SHASUMS256.txt" -Destination $shasumsPath
    }
    if (-not (Test-Path -LiteralPath $archivePath -PathType Leaf)) {
        Invoke-Download -Uri "$baseUri/$archiveName" -Destination $archivePath
    }

    $expectedHash = Get-ExpectedNodeHash -ShasumsPath $shasumsPath -FileName $archiveName
    $actualHash = (Get-FileHash -LiteralPath $archivePath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actualHash -ne $expectedHash) {
        Remove-Item -LiteralPath $archivePath -Force
        Invoke-Download -Uri "$baseUri/$archiveName" -Destination $archivePath
        $actualHash = (Get-FileHash -LiteralPath $archivePath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($actualHash -ne $expectedHash) {
            throw ("Node.js 安装包 SHA256 校验失败：" + $archiveName)
        }
    }
    Write-Step "Node.js $nodeVersion 下载校验通过。"

    $tempDir = Join-Path $BootstrapRoot ('node-extract-' + [guid]::NewGuid().ToString('N'))
    New-Directory $tempDir
    try {
        Expand-Archive -LiteralPath $archivePath -DestinationPath $tempDir -Force
        $sourceDir = Join-Path $tempDir "node-$nodeVersion-win-x64"
        $sourceNode = Join-Path $sourceDir 'node.exe'
        if (-not (Test-Path -LiteralPath $sourceNode -PathType Leaf)) {
            throw ("Node.js 压缩包结构异常：" + $archiveName)
        }

        if (Test-Path -LiteralPath $targetDir) {
            $bootstrapFull = [IO.Path]::GetFullPath($BootstrapRoot).TrimEnd('\') + '\'
            $targetFull = [IO.Path]::GetFullPath($targetDir)
            if (-not $targetFull.StartsWith($bootstrapFull, [StringComparison]::OrdinalIgnoreCase)) {
                throw "拒绝清理 .bootstrap 之外的目录。"
            }
            Remove-Item -LiteralPath $targetDir -Recurse -Force
        }
        Move-Item -LiteralPath $sourceDir -Destination $targetDir
    }
    finally {
        if (Test-Path -LiteralPath $tempDir) {
            Remove-Item -LiteralPath $tempDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    }

    $node = Get-UsableNode $targetNode
    if (-not $node) {
        throw ("Node.js 解压后仍无法运行：" + $targetNode)
    }
    return $node
}

try {
    $python = Resolve-ExistingPython
    if (-not $python) {
        if ($CheckOnly) {
            throw ("未找到 Python 3.10+；正式启动时会自动下载 Python " + $PythonVersion + "。")
        }
        Write-Step "未找到可用的 Python，正在自动下载并安装项目专用版本..."
        $python = Install-BootstrapPython
    }

    $pythonVersionText = & $python -c "import sys; print(sys.version.split()[0])" 2>$null
    Write-Host ("[启动引导] Python " + ([string]$pythonVersionText).Trim() + "：" + $python)

    $node = Resolve-ExistingNode
    if (-not $node) {
        if ($CheckOnly) {
            Write-Host "[启动引导] 未找到 Node.js；正式启动时会自动下载官方 LTS 便携版，iFinD 取数需要它。"
        }
        else {
            try {
                $node = Install-BootstrapNode
            }
            catch {
                Write-Host ("[启动引导] [WARN] Node.js 自动安装失败：" + $_.Exception.Message) -ForegroundColor Yellow
                Write-Host "[启动引导] 将继续启动核心功能；iFinD 取数暂不可用。"
                $node = $null
            }
        }
    }

    if ($node) {
        $nodeDir = Split-Path -Parent $node
        $env:PATH = $nodeDir + ';' + $env:PATH
        $nodeVersionText = & $node --version 2>$null
        Write-Host ("[启动引导] Node.js " + ([string]$nodeVersionText).Trim() + "：" + $node)
    }

    if ($CheckOnly) {
        Write-Host "BOOTSTRAP_OK"
        exit 0
    }

    Write-Host "[启动引导] 环境准备完成，正在启动网页版..."
    & $python -m comps_agent.windows_launcher
    $launcherExitCode = $LASTEXITCODE
    if ($null -eq $launcherExitCode) {
        $launcherExitCode = 0
    }
    exit $launcherExitCode
}
catch {
    Write-Host ""
    Write-Host ("[ERROR] " + $_.Exception.Message) -ForegroundColor Red
    Write-Host "请确认项目目录可写，并检查对 python.org、PyPI、nodejs.org 及内网模型网关的网络访问。"
    exit 1
}
