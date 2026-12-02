# Abre NutriBot en el navegador con un túnel de Cloudflare (dirección pública https://….trycloudflare.com).
# Uso:  .\iniciar_web.ps1                 (motor Gemini)
#       .\iniciar_web.ps1 claude-code     (suscripción de Claude)
# Cierre esta ventana o pulse Ctrl+C para apagar el servidor.
param([string]$Motor = "gemini")

Set-Location $PSScriptRoot
$Host.UI.RawUI.WindowTitle = "NutriBot - servidor web ($Motor)"
# Las variables del usuario definidas después de abrir la terminal (contraseña, claves) se leen aquí.
foreach ($nombre in "NUTRI_CLAVE_WEB", "GEMINI_API_KEY", "ANTHROPIC_API_KEY") {
    $valor = [Environment]::GetEnvironmentVariable($nombre, "User")
    if ($valor) { Set-Item "env:$nombre" $valor }
}
$env:PYTHONIOENCODING = "utf-8"
[Console]::OutputEncoding = [Text.Encoding]::UTF8   # tildes y ñ correctas en la ventana y en el log
$log = Join-Path $PSScriptRoot "servidor_web.log"
& .\venv\Scripts\python.exe -u servidor_web.py --tunel --motor $Motor | Tee-Object -FilePath $log
