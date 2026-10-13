# Первичный пуш проекта на GitHub (Windows PowerShell).
# Использование:
#   1) Установите Git: https://git-scm.com/download/win
#   2) Создайте пустой Private репозиторий на GitHub (без README)
#   3) В этой папке:
#        .\deploy\push_github.ps1 -RepoUrl "https://github.com/USER/black-russia-bot.git"

param(
    [Parameter(Mandatory = $true)]
    [string]$RepoUrl,
    [string]$Branch = "main"
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $Root

if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    Write-Host "Git не установлен. Скачайте: https://git-scm.com/download/win"
    exit 1
}

if (-not (Test-Path ".gitignore")) {
    Write-Host "Нет .gitignore — прерываю"
    exit 1
}

if (Test-Path ".env") {
    Write-Host "[ok] .env есть локально (в git не попадёт)"
}

if (-not (Test-Path ".git")) {
    git init
}

git add .
# sanity: .env не должен быть в индексе
$staged = git diff --cached --name-only
if ($staged -match '(^|/)\.env$') {
    Write-Host "ОШИБКА: .env попал в staging! Проверьте .gitignore"
    exit 1
}
if ($staged -match '\.db$') {
    Write-Host "ОШИБКА: *.db в staging — уберите из индекса"
    exit 1
}

git status
git commit -m "Prepare bot for VPS hosting" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Коммит не создан (возможно, нечего коммитить) — продолжаю"
}

git branch -M $Branch
$remote = git remote 2>$null
if (-not $remote) {
    git remote add origin $RepoUrl
} else {
    git remote set-url origin $RepoUrl
}

Write-Host "Пуш в $RepoUrl ..."
git push -u origin $Branch
Write-Host "Готово. Дальше на VPS: см. HOSTING.txt"
