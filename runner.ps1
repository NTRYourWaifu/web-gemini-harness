# 包殼（harness.py → jobs.py）叫這支跑網頁 Gemini 的指令：輸出逐行寫進 log，不走管道。
# 管道會被 Gemini 開的子程式繼承、沒關就讓包殼等不完（11-28 踩過），所以改寫檔；包殼讀檔回給 Gemini。
param(
    [Parameter(Mandatory)][string]$Script,
    [Parameter(Mandatory)][string]$Log
)
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$OutputEncoding = [Text.Encoding]::UTF8
$PSStyle.OutputRendering = 'PlainText'
$ProgressPreference = 'SilentlyContinue'

$w = [IO.StreamWriter]::new($Log, $true, [Text.UTF8Encoding]::new($false))
$w.AutoFlush = $true
$global:LASTEXITCODE = 0
$code = 0
try {
    & $Script *>&1 | Out-String -Stream -Width 300 | ForEach-Object { $w.WriteLine($_) }
    if ($LASTEXITCODE) { $code = $LASTEXITCODE }
} catch {
    $w.WriteLine(($_ | Out-String).TrimEnd())
    $code = 1
} finally {
    $w.Dispose()
}
exit $code
