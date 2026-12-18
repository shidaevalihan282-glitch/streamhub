# Автодеплой StreamHub на сервер одной командой:   .\deploy.ps1
# Что делает:
#   1) проверяет синтаксис app.py у тебя на компьютере;
#   2) упаковывает app.py, translations.py, requirements.txt и статику сайта (категории, hls.min.js, обложка, значки);
#   3) отправляет на сервер и запускает deploy/remote-deploy.sh: резервная копия -> замена -> перезапуск
#      -> проверка, что сайт отвечает; при ошибке сам возвращает прошлую версию;
#   4) проверяет https://streamonetaphub.com снаружи.
# Загрузки пользователей (static/avatars, static/covers) и база данных НЕ трогаются.
# Параметры:  -NoStatic  выложить только код;  -Server root@IP  другой сервер.
param(
    [string]$Server = "root@31.76.20.7",
    [string]$Site = "https://streamonetaphub.com/",
    [switch]$NoStatic
)
$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
function Say($m, $c = "Cyan") { Write-Host "[deploy] $m" -ForegroundColor $c }

# 1. Синтаксис app.py
# настоящий Python, а не заглушка Microsoft Store из WindowsApps (она печатает «Python» и падает)
$py = Get-Command python, py -All -CommandType Application -ErrorAction SilentlyContinue |
      Where-Object { $_.Source -notlike "*\WindowsApps\*" } | Select-Object -First 1 -ExpandProperty Source
if (-not $py) { Say "не найден Python (нужен для проверки синтаксиса), выкладка отменена" Red; exit 1 }
Say "проверка синтаксиса app.py"
& $py -I -c "import ast,sys; [ast.parse(open(f, encoding='utf-8').read()) for f in sys.argv[1:]]" "$root\app.py" "$root\translations.py"
if ($LASTEXITCODE -ne 0) { Say "в app.py синтаксическая ошибка, выкладка отменена" Red; exit 1 }

# 2. Сборка пакета во временной папке
$ts = Get-Date -Format "yyyyMMdd-HHmmss"
$tmp = Join-Path $env:TEMP "streamhub-deploy-$ts"
$pkg = Join-Path $tmp "pkg"
New-Item -ItemType Directory -Force $pkg | Out-Null
Copy-Item "$root\app.py", "$root\translations.py", "$root\requirements.txt" $pkg
if (-not $NoStatic) {
    New-Item -ItemType Directory -Force "$pkg\static" | Out-Null
    if (Test-Path "$root\static\categories") { Copy-Item "$root\static\categories" "$pkg\static\" -Recurse }
    foreach ($f in "hls.min.js", "default_cover.png", "icon-180.png", "icon-192.png", "icon-512.png") {
        if (Test-Path "$root\static\$f") { Copy-Item "$root\static\$f" "$pkg\static\" }
    }
}
# серверный скрипт: без BOM и с переводами строк Linux
$sh = [IO.File]::ReadAllText("$root\deploy\remote-deploy.sh").Replace("`r`n", "`n")
[IO.File]::WriteAllText("$pkg\remote-deploy.sh", $sh, (New-Object Text.UTF8Encoding $false))
$tar = Join-Path $tmp "pkg.tar.gz"
# tar из Windows: tar из Git Bash принимает «C:» в пути за адрес удалённого компьютера
& "$env:SystemRoot\System32\tar.exe" -czf $tar -C $pkg .
if ($LASTEXITCODE -ne 0) { Say "не удалось упаковать файлы" Red; exit 1 }
Say ("пакет готов: {0:N0} КБ" -f ((Get-Item $tar).Length / 1KB))

# 3. Отправка и запуск на сервере
$remote = "/tmp/streamhub-deploy-$ts"
Say "отправка на $Server"
scp -q -o BatchMode=yes $tar "${Server}:$remote.tar.gz"
if ($LASTEXITCODE -ne 0) { Say "не удалось отправить файлы (SSH-ключ? сервер доступен?)" Red; exit 1 }
ssh -o BatchMode=yes $Server "mkdir -p $remote && tar -xzf $remote.tar.gz -C $remote && rm -f $remote.tar.gz && bash $remote/remote-deploy.sh $remote"
$code = $LASTEXITCODE
Remove-Item $tmp -Recurse -Force
if ($code -ne 0) { Say "выкладка НЕ удалась (код $code), на сервере оставлена прошлая версия" Red; exit $code }

# 4. Проверка сайта снаружи
try {
    $r = Invoke-WebRequest $Site -UseBasicParsing -TimeoutSec 20
    Say "сайт $Site отвечает: $($r.StatusCode)" Green
} catch {
    Say "сервер обновлён, но $Site снаружи не ответил: $($_.Exception.Message)" Yellow
    exit 2
}
