param(
    [Parameter(Position = 0)]
    [ValidateSet(
        "install", "check", "unit", "test", "online", "needs-llm", "remote-sim", "smoke", "e2e", "clean"
    )]
    [string]
    $Task = "check",

    [string] $Python = ""
)

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$projectRoot = Split-Path -Parent $scriptDir
$venvPython = Join-Path $projectRoot ".venv\Scripts\python.exe"
$srcRoot = Join-Path $projectRoot "src"
$tmpRoot = Join-Path $projectRoot ".agent\test_tmp"
# PYTEST_ADDOPTS is parsed with shell-style escaping even on Windows. Backslashes in
# an unquoted absolute path are consumed, turning C:\foo into a drive-relative path
# such as C:foo inside the checkout. Forward slashes keep --basetemp absolute.
$pytestBaseTmp = (Join-Path $tmpRoot "pytest").Replace('\', '/')

$env:PYTHONPATH = $srcRoot

if (-not (Test-Path $tmpRoot)) {
    New-Item -ItemType Directory -Path $tmpRoot -Force | Out-Null
}
if (-not (Test-Path $pytestBaseTmp)) {
    New-Item -ItemType Directory -Path $pytestBaseTmp -Force | Out-Null
}

# Force project-local temp paths so constrained/locked system temp dirs do not break tooling.
$env:TEMP = $tmpRoot
$env:TMP = $tmpRoot
$env:TMPDIR = $tmpRoot

# Ensure pytest temp artifacts stay in workspace temp.
$baseOpt = "--basetemp=$pytestBaseTmp"
if ([string]::IsNullOrWhiteSpace($env:PYTEST_ADDOPTS)) {
    $env:PYTEST_ADDOPTS = $baseOpt
}
elseif (-not ($env:PYTEST_ADDOPTS -match "--basetemp=")) {
    $env:PYTEST_ADDOPTS = "$($env:PYTEST_ADDOPTS) $baseOpt"
}

if (-not (Test-Path $venvPython)) {
    throw "Python virtualenv not found. Create/activate a venv at $projectRoot\.venv first."
}

if (-not $Python) {
    $Python = $venvPython
}

function Restore-ProcessEnvironmentVariable {
    param([string] $Name, [bool] $Existed, [string] $Value)
    if ($Existed) {
        [Environment]::SetEnvironmentVariable($Name, $Value, "Process")
    }
    else {
        Remove-Item "Env:$Name" -ErrorAction SilentlyContinue
    }
}

function Assert-Neo4j {
    param(
        [string] $Uri,
        [string] $User,
        [string] $Password,
        [string] $Lane
    )
    $probe = 'import sys; from neo4j import GraphDatabase; d = GraphDatabase.driver(sys.argv[1], auth=(sys.argv[2], sys.argv[3])); d.verify_connectivity(); d.close()'
    & $Python -c $probe $Uri $User $Password
    if ($LASTEXITCODE -ne 0) {
        throw "$Lane disposable Neo4j is not reachable at $Uri"
    }
}

function Assert-TestNeo4j {
    $uri = if ($env:MENHIR_TEST_NEO4J_URI) { $env:MENHIR_TEST_NEO4J_URI } else { "bolt://127.0.0.1:7688" }
    $user = if ($env:MENHIR_TEST_NEO4J_USER) { $env:MENHIR_TEST_NEO4J_USER } else { "neo4j" }
    $password = if ($env:MENHIR_TEST_NEO4J_PASSWORD) { $env:MENHIR_TEST_NEO4J_PASSWORD } else { "testpassword" }
    Assert-Neo4j $uri $user $password "online"
}

function Assert-JUnitExecution {
    param([string] $Path, [string] $Lane, [bool] $RejectSkips = $false)
    [xml] $document = Get-Content -LiteralPath $Path -Raw
    $cases = @($document.SelectNodes("//*[local-name()='testcase']"))
    $skipped = @($cases | Where-Object { $_.SelectSingleNode("./*[local-name()='skipped']") })
    $passed = @(
        $cases | Where-Object {
            -not $_.SelectSingleNode("./*[local-name()='failure' or local-name()='error' or local-name()='skipped']")
        }
    )
    if ($cases.Count -eq 0 -or $passed.Count -eq 0) {
        throw "$Lane selected=$($cases.Count) passed=$($passed.Count); expected real execution"
    }
    if ($RejectSkips -and $skipped.Count -gt 0) {
        throw "$Lane skipped $($skipped.Count) test(s)"
    }
    Write-Host "$Lane selected=$($cases.Count) passed=$($passed.Count) skipped=$($skipped.Count)"
}

switch ($Task) {
    "install" {
        & $Python -m pip install -e .
        break
    }

    "check" {
        & $Python -m menhir.main
        break
    }

    "unit" {
        & $Python -m pytest -m unit
        break
    }

    "test" {
        & $Python -m pytest
        break
    }

    "online" {
        Assert-TestNeo4j
        $junitPath = Join-Path $tmpRoot "online.xml"
        & $Python -m pytest --run-online -m "online and not needs_llm" --junitxml=$junitPath
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        Assert-JUnitExecution $junitPath "online"
        break
    }

    "needs-llm" {
        Assert-TestNeo4j
        $junitPath = Join-Path $tmpRoot "needs-llm.xml"
        & $Python -m pytest --run-online -m "online and needs_llm" --junitxml=$junitPath
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        Assert-JUnitExecution $junitPath "needs-llm"
        break
    }

    "remote-sim" {
        $remoteExit = 1
        $hadRequired = Test-Path Env:MENHIR_REMOTE_SIM_REQUIRED
        $previousRequired = $env:MENHIR_REMOTE_SIM_REQUIRED
        $hadLogFile = Test-Path Env:MENHIR_REMOTE_SIM_LOG_FILE
        $previousLogFile = $env:MENHIR_REMOTE_SIM_LOG_FILE
        try {
            $env:MENHIR_REMOTE_SIM_REQUIRED = "1"
            $env:MENHIR_REMOTE_SIM_LOG_FILE = Join-Path $tmpRoot "remote-sim-compose.log"
            $junitPath = Join-Path $tmpRoot "remote-sim.xml"
            & $Python -m pytest --run-remote-sim tests/remote_sim -v -rs --junitxml=$junitPath
            $remoteExit = $LASTEXITCODE
            if ($remoteExit -eq 0) {
                Assert-JUnitExecution $junitPath "remote-sim" $true
            }
        }
        finally {
            Restore-ProcessEnvironmentVariable "MENHIR_REMOTE_SIM_REQUIRED" $hadRequired $previousRequired
            Restore-ProcessEnvironmentVariable "MENHIR_REMOTE_SIM_LOG_FILE" $hadLogFile $previousLogFile
        }
        if ($remoteExit -ne 0) {
            exit $remoteExit
        }
        break
    }

    "smoke" {
        & $Python scripts/smoke/run_all.py
        break
    }

    "e2e" {
        $e2eExit = 1
        $e2eNeo4jUri = if ($env:MENHIR_E2E_NEO4J_URI) { $env:MENHIR_E2E_NEO4J_URI } else { "bolt://127.0.0.1:7689" }
        $e2eNeo4jUser = if ($env:MENHIR_E2E_NEO4J_USER) { $env:MENHIR_E2E_NEO4J_USER } else { "neo4j" }
        $e2eNeo4jPassword = if ($env:MENHIR_E2E_NEO4J_PASSWORD) { $env:MENHIR_E2E_NEO4J_PASSWORD } else { "testpassword" }
        Assert-Neo4j $e2eNeo4jUri $e2eNeo4jUser $e2eNeo4jPassword "e2e"
        $hadMenhirE2E = Test-Path Env:MENHIR_E2E
        $previousMenhirE2E = $env:MENHIR_E2E
        $hadStrict = Test-Path Env:MENHIR_E2E_STRICT
        $previousStrict = $env:MENHIR_E2E_STRICT
        $hadWorkRoot = Test-Path Env:MENHIR_E2E_WORK_ROOT
        $previousWorkRoot = $env:MENHIR_E2E_WORK_ROOT
        $e2eWorkRoot = Join-Path $tmpRoot ("e2e-" + [guid]::NewGuid().ToString("N"))
        try {
            $env:MENHIR_E2E = "1"
            $env:MENHIR_E2E_STRICT = "1"
            $env:MENHIR_E2E_WORK_ROOT = $e2eWorkRoot
            $junitPath = Join-Path $e2eWorkRoot "junit.xml"
            & $Python -m pytest tests/e2e -v -rs --junitxml=$junitPath
            $e2eExit = $LASTEXITCODE
            if ($e2eExit -eq 0) {
                $expectedCommit = (& git rev-parse HEAD).Trim()
                & $Python tests/e2e/_harness/validate_evidence.py `
                    --evidence-root (Join-Path $e2eWorkRoot "evidence") `
                    --junit-xml $junitPath `
                    --expected-commit $expectedCommit
                $e2eExit = $LASTEXITCODE
            }
        }
        finally {
            Restore-ProcessEnvironmentVariable "MENHIR_E2E" $hadMenhirE2E $previousMenhirE2E
            Restore-ProcessEnvironmentVariable "MENHIR_E2E_STRICT" $hadStrict $previousStrict
            Restore-ProcessEnvironmentVariable "MENHIR_E2E_WORK_ROOT" $hadWorkRoot $previousWorkRoot
        }
        if ($e2eExit -ne 0) {
            exit $e2eExit
        }
        break
    }

    "clean" {
        Get-ChildItem -Path $projectRoot -Recurse -Include "__pycache__","*.pyc" | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
        Write-Host "Cleanup complete."
        break
    }
}
