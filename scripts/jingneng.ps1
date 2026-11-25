param(
    [ValidateSet('init','up','stop','logs','init-db','install','update','check','test')]
    [string]$Action = 'check',
    [string]$Module = 'jn_sale_ui',
    [int]$Port = 8090,
    [string]$Image = 'odoo:20.0-20261112'
)
$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$LocalRoot = Join-Path $ProjectRoot 'jingneng/local'
$ComposeFile = Join-Path $ProjectRoot 'compose.yaml'
$LocalState = Join-Path $LocalRoot 'development.json'

function New-LocalSecret {
    $bytes = [byte[]]::new(24)
    [System.Security.Cryptography.RandomNumberGenerator]::Fill($bytes)
    return [Convert]::ToHexString($bytes).ToLowerInvariant()
}
function Invoke-JnCompose {
    & docker compose --project-directory $ProjectRoot -f $ComposeFile @args
    if ($LASTEXITCODE -ne 0) { throw "Docker Compose failed ($LASTEXITCODE)." }
}
function Assert-LocalState {
    if (!(Test-Path -LiteralPath $LocalState)) { throw 'Run scripts/jingneng.ps1 init first.' }
}
function Invoke-JnOdoo {
    Invoke-JnCompose run --rm --no-deps odoo @args
}

switch ($Action) {
    'init' {
        if ((Test-Path -LiteralPath $LocalState) -or (Test-Path -LiteralPath (Join-Path $ProjectRoot '.env'))) {
            throw 'Local configuration exists; it was not overwritten.'
        }
        if (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue) {
            throw "Port $Port is occupied. Choose a free port with -Port."
        }
        New-Item -ItemType Directory -Path $LocalRoot -Force | Out-Null
        $dbSecret = New-LocalSecret
        $masterSecret = New-LocalSecret
        $adminSecret = New-LocalSecret
        $config = Get-Content -LiteralPath (Join-Path $ProjectRoot 'config/odoo.conf.example') -Raw
        $config = $config.Replace('admin_passwd = GENERATED_LOCAL_SECRET', "admin_passwd = $masterSecret")
        $config = $config.Replace('db_password = GENERATED_LOCAL_SECRET', "db_password = $dbSecret")
        [IO.File]::WriteAllText((Join-Path $LocalRoot 'odoo.conf'), $config, [Text.UTF8Encoding]::new($false))
        [IO.File]::WriteAllText((Join-Path $ProjectRoot '.env'), "JN_HTTP_PORT=$Port`nJN_DOCKER_SUBNET=10.239.71.0/28`nJN_ODOO_IMAGE=$Image`nJN_DB_PASSWORD=$dbSecret`n", [Text.UTF8Encoding]::new($false))
        @{ database='jn_sales_dev'; login='admin'; admin_password=$adminSecret; url="http://127.0.0.1:$Port" } |
            ConvertTo-Json | Set-Content -LiteralPath $LocalState -Encoding utf8
        Write-Host "Local configuration created. Credentials: $LocalState"
    }
    'up' { Assert-LocalState; Invoke-JnCompose up -d --wait }
    'stop' { Assert-LocalState; Invoke-JnCompose stop }
    'logs' { Assert-LocalState; Invoke-JnCompose logs --tail 100 odoo }
    'init-db' {
        Assert-LocalState
        $state = Get-Content -LiteralPath $LocalState -Raw | ConvertFrom-Json
        Invoke-JnCompose up -d --wait db
        # Odoo refuses to replace an existing database; no --force is used.
        Invoke-JnOdoo db -c /etc/odoo/jingneng.conf init jn_sales_dev --language zh_CN --country CN --username admin --password $state.admin_password
        Invoke-JnOdoo -c /etc/odoo/jingneng.conf -d jn_sales_dev -i $Module --stop-after-init
    }
    'install' { Assert-LocalState; Invoke-JnOdoo -c /etc/odoo/jingneng.conf -d jn_sales_dev -i $Module --stop-after-init }
    'update' { Assert-LocalState; Invoke-JnOdoo -c /etc/odoo/jingneng.conf -d jn_sales_dev -u $Module --stop-after-init }
    'check' {
        Assert-LocalState
        Invoke-JnCompose ps
        Invoke-JnCompose exec -T db psql -U odoo -d jn_sales_dev -c "SELECT name,state FROM ir_module_module WHERE name LIKE 'jn_sale_%' ORDER BY name;"
    }
    'test' {
        Assert-LocalState
        if ($Module -notmatch '^jn_sale_(catalog|cabinet|ui)$') { throw 'Choose one of the three sales addons.' }
        Invoke-JnCompose up -d --wait db
        $testDb = 'jn_sales_test_' + (Get-Date -Format yyyyMMddHHmmss) + '_' + [Guid]::NewGuid().ToString('N').Substring(0,6)
        # Tests use a fresh, separate database and never drop the development DB.
        Invoke-JnOdoo db -c /etc/odoo/jingneng.conf init $testDb --language zh_CN --country CN
        $testTags = if ($Module -eq 'jn_sale_ui') { '/jn_sale_catalog,/jn_sale_cabinet,/jn_sale_ui' } else { "/$Module" }
        Invoke-JnOdoo -c /etc/odoo/jingneng.conf -d $testDb -i $Module --test-tags $testTags --stop-after-init --log-level=test
        Write-Host "Test database retained for inspection: $testDb"
    }
}
