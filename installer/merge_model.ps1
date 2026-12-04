<#
.SYNOPSIS
  모델 팀이 전달한 model.part001 / model.part002 를 합쳐 models\office-bert 를 완성한다.

.DESCRIPTION
  1) part 를 이어 붙여 임시 폴더에 ZIP 을 만든다
  2) ZIP 의 SHA256 을 installer\model.sha256 (해시만 커밋) 과 대조한다
  3) 풀어서 vendor\*.py (app.py, office_excel.py, ._*.py 제외)와 가중치 폴더(ner_trained_...)를
     models 폴더 옆의 임시 stage 에 **복사**한다(링크가 아니라 복사)
  4) stage 에서 engine.json 의 requires 와 링크 여부를 확인한다
  5) 통과하면 기존 vendor, 가중치 폴더를 치우고 stage 를 제자리에 옮긴다(실패하면 되돌린다)
  6) 번들(backend\dist\voc-masker\voc-masker.exe)이 있으면 --self-test=engine 을 실행한다

  -VerifyOnly: 이미 합쳐 둔 models\office-bert 를 검사만 한다(복사, 해시 대조 없음).
    requires 확인, 링크 검사, app.py/office_excel.py/AppleDouble 부재 확인, self-test.
    build_windows.bat 의 WITH_MODEL 경로가 설치파일에 넣기 전에 반드시 실행한다.

  모델 코드와 가중치는 수정하지 않는다. engine.json 과 adapter.py 는 저장소의 것을 그대로 쓴다.
  네트워크를 쓰지 않는다. 임시 폴더에 약 1GB 의 여유 공간이 필요하다.

.PARAMETER PartsDir
  model.part001, model.part002 가 있는 폴더(-VerifyOnly 가 아니면 필수).

.PARAMETER ModelsDest
  결과 폴더. 기본값은 <저장소>\models\office-bert (engine.json, adapter.py 가 이미 있어야 한다).

.PARAMETER SkipSelfTest
  마지막 --self-test=engine 을 건너뛴다.

.NOTES
  종료 코드: 0 성공, 1 실패(파일 없음, 해시 불일치, 검사 실패), 3 엔진 없음, 4 엔진 적재 실패(self-test 코드),
  5 그 밖의 비정상 종료(음수 종료 코드 포함), 99 self-test 시간 초과.
#>
param(
    [string]$PartsDir = "",
    [string]$ModelsDest = "",
    [string]$Exe = "",
    [switch]$SkipSelfTest,
    [switch]$VerifyOnly
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # 압축 해제와 복사의 진행 표시가 매우 느리다(PS 5.1)

$InstallerDir = $PSScriptRoot
$RepoRoot = Split-Path -Parent $InstallerDir
if (-not $ModelsDest) { $ModelsDest = Join-Path $RepoRoot 'models\office-bert' }
if (-not $Exe) { $Exe = Join-Path $RepoRoot 'backend\dist\voc-masker\voc-masker.exe' }
$HashFile = Join-Path $InstallerDir 'model.sha256'
$ExcludedVendor = @('app.py', 'office_excel.py')   # 모델 팀의 데모 앱. 서비스에 넣지 않는다(U5)
$DefaultSubdir = 'ner_trained_20261109'
$WorkDir = Join-Path ([IO.Path]::GetTempPath()) ('vm' + [Guid]::NewGuid().ToString('N').Substring(0, 8))
$ModelsRoot = Split-Path -Parent $ModelsDest
# stage 와 .old 는 대상과 같은 볼륨에 둔다(이름 바꾸기로 옮기려고). models 아래의 점으로 시작하는 폴더는 레지스트리가 건너뛴다.
$StageRoot = Join-Path $ModelsRoot ('.stage-' + [Guid]::NewGuid().ToString('N').Substring(0, 8))
$SavedModelsEnv = $env:VOCMASK_MODELS_DIR

function Fail([string]$message) {
    throw $message
}

function Step([string]$message) {
    Write-Host ''
    Write-Host ('[모델 합치기] ' + $message)
}

function Read-EngineMeta {
    $metaPath = Join-Path $ModelsDest 'engine.json'
    if (-not (Test-Path -LiteralPath $metaPath -PathType Leaf)) { Fail "engine.json 이 없습니다: $metaPath (저장소의 models\office-bert 를 먼저 받으세요)" }
    if (-not (Test-Path -LiteralPath (Join-Path $ModelsDest 'adapter.py') -PathType Leaf)) { Fail 'adapter.py 가 없습니다. 저장소의 models\office-bert 를 확인하세요.' }
    return (Get-Content -LiteralPath $metaPath -Raw -Encoding UTF8 | ConvertFrom-Json)
}

function Get-Subdir($meta) {
    $subdir = $DefaultSubdir
    if ($meta.PSObject.Properties['params'] -and $meta.params.PSObject.Properties['model_subdir'] -and $meta.params.model_subdir) {
        $subdir = [string]$meta.params.model_subdir
    }
    # 경로가 아니라 폴더 이름 하나여야 한다. 점만 있는 이름과 vendor 는 안 된다.
    if ($subdir -notmatch '^[A-Za-z0-9_.-]+$' -or $subdir -eq '.' -or $subdir -eq '..' -or $subdir -eq 'vendor') {
        Fail "model_subdir 값이 허용되지 않습니다: $subdir"
    }
    return $subdir
}

function Remove-Junk([string]$root) {
    # macOS 에서 압축할 때 생기는 AppleDouble(._*)과 __MACOSX 는 어디에도 넣지 않는다
    Get-ChildItem -LiteralPath $root -Recurse -Force | Where-Object { $_.Name -like '._*' -or $_.Name -eq '__MACOSX' } |
        Sort-Object { $_.FullName.Length } -Descending | ForEach-Object {
            if (Test-Path -LiteralPath $_.FullName) { Remove-Item -LiteralPath $_.FullName -Recurse -Force }
        }
}

function Assert-NoLinks([string]$root) {
    $links = @(Get-ChildItem -LiteralPath $root -Recurse -Force | Where-Object { $_.Attributes -band [IO.FileAttributes]::ReparsePoint })
    if ($links.Count -gt 0) { Fail '링크(심볼릭 링크·정션)가 있습니다. 모델 폴더에는 실제 파일만 있어야 합니다.' }
}

# requires 의 각 파일이 있는지 본다. $overlay 폴더가 주어지면 vendor/ 와 가중치 폴더 항목은 거기서 찾는다(stage 검사).
function Assert-Requires($meta, [string]$subdir, [string]$overlay) {
    $missing = @()
    if ($meta.PSObject.Properties['requires']) {
        foreach ($rel in $meta.requires) {
            $base = $ModelsDest
            if ($overlay -and ($rel -like 'vendor/*' -or $rel -like "$subdir/*")) { $base = $overlay }
            $target = Join-Path $base ($rel -replace '/', '\')
            if (-not (Test-Path -LiteralPath $target -PathType Leaf)) { $missing += $rel }
        }
    }
    if ($missing.Count -gt 0) { Fail ('requires 에 있는 파일이 없습니다: ' + ($missing -join ', ')) }
    Write-Host '  모든 필수 파일이 있습니다'
}

function Invoke-EngineSelfTest {
    # 0 통과, 3/4 self-test 코드, 5 비정상 종료, 99 시간 초과. 파일이 없으면 0 으로 건너뛴다.
    if ($SkipSelfTest) {
        Write-Host '  (-SkipSelfTest) 엔진 점검을 건너뜁니다'
        return 0
    }
    if (-not (Test-Path -LiteralPath $Exe -PathType Leaf)) {
        Write-Host "  번들이 없어 엔진 점검을 건너뜁니다: $Exe"
        Write-Host '  번들을 만든 뒤 다음 명령으로 점검하세요:  voc-masker.exe --self-test=engine'
        return 0
    }
    Step '--self-test=engine 을 실행합니다 (모델 적재에 수십 초 걸릴 수 있습니다)'
    $releaseDir = Join-Path $RepoRoot 'release'
    New-Item -ItemType Directory -Force -Path $releaseDir | Out-Null
    $out = Join-Path $releaseDir 'self-test-engine.json'
    if (Test-Path -LiteralPath $out) { Remove-Item -LiteralPath $out -Force }
    $env:VOCMASK_MODELS_DIR = $ModelsRoot
    # windowed exe 는 콘솔을 붙잡지 않아서 프로세스가 끝나길 직접 기다린 뒤 종료 코드를 읽는다
    $proc = Start-Process -FilePath $Exe -ArgumentList @('--self-test=engine', '--out', ('"' + $out + '"')) -PassThru -WindowStyle Hidden
    $null = $proc.Handle
    if (-not $proc.WaitForExit(600000)) {
        try { $proc.Kill() } catch { }
        Write-Host '  --self-test=engine 이 10분 안에 끝나지 않아 중단했습니다(오류 창이 떠 있을 수 있습니다).'
        return 99
    }
    $code = [int]$proc.ExitCode
    if (Test-Path -LiteralPath $out) {
        $r = Get-Content -LiteralPath $out -Raw -Encoding UTF8 | ConvertFrom-Json
        Write-Host ("  종료 코드 {0}, 엔진 {1}, 적재 {2}ms, 워밍업 {3}ms, 탐지 {4}ms" -f $code, $r.engine.selected, $r.engine.load_ms, $r.engine.warmup_ms, $r.engine.detect_ms)
        if ($r.PSObject.Properties['torch']) {
            Write-Host ("  torch {0}, cpu {1}, qengine {2}, threads {3}/{4}" -f $r.torch.version, $r.torch.cpu_capability, $r.torch.qengine, $r.torch.num_threads, $r.torch.num_interop_threads)
        }
        Write-Host "  결과 파일: $out"
    } else {
        Write-Host "  결과 파일이 없습니다(종료 코드 $code)."
    }
    if ($code -ne 0) {
        Write-Host '  종료 코드 3 = 쓸 수 있는 엔진 없음, 4 = 엔진 적재·탐지 실패, 음수 = 프로세스 오류(DLL 누락 등) (docs\WINDOWS_RUNBOOK.md 5번 참고)'
        if ($code -lt 0) { return 5 }
    }
    return $code
}

function Expand-ModelZip([string]$zip, [string]$dest, $encoding) {
    if (Test-Path -LiteralPath $dest) { Remove-Item -LiteralPath $dest -Recurse -Force }
    [IO.Compression.ZipFile]::ExtractToDirectory($zip, $dest, $encoding)
}

$exitCode = 0
try {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $meta = Read-EngineMeta
    $subdir = Get-Subdir $meta

    if ($VerifyOnly) {
        # --- 검증만 ---------------------------------------------------------
        Step '이미 합쳐 둔 모델을 검증합니다 (-VerifyOnly)'
        $vendorDest = Join-Path $ModelsDest 'vendor'
        if (-not (Test-Path -LiteralPath $vendorDest -PathType Container)) { Fail "vendor 폴더가 없습니다: $vendorDest" }
        foreach ($name in $ExcludedVendor) {
            if (Test-Path -LiteralPath (Join-Path $vendorDest $name)) { Fail "vendor 에 $name 이 있습니다. 데모 앱 파일은 넣지 않습니다(merge_model 로 다시 합치세요)." }
        }
        $junk = @(Get-ChildItem -LiteralPath $ModelsDest -Recurse -Force | Where-Object { $_.Name -like '._*' -or $_.Name -eq '__MACOSX' })
        if ($junk.Count -gt 0) { Fail 'AppleDouble(._*) 또는 __MACOSX 가 있습니다. 모델 폴더에서 지우세요.' }
        Assert-NoLinks $ModelsDest
        Assert-Requires $meta $subdir ''
        $exitCode = Invoke-EngineSelfTest
    } else {
        # --- 0. 입력 확인 ----------------------------------------------------
        Step '입력 확인'
        if (-not $PartsDir) { Fail 'PartsDir 가 필요합니다(이미 합쳐 둔 모델을 검사만 하려면 -VerifyOnly).' }
        if (-not (Test-Path -LiteralPath $PartsDir -PathType Container)) { Fail "PartsDir 폴더가 없습니다: $PartsDir" }
        $parts = @('model.part001', 'model.part002') | ForEach-Object { Join-Path $PartsDir $_ }
        foreach ($part in $parts) {
            if (-not (Test-Path -LiteralPath $part -PathType Leaf)) { Fail "$(Split-Path -Leaf $part) 파일이 없습니다. 두 파일을 같은 폴더에 두세요: $PartsDir" }
        }
        if (-not (Test-Path -LiteralPath $HashFile -PathType Leaf)) { Fail "해시 파일이 없습니다: $HashFile" }
        $expected = ((Get-Content -LiteralPath $HashFile -Raw -Encoding UTF8).Trim() -split '\s+')[0].ToLowerInvariant()
        if ($expected -notmatch '^[0-9a-f]{64}$') { Fail 'installer\model.sha256 형식이 잘못됐습니다(SHA256 16진수 64자).' }
        New-Item -ItemType Directory -Path $WorkDir | Out-Null

        # --- 1. part 를 이어 붙인다 -----------------------------------------
        Step 'part 를 합쳐 ZIP 을 만듭니다'
        $zipPath = Join-Path $WorkDir 'm.zip'
        $writer = [IO.File]::Open($zipPath, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
        try {
            foreach ($part in $parts) {
                $reader = [IO.File]::OpenRead($part)
                try { $reader.CopyTo($writer) } finally { $reader.Dispose() }
            }
        } finally { $writer.Dispose() }

        # --- 2. 해시 대조 ----------------------------------------------------
        Step 'SHA256 을 대조합니다'
        $actual = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($actual -ne $expected) {
            Fail "해시가 다릅니다. 전송 파일을 다시 받아 주세요. (기대 $expected / 실제 $actual)"
        }
        Write-Host '  해시 일치'

        # --- 3. 풀기 ---------------------------------------------------------
        # 한글 항목 이름은 UTF-8 플래그가 없을 수 있다. UTF-8 로 풀어 보고, 필요한 파일을 못 찾으면 CP949 로 다시 푼다.
        Step 'ZIP 을 풉니다'
        $extract = Join-Path $WorkDir 'x'
        $encodings = @([Text.Encoding]::UTF8)
        try {
            [Text.Encoding]::RegisterProvider([Text.CodePagesEncodingProvider]::Instance)   # .NET Core(pwsh 7)에서만 필요
        } catch { }
        try { $encodings += [Text.Encoding]::GetEncoding(949) } catch { }
        $srcRoot = $null
        foreach ($enc in $encodings) {
            try {
                Expand-ModelZip $zipPath $extract $enc
                # 폴더 이름("1안 사무용")은 인코딩에 따라 깨지므로 이름이 아니라 파일로 찾는다
                $found = @(Get-ChildItem -LiteralPath $extract -Recurse -File -Filter 'variants.py')
                if ($found.Count -eq 1 -and (Test-Path -LiteralPath (Join-Path $found[0].Directory.FullName ('models\' + $subdir + '\model_int8_script.pt')) -PathType Leaf)) {
                    $srcRoot = $found[0].Directory.FullName
                    break
                }
            } catch {
                Write-Host ('  ' + $enc.WebName + ' 로 풀기 실패: ' + $_.Exception.Message)
            }
        }
        if (-not $srcRoot) { Fail "압축 안에서 variants.py 와 $subdir\model_int8_script.pt 를 찾지 못했습니다." }
        $srcWeights = Join-Path $srcRoot ('models\' + $subdir)

        # --- 4. stage 에 복사하고 검사한다 ---------------------------------------
        Step 'stage 에 복사합니다 (vendor 는 app.py, office_excel.py, ._* 제외)'
        $stage = Join-Path $StageRoot 'new'
        New-Item -ItemType Directory -Force -Path (Join-Path $stage 'vendor') | Out-Null
        $copied = 0
        foreach ($file in Get-ChildItem -LiteralPath $srcRoot -File -Filter '*.py') {
            if ($ExcludedVendor -contains $file.Name -or $file.Name -like '._*') { continue }
            Copy-Item -LiteralPath $file.FullName -Destination (Join-Path $stage ('vendor\' + $file.Name)) -Force
            $copied++
        }
        Write-Host "  vendor 파일 $copied 개"
        Copy-Item -LiteralPath $srcWeights -Destination (Join-Path $stage $subdir) -Recurse -Force
        Remove-Junk $stage
        Assert-NoLinks $stage
        foreach ($name in $ExcludedVendor) {
            if (Test-Path -LiteralPath (Join-Path $stage ('vendor\' + $name))) { Fail "stage 의 vendor 에 $name 이 있습니다." }
        }
        Assert-Requires $meta $subdir $stage

        # --- 5. 제자리로 옮긴다 (실패하면 되돌린다) ------------------------------
        Step '검사를 통과한 stage 로 교체합니다'
        $oldRoot = Join-Path $StageRoot 'old'
        New-Item -ItemType Directory -Force -Path $oldRoot | Out-Null
        $moved = @()    # 기존 폴더를 치운 기록: @(원래 위치, 치운 위치)
        $placed = @()   # 새로 놓은 폴더
        try {
            foreach ($name in @('vendor', $subdir)) {
                $dest = Join-Path $ModelsDest $name
                $old = Join-Path $oldRoot $name
                if (Test-Path -LiteralPath $dest) {
                    Move-Item -LiteralPath $dest -Destination $old
                    $moved += , @($dest, $old)
                }
                Move-Item -LiteralPath (Join-Path $stage $name) -Destination $dest
                $placed += $dest
            }
        } catch {
            $swapError = $_.Exception.Message
            foreach ($d in $placed) { if (Test-Path -LiteralPath $d) { Remove-Item -LiteralPath $d -Recurse -Force -ErrorAction SilentlyContinue } }
            foreach ($m in $moved) { if (-not (Test-Path -LiteralPath $m[0])) { Move-Item -LiteralPath $m[1] -Destination $m[0] -ErrorAction SilentlyContinue } }
            Fail "교체에 실패해 이전 상태로 되돌렸습니다: $swapError"
        }
        Write-Host '  교체 완료'

        # --- 6. 엔진 자가 점검 -------------------------------------------------
        $exitCode = Invoke-EngineSelfTest
    }

    if ($exitCode -eq 0) { Write-Host ''; Write-Host '모델 합치기·검증 완료.' }
} catch {
    Write-Host ''
    Write-Host ('[실패] ' + $_.Exception.Message)
    $exitCode = 1
} finally {
    $env:VOCMASK_MODELS_DIR = $SavedModelsEnv
    if ($null -eq $SavedModelsEnv) { Remove-Item Env:\VOCMASK_MODELS_DIR -ErrorAction SilentlyContinue }
    foreach ($tmp in @($WorkDir, $StageRoot)) {
        if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue }
    }
}
if ($exitCode -lt 0) { $exitCode = 5 }
exit $exitCode
