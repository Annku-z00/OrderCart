$errors = $null
$null = [System.Management.Automation.Language.Parser]::ParseFile((Resolve-Path .perch\apply_test.ps1), [ref]$null, [ref]$errors)
foreach ($e in $errors) { Write-Host ("line " + $e.Extent.StartLineNumber + ": " + $e.Message) }
Write-Host ("errors: " + $errors.Count)
