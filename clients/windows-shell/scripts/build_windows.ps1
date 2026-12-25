<#
.SYNOPSIS
  Set up, verify, and optionally package the Freefall Desktop Shell (NOCA + Qwen3.5-9B) on Windows 10/11.

.PARAMETER PullModel
  Pull qwen3.5:9b via Ollama if it is not already present locally.

.PARAMETER SetupSenseNova
  Clone, patch, build (CUDA), and download SenseNova-Decision-4B Q4 GGUF weights into ~/.freefall.

.PARAMETER BuildExe
  Install PyInstaller into the venv and build dist\Freefall\Freefall.exe.

.PARAMETER SkipShortcuts
  Skip creating the Start Menu shortcut (Freefall.lnk).

.PARAMETER OllamaUrl
  Ollama base URL to check (default: http://127.0.0.1:11434).
#>
[CmdletBinding()]
param(
    [switch]$PullModel,
    [switch]$SetupSenseNova,
    [switch]$BuildExe,
    [switch]$SkipShortcuts,
    [string]$OllamaUrl = "http://127.0.0.1:11434"
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ShellDir  = Split-Path -Parent $ScriptDir
$RepoRoot  = Split-Path -Parent (Split-Path -Parent $ShellDir)
$VenvDir   = Join-Path $ShellDir ".venv"
$VenvPy    = Join-Path $VenvDir "Scripts\python.exe"
$VenvPyw   = Join-Path $VenvDir "Scripts\pythonw.exe"
$AssetsDir = Join-Path $ShellDir "freefall_shell\assets"
$ReqFile   = Join-Path $ShellDir "requirements.txt"

Write-Host "==> Freefall Windows setup (repo: $RepoRoot)" -ForegroundColor Cyan

# 1. Locate Python 3.11+
function Find-BasePython {
    $candidates = @(
        @{ Exe = "C:\Program Files\Freefall\brain\python\python.exe"; Args = @() },
        @{ Exe = "py"; Args = @("-3.12") },
        @{ Exe = "py"; Args = @("-3.11") },
        @{ Exe = "python"; Args = @() }
    )
    foreach ($c in $candidates) {
        if ($c.Exe -like "*\*") {
            if (-not (Test-Path $c.Exe)) { continue }
        } else {
            if (-not (Get-Command $c.Exe -ErrorAction SilentlyContinue)) { continue }
        }
        try {
            $ver = & $c.Exe @($c.Args) -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null
            if ($LASTEXITCODE -eq 0 -and $ver -match "^(\d+)\.(\d+)$") {
                $maj = [int]$Matches[1]
                $min = [int]$Matches[2]
                if ($maj -gt 3 -or ($maj -eq 3 -and $min -ge 11)) {
                    return $c
                }
            }
        } catch {
            continue
        }
    }
    return $null
}

$BasePy = Find-BasePython
if (-not $BasePy) {
    throw "Python 3.11+ was not found. Install Python 3.12 (https://python.org) or Freefall for Windows first."
}
Write-Host "    Using base Python: $($BasePy.Exe) $($BasePy.Args -join ' ')"

# 2. Create/update virtualenv
if (-not (Test-Path $VenvPy)) {
    Write-Host "==> Creating virtual environment at $VenvDir" -ForegroundColor Cyan
    & $BasePy.Exe @($BasePy.Args) -m venv --system-site-packages $VenvDir
    if ($LASTEXITCODE -ne 0) { throw "Failed to create venv." }
}

Write-Host "==> Installing/updating Freefall core and Windows shell dependencies" -ForegroundColor Cyan
& $VenvPy -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { throw "pip upgrade failed." }

& $VenvPy -m pip install -e $RepoRoot
if ($LASTEXITCODE -ne 0) { throw "Failed to install root freefall package from $RepoRoot." }

& $VenvPy -m pip install -r $ReqFile
if ($LASTEXITCODE -ne 0) { throw "Failed to install requirements from $ReqFile." }

# 3. Verify required SVG assets and module imports
Write-Host "==> Running Windows module & asset smoke checks" -ForegroundColor Cyan
foreach ($svg in @("chevron_down.svg", "check_white.svg")) {
    $svgPath = Join-Path $AssetsDir $svg
    if (-not (Test-Path $svgPath)) {
        throw "Missing required UI asset: $svgPath"
    }
}

$SmokeCode = @"
import sys
sys.path.insert(0, r'$ShellDir')
mods = [
    'freefall_shell.platform_utils',
    'freefall_shell.settings',
    'freefall_shell.win_open',
    'freefall_shell.uia',
    'freefall_shell.noca_hybrid',
    'freefall_shell.noca_engine',
    'freefall_shell.version',
    'freefall_shell.sensenova_client',
    'freefall_shell.updater',
    'freefall_shell.ui',
    'freefall_shell.brain_client',
    'freefall_shell.demo_learner',
    'freefall_shell.serve_brain',
    'freefall_shell.runner',
    'freefall_shell.app',
]
for m in mods:
    __import__(m)
print('SMOKE_OK', len(mods))
"@
& $VenvPy -B -c $SmokeCode
if ($LASTEXITCODE -ne 0) { throw "Module import smoke check failed." }

# 4. Check Ollama & qwen3.5:9b
$NormOllama = $OllamaUrl.TrimEnd("/")
if ($NormOllama.ToLower().EndsWith("/v1")) {
    $NormOllama = $NormOllama.Substring(0, $NormOllama.Length - 3).TrimEnd("/")
}
Write-Host "==> Checking Ollama at $NormOllama" -ForegroundColor Cyan
$HasQwen9b = $false
try {
    $tags = Invoke-RestMethod -Uri "$NormOllama/api/tags" -Method Get -TimeoutSec 3
    $names = @($tags.models | ForEach-Object { $_.name })
    if ($names -contains "qwen3.5:9b") {
        $HasQwen9b = $true
        Write-Host "    Found qwen3.5:9b ($($names.Count) model(s) installed)." -ForegroundColor Green
    } else {
        Write-Host "    Ollama reachable, but qwen3.5:9b is not installed yet." -ForegroundColor Yellow
    }
} catch {
    Write-Host "    Ollama not reachable at $NormOllama ($($_.Exception.Message))." -ForegroundColor Yellow
}

if (-not $HasQwen9b -and $PullModel) {
    if (Get-Command "ollama" -ErrorAction SilentlyContinue) {
        Write-Host "==> Pulling qwen3.5:9b via ollama..." -ForegroundColor Cyan
        & ollama pull qwen3.5:9b
        if ($LASTEXITCODE -ne 0) { Write-Host "    ollama pull exited with code $LASTEXITCODE" -ForegroundColor Yellow }
    } else {
        Write-Host "    'ollama' CLI not found on PATH; pull qwen3.5:9b manually." -ForegroundColor Yellow
    }
}

# 4b. Optional SenseNova-Decision-4B setup (CUDA llama.cpp worker + Q4 GGUF weights)
if ($SetupSenseNova) {
    $SnHome = Join-Path $env:USERPROFILE ".freefall"
    $SnRepo = Join-Path $SnHome "sensenova-decision"
    $SnWeights = Join-Path $SnHome "models\sensenova-decision-4b-q4"
    $HfBase = "https://huggingface.co/sensenova/SenseNova-Decision-4B-GGUF-Q4/resolve/main"
    New-Item -ItemType Directory -Force -Path $SnHome, $SnWeights | Out-Null
    if (-not (Test-Path (Join-Path $SnRepo ".git"))) {
        Write-Host "==> Cloning OpenSenseNova/SenseNova-Decision into $SnRepo" -ForegroundColor Cyan
        git clone --depth 1 https://github.com/OpenSenseNova/SenseNova-Decision.git $SnRepo
        if ($LASTEXITCODE -ne 0) { throw "Failed to clone SenseNova-Decision." }
    }
    $CppPath = Join-Path $SnRepo "src\llama.cpp\tools\server\sensenova-decision-infer.cpp"
    $PatchPy = @"
from pathlib import Path
p = Path(r'$CppPath')
txt = p.read_text(encoding='utf-8')
old = '''    if (argc != 2 && argc != 3) {
        print_usage(std::cerr);
        return 2;
    }
    const bool worker = argc == 3 && std::string(argv[2]) == "--worker";
    const char * vision_path = argc == 3 && !worker ? argv[2] : argv[1];'''
new = '''    if (argc < 2 || argc > 4) {
        print_usage(std::cerr);
        return 2;
    }
    const bool worker = (argc == 3 && std::string(argv[2]) == "--worker") ||
                        (argc == 4 && std::string(argv[3]) == "--worker");
    if (argc == 4 && !worker) {
        print_usage(std::cerr);
        return 2;
    }
    const char * vision_path = (argc == 4 || (argc == 3 && !worker)) ? argv[2] : argv[1];'''
if old in txt:
    p.write_text(txt.replace(old, new, 1), encoding='utf-8')
    print('Patched two-file --worker mode')
"@
    & $VenvPy -c $PatchPy
    $VsWhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
    $VsPath = if (Test-Path $VsWhere) { & $VsWhere -latest -products * -property installationPath } else { "" }
    $VcVars = if ($VsPath) { Join-Path $VsPath "VC\Auxiliary\Build\vcvars64.bat" } else { "" }
    if (-not (Test-Path $VcVars)) { throw "VS 2022 C++ Build Tools (vcvars64.bat) not found." }
    $CudaPath = if ($env:CUDA_PATH) { $env:CUDA_PATH } else { "C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v12.6" }
    $VsCmake = Join-Path $VsPath "Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin"
    $VsNinja = Join-Path $VsPath "Common7\IDE\CommonExtensions\Microsoft\CMake\Ninja"
    $Cc = (nvidia-smi --query-gpu=compute_cap --format=csv,noheader | Select-Object -First 1).Trim().Replace(".", "")
    $TmpBat = Join-Path $env:TEMP "build_sensenova_cuda.bat"
    @"
call "$VcVars"
if errorlevel 1 exit /b 1
set "CUDA_PATH=$CudaPath"
set "PATH=$VsCmake;$VsNinja;%CUDA_PATH%\bin;%PATH%"
cd /d "$SnRepo"
cmake -S . -B build\windows -G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_CUDA_ARCHITECTURES=$Cc
if errorlevel 1 exit /b 1
cmake --build build\windows --config Release --target sensenova-decision-infer --parallel 8
"@ | Set-Content -Path $TmpBat -Encoding ASCII
    Write-Host "==> Building sensenova-decision-infer.exe (CUDA sm_$Cc)" -ForegroundColor Cyan
    cmd.exe /c $TmpBat
    if ($LASTEXITCODE -ne 0) { throw "SenseNova CUDA build failed." }
    Write-Host "==> Downloading SenseNova-Decision-4B Q4 GGUF + F16 mmproj" -ForegroundColor Cyan
    curl.exe -L --fail -C - -o (Join-Path $SnWeights "SHA256SUMS") "$HfBase/SHA256SUMS"
    curl.exe -L --fail -C - -o (Join-Path $SnWeights "mmproj-SenseNova-Decision-4B-F16.gguf") "$HfBase/mmproj-SenseNova-Decision-4B-F16.gguf"
    curl.exe -L --fail -C - -o (Join-Path $SnWeights "SenseNova-Decision-4B-Q4_K_M.gguf") "$HfBase/SenseNova-Decision-4B-Q4_K_M.gguf"
    if ($LASTEXITCODE -ne 0) { throw "SenseNova weight download failed." }
}

# 5. Optional PyInstaller standalone exe
$ExePath = Join-Path $ShellDir "dist\Freefall\Freefall.exe"
if ($BuildExe) {
    Write-Host "==> Building standalone Freefall.exe via PyInstaller" -ForegroundColor Cyan
    & $VenvPy -m pip install --upgrade pyinstaller
    if ($LASTEXITCODE -ne 0) { throw "Failed to install PyInstaller." }

    Push-Location $ShellDir
    try {
        $EntryScript = Join-Path $ShellDir "freefall_shell\app.py"
        $SpecArgs = @(
            "-m", "PyInstaller",
            "--noconfirm",
            "--clean",
            "--windowed",
            "--name", "Freefall",
            "--paths", $ShellDir,
            "--paths", (Join-Path $RepoRoot "src"),
            "--add-data", "freefall_shell\assets;freefall_shell\assets",
            "--hidden-import", "freefall_shell.app",
            "--hidden-import", "freefall_shell.brain_client",
            "--hidden-import", "freefall_shell.demo_learner",
            "--hidden-import", "freefall_shell.cli_run",
            "--hidden-import", "freefall_shell.decisions",
            "--hidden-import", "freefall_shell.hotkeys",
            "--hidden-import", "freefall_shell.live_engine",
            "--hidden-import", "freefall_shell.local_chat",
            "--hidden-import", "freefall_shell.local_stt",
            "--hidden-import", "freefall_shell.local_tts",
            "--hidden-import", "freefall_shell.memory",
            "--hidden-import", "freefall_shell.noca_engine",
            "--hidden-import", "freefall_shell.noca_hybrid",
            "--hidden-import", "freefall_shell.overlay",
            "--hidden-import", "freefall_shell.platform_utils",
            "--hidden-import", "freefall_shell.run_watcher",
            "--hidden-import", "freefall_shell.runner",
            "--hidden-import", "freefall_shell.sensenova_client",
            "--hidden-import", "freefall_shell.serve_brain",
            "--hidden-import", "freefall_shell.settings",
            "--hidden-import", "freefall_shell.smart_brain",
            "--hidden-import", "freefall_shell.ui",
            "--hidden-import", "freefall_shell.uia",
            "--hidden-import", "freefall_shell.updater",
            "--hidden-import", "freefall_shell.verifier",
            "--hidden-import", "freefall_shell.version",
            "--hidden-import", "freefall_shell.voice",
            "--hidden-import", "freefall_shell.win_open",
            "--hidden-import", "comtypes",
            "--hidden-import", "comtypes.client",
            "--hidden-import", "win32api",
            "--hidden-import", "win32con",
            "--hidden-import", "win32gui",
            "--hidden-import", "win32process",
            "--hidden-import", "mss",
            "--hidden-import", "httpx",
            "--hidden-import", "websockets",
            "--hidden-import", "PIL",
            "--collect-submodules", "freefall",
            "--exclude-module", "AppKit",
            "--exclude-module", "Quartz",
            "--exclude-module", "ApplicationServices",
            "--exclude-module", "ScreenCaptureKit",
            "--exclude-module", "pyobjc",
            "--exclude-module", "freefall_shell.mac_open",
            "--exclude-module", "freefall_shell.mac_ax",
            "--exclude-module", "freefall_shell.mac_hotkeys",
            $EntryScript
        )
        & $VenvPy @SpecArgs
        if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed." }
        Write-Host "    Built: $ExePath" -ForegroundColor Green
    } finally {
        Pop-Location
    }
}

# 6. Optional Start Menu shortcut
if (-not $SkipShortcuts) {
    try {
        $StartMenuDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
        if (Test-Path $StartMenuDir) {
            $ShortcutPath = Join-Path $StartMenuDir "Freefall.lnk"
            $Wsh = New-Object -ComObject WScript.Shell
            $Sc = $Wsh.CreateShortcut($ShortcutPath)
            if ($BuildExe -and (Test-Path $ExePath)) {
                $Sc.TargetPath = $ExePath
                $Sc.Arguments = ""
                $Sc.WorkingDirectory = Split-Path -Parent $ExePath
            } else {
                $Sc.TargetPath = if (Test-Path $VenvPyw) { $VenvPyw } else { $VenvPy }
                $Sc.Arguments = "-B -m freefall_shell.app"
                $Sc.WorkingDirectory = $ShellDir
            }
            $Sc.Description = "Freefall Desktop Shell (NOCA + Ollama Qwen3.5-9B)"
            $Sc.Save()
            Write-Host "    Created Start Menu shortcut: $ShortcutPath" -ForegroundColor Green
        }
    } catch {
        Write-Host "    Skipped Start Menu shortcut ($($_.Exception.Message))." -ForegroundColor Yellow
    }
}

Write-Host ""
Write-Host "Done! Launch commands:" -ForegroundColor Green
if ($BuildExe -and (Test-Path $ExePath)) {
    Write-Host "  Shell (exe):   `"$ExePath`""
} else {
    Write-Host "  Shell:         `"$VenvPy`" -B -m freefall_shell.app"
}
Write-Host "  Brain server:  `"$VenvPy`" -B -m freefall_shell.serve_brain --host 127.0.0.1 --port 8765"
