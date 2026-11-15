# Guía del Desarrollador — Puesta en marcha en Windows 10/11

Asistente nutricional híbrido: **LLM en la nube (API de Claude, tool use)** para conversar y extraer
θ = [m, h, a, sexo, PAL, Δ, patologías, exclusiones] + **motor determinista (ZIMPL + SCIP)** que
resuelve el MILP de mínimo costo con salvaguardas OMS/FAO.

```text
 Usuario ──► bot_agent.py ──► API de Claude (claude-opus-5-5) ──► llamada optimizar_dieta(θ)
                 │                                                     │
                 │   validación θ + control anti-alucinación ◄─────────┘
                 ▼
         nutrition_math.py  BMR, E = PAL·BMR + Δ, cotas OMS, reglas clínicas, genera modelo.zpl
                 ▼
         solver_service.py  zimpl -t lp -o modelo modelo.zpl → modelo.lp
                            scip -c "read modelo.lp optimize write solution sol.txt quit"
                            parseo de sol.txt → porciones → verificación independiente
                 ▼
         reporte determinista en consola + resumen compacto al LLM para su comentario
```

| Archivo | Contenido |
|---|---|
| `data_foods.py` | 95 alimentos (copia fiel del CSV) + grupo MDD-W, azúcares libres, porciones, densidad, rendimiento, etiquetas; `cargar_csv()` y `validar_datos()` |
| `nutrition_math.py` | θ y su validación, Mifflin-St Jeor, cotas OMS/FAO, patologías, exclusiones, generador ZIMPL, `analizar_dieta()` |
| `solver_service.py` | `subprocess.run` de zimpl/scip, timeouts, errores, parseo de `sol.txt`, diagnóstico de infactibilidad |
| `bot_agent.py` | herramienta `optimizar_dieta` (JSON Schema), memoria, bucle CLI, reportes, `--demo`, `--diagnostico` |
| `servidor_web.py` + `web\` | interfaz web con contraseña (biblioteca estándar), una conversación por navegador, túnel de Cloudflare (sección 5.1) |
| `experimentos.py` | E1-E4 del paper → CSV en `resultados\` |
| `tests\` | 64 pruebas `pytest` (unidades, integración con SCIP real, conversaciones contra APIs simuladas y servidor web) |

---

## 1. Requisitos

- Windows 10/11 de 64 bits y conexión a internet.
- Python 3.10 a 3.13 (python.org; marque *Add python.exe to PATH*).
- SCIP Optimization Suite 10.0.x para Windows (incluye `scip.exe` y `zimpl.exe`).
- Una clave de la API de Claude (platform.claude.com). El uso se cobra por tokens.

## 2. Verificar ZIMPL y SCIP

Abra **PowerShell** (o CMD) en cualquier carpeta:

```powershell
where.exe zimpl          # en PowerShell use where.exe: 'where' es un alias de Where-Object
where.exe scip
zimpl -V                 # salida esperada: 3.7.1
scip -v                  # salida esperada: SCIP version 10.0.2 [precision: 8 byte] ... [LP solver: SoPlex 8.0.2]
```

En CMD los comandos son los mismos (`where zimpl` también funciona). Prueba mínima de la cadena
completa, igual a la que hace el sistema:

```powershell
mkdir $env:TEMP\prueba_scip -Force; cd $env:TEMP\prueba_scip
Set-Content prueba.zpl 'var x >= 0; var y >= 0; maximize z: 3*x + 2*y; subto c1: x + y <= 4; subto c2: x + 3*y <= 6;'
zimpl -t lp -o prueba prueba.zpl
scip -c "read prueba.lp optimize write solution sol.txt quit"
Get-Content sol.txt      # objective value: 12  /  x 4
```

**Si Windows no encuentra los programas** (`"zimpl" no se reconoce como un comando...`):

1. Ubique la carpeta `bin` de la instalación, normalmente `C:\Program Files\SCIPOptSuite 10.0.2\bin`.
2. Agréguela al PATH del usuario y **abra una terminal nueva** (y reinicie VS Code/Jupyter):

   ```powershell
   $bin = "C:\Program Files\SCIPOptSuite 10.0.2\bin"
   [Environment]::SetEnvironmentVariable("Path", [Environment]::GetEnvironmentVariable("Path","User") + ";$bin", "User")
   ```

   (Interfaz gráfica: *Inicio → "variables de entorno" → Variables de entorno → Path → Nuevo*.)
3. Alternativa sin tocar el PATH: indique la ruta exacta a cada ejecutable.

   ```powershell
   setx NUTRI_ZIMPL "C:\Program Files\SCIPOptSuite 10.0.2\bin\zimpl.exe"
   setx NUTRI_SCIP  "C:\Program Files\SCIPOptSuite 10.0.2\bin\scip.exe"
   ```

## 3. Motor del chat: Gemini, Claude Code (suscripción) o API de Claude

**Por defecto (`--motor gemini`)** el chat usa la API de Gemini de Google AI Studio, en su modo
compatible con OpenAI (librería `openai`). El nivel gratuito es permanente, con límites de
peticiones por minuto y por día (se ven en AI Studio). **En el nivel gratuito Google puede usar lo
que se envía para mejorar sus productos**: no lo use con datos de salud de personas reales sin
avisarles, o active la facturación.

1. Entre en [aistudio.google.com](https://aistudio.google.com) con una cuenta de Google y cree una
   clave en *Get API key*.
2. Guárdela y **abra una terminal nueva**:

   ```powershell
   setx GEMINI_API_KEY "AIza..."
   ```

3. Compruébela con `python bot_agent.py --diagnostico` (consulta el modelo sin gastar tokens).

El modelo por defecto es el alias `gemini-flash-latest` (el Flash vigente); se cambia con
`--modelo` (p. ej. `gemini-flash-lite-latest`) o con `NUTRI_MODELO_GEMINI`. `--esfuerzo` se envía
como `reasoning_effort` (`xhigh` y `max` equivalen a `high`). Gemini 3 devuelve una firma de
pensamiento en cada llamada a herramienta (`extra_content`); el agente la conserva en el historial
porque la API la exige en el turno siguiente.

**Alternativa (`--motor claude-code`)**: el chat usa Claude Code con la sesión iniciada con su
suscripción de Claude (Pro/Max): no necesita clave de API ni tiene costo adicional; el uso cuenta
para los límites de la suscripción. Requisito: el comando `claude` instalado y con sesión iniciada
(`claude` → `/login`). Cada turno ejecuta `claude -p` sin herramientas y tarda unos 5 s.
`--modelo sonnet` u `--modelo opus` elige el modelo; sin `--modelo` se usa el de su cuenta.

**Alternativa (`--motor api`)**: API de Claude, que se paga aparte de la suscripción:

1. Cree una clave en platform.claude.com (*API Keys*) y cargue saldo en *Billing*.
2. Guárdela como variable de entorno del usuario y **abra una terminal nueva**:

   ```powershell
   setx ANTHROPIC_API_KEY "sk-ant-..."
   ```

3. Compruébela con `python bot_agent.py --diagnostico` (consulta el modelo sin gastar tokens).

El modelo por defecto es `claude-opus-5-5` con esfuerzo `low` (respuestas rápidas). Se cambia con
`--modelo` (p. ej. `claude-sonnet-5-5` o `claude-haiku-5-5`, más baratos) o con la variable
`NUTRI_MODELO`, y el esfuerzo con `--esfuerzo`. En Opus 5.5 y Sonnet 5.5 se activa el reintento
automático del servidor (`fallbacks: "default"`) si el modelo rechaza una petición. Cada turno tarda
unos pocos segundos; el MILP tarda menos de 1 s.

## 4. Entorno virtual de Python

PowerShell, dentro de la carpeta del proyecto:

```powershell
cd C:\Users\TuUsuario\asistente_nutricional
python -m venv venv                  # o: py -3.12 -m venv venv
.\venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

Si aparece *"no se puede cargar el archivo Activate.ps1 porque la ejecución de scripts está
deshabilitada"*:

```powershell
Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
```

En CMD: `python -m venv venv`, `venv\Scripts\activate.bat`, `pip install -r requirements.txt`.

## 5. Verificar y ejecutar

```powershell
python bot_agent.py --diagnostico    # Python, zimpl, scip, MILP de prueba y la API de Gemini
python -m pytest -q tests            # 64 pruebas (las de solver se omiten si zimpl/scip faltan)
python bot_agent.py --demo           # perfiles P1-P4 del paper, sin LLM
python bot_agent.py                  # chat
```

Salida esperada de `--diagnostico`:

```text
 [OK] zimpl : 3.7.1  (C:\Program Files\SCIPOptSuite 10.0.2\bin\zimpl.exe)
 [OK] scip  : SCIP version 10.0.2 [precision: 8 byte] [memory: block] [mode: optimized] [LP solver: SoPlex 8.0.2] ...
 [OK] MILP de prueba (P2): optimo, costo $1.49, 0.08 s
 [OK] API de Gemini: modelo gemini-flash-latest disponible (...)
```

Con `--diagnostico --motor claude-code` se comprueba Claude Code con un turno real mínimo (sesión
de la suscripción y respuesta JSON; gasta muy poco de su uso) y con `--motor api`, la API de Claude.

Opciones de `bot_agent.py`:

| Opción | Uso |
|---|---|
| `--motor claude-code` / `--motor api` | Claude Code con la suscripción / API de Claude (`ANTHROPIC_API_KEY`) en lugar de Gemini |
| `--modelo gemini-flash-lite-latest` | otro modelo (Gemini: id o `NUTRI_MODELO_GEMINI`; Claude Code: alias como `sonnet`; `--motor api`: id como `claude-haiku-5-5` o `NUTRI_MODELO`) |
| `--esfuerzo medium` | esfuerzo de razonamiento: `low` (defecto), `medium`, `high`, `xhigh`, `max` (en Gemini, los dos últimos = `high`) |
| `--plan "@theta.json"` | resuelve un plan sin LLM a partir de un JSON con los campos de `optimizar_dieta` (uso desde Claude Code con la suscripción, sin clave de API) |
| `--sin-resumen` | no pide el comentario final al LLM (más rápido) |
| `--max-alimentos 15` | tamaño máximo de la canasta K |
| `--lambda 10` | penalización Λ (USD) por compuesto no cubierto |
| `--margen-robusto 0.05` | endurece las cotas del MILP para tolerar errores de porción |
| `--dir-corridas D:\corridas` / `--no-conservar` | dónde guardar o si borrar `modelo.zpl`, `modelo.lp`, `sol.txt` |

Cada corrida se guarda en `corridas\AAAAMMDD_HHMMSS_xxxxxx\` con `modelo.zpl`, `modelo.lp`,
`modelo.tbl` y `sol.txt` (útil para auditar o citar en el paper). Se conservan las **50 más
recientes** y las anteriores se borran al crear una nueva; el límite se cambia con la variable
`NUTRI_MAX_CORRIDAS` (`0` = conservar todas). Solo se borran carpetas con ese formato de nombre.
Copie fuera de `corridas\` las que quiera guardar para el paper.

### 5.1 Usar Miku desde otros dispositivos (página web)

`servidor_web.py` sirve el mismo chat en una página (carpeta `web\`) que se abre desde el navegador
del celular o de otra computadora. Todo sigue corriendo en esta PC (LLM por la API, ZIMPL y SCIP
locales), así que la PC debe estar encendida y con el servidor abierto. Solo usa la biblioteca
estándar de Python.

**Una sola vez:**

```powershell
# Contraseña de la página (se guarda en las variables del usuario, nunca en el código ni en git)
[Environment]::SetEnvironmentVariable('NUTRI_CLAVE_WEB', 'su contraseña', 'User')
# Túnel de Cloudflare para publicar la página en internet (no requiere cuenta)
winget install --id Cloudflare.cloudflared
```

Abra una terminal nueva después de ambos pasos. Se usa `SetEnvironmentVariable` y no `setx`
porque `setx` puede estropear caracteres como la `ñ`.

**Cada vez:**

```powershell
python servidor_web.py --tunel        # muestra la dirección pública https://….trycloudflare.com
python servidor_web.py                # solo esta PC: http://127.0.0.1:8000
python servidor_web.py --host 0.0.0.0 # misma red Wi-Fi: http://<IP de la PC>:8000 (permita Python en el firewall)
python servidor_web.py --tunel --motor claude-code   # con la suscripción de Claude en lugar de Gemini
```

La dirección del túnel rápido **cambia cada vez que se inicia**; envíela de nuevo a quien la use.
Para una dirección fija hace falta un túnel con nombre en una cuenta de Cloudflare y un dominio
propio. Opciones: `--puerto` (8000), `--motor`, `--modelo`, `--esfuerzo`, `--max-sesiones` (10
conversaciones abiertas a la vez). `NUTRI_CLOUDFLARED` indica la ruta de `cloudflared.exe` si no se
encuentra.

Cómo funciona y qué protege:

- **Contraseña** (`NUTRI_CLAVE_WEB`): sin ella el servidor no arranca. Se compara en tiempo
  constante y normalizada (NFC). Tras 5 errores desde una misma dirección esta se bloquea
  15 minutos, y con 30 errores en total se bloquea a todos. Detrás del túnel, la dirección real
  del visitante viene en la cabecera `CF-Connecting-IP`, que solo se acepta si la conexión llega
  desde `127.0.0.1`.
- **Sesiones**: al entrar se crea un agente propio para ese navegador, con una cookie `HttpOnly`,
  `SameSite=Strict` y `Secure` (por https). Caduca tras 2 h sin uso. Solo se procesa un mensaje a
  la vez por sesión y como máximo `MAX_MENSAJE` = 2000 caracteres.
- **Cifras**: `plan_web()` arma las tablas a partir del `ResultadoPlan` (las mismas cifras de
  `formatear_reporte`). El LLM sigue sin producir números y el control de anclaje es el mismo
  de la consola. *Descargar plan* entrega el reporte de texto sin la ruta local del `.zpl`.
- **Página**: se sirven solo `index.html`, `miku.js` y `miku.css`, con CSP `default-src 'self'`.
  El texto del LLM y del usuario se inserta con `textContent`, nunca como HTML.
- El servidor escucha solo en `127.0.0.1` salvo con `--host`. El túnel sale desde la PC, así que no
  hay que abrir puertos del router.

> **Privacidad:** por la página pasan datos de salud de quien la use. Con Gemini gratuito,
> Google puede usar esos datos; avíselo a los usuarios o use `--motor claude-code`. Comparta la
> dirección y la contraseña solo con quien deba usarla, y cambie la contraseña si se filtra:
> vuelva a ejecutar `SetEnvironmentVariable` y reinicie el servidor.

## 6. Experimentos del paper (E1-E4)

```powershell
python experimentos.py --todos                                   # E1-E4, 300 viajes/perfil (≈ 3-8 min)
python experimentos.py --e1 --e2 --perfiles P1,P4
python experimentos.py --e4 --n 300 --semilla 2026 --margen-robusto 0.05
python experimentos.py --todos --excel-es                        # CSV con ';' y coma decimal
```

| Archivo en `resultados\` | Contenido |
|---|---|
| `E1_ablacion.csv` | línea base tipo Stigler → modelo completo, incumplimientos frente a todas las salvaguardas |
| `E2_perfiles.csv`, `E2_perfiles_alimentos.csv` | P1-P4: costo, % SBU, nutrientes, MDD-W, compuestos y alimentos |
| `E3_canasta.csv` | K = 10..21: factibilidad, costo, compuestos sin cubrir, objetivo MILP (costo + Λ·Σs), restricciones en conflicto |
| `E4_montecarlo_viajes.csv`, `E4_montecarlo_resumen.csv` | precio ±15 %, desabasto 10 %, porción ±15 %: costo medio, CV, P5-P95, % de cumplimiento |

Los perfiles P1-P4 están en `nutrition_math.PERFILES_REFERENCIA` (edítelos para que coincidan con
el paper). Con la misma semilla los resultados son reproducibles; `resultados_referencia\` trae una
corrida completa (SCIP 10.0.2, semilla 2026) para comparar con la suya.

## 7. El modelo implementado

| Paper | Código (ZIMPL generado) |
|---|---|
| x_i ≥ 0 (porción) | `var x[I] real >= 0` en gramos/día |
| y_i ∈ {0,1} (selección) | `var y[I] binary`, con `lo[i]*y[i] <= x[i] <= up[i]*y[i]` |
| s_j ∈ {0,1}, Λ | `var s[J] binary`, `sum a[i,j]*y[i] + s[j] >= 1`, objetivo `+ LAMBDA*sum s[j]` |
| grupos MDD-W | `var z[G] binary`, `sum_{i∈g} x[i] >= 15*z[g]`, `sum z[g] >= 5` (umbral FAO de 15 g) |
| E ± 5 % | `EMIN <= sum kcal[i]*x[i] <= EMAX` |
| Sodio, azúcares libres, grasa | `sum sodio*x <= NA_MAX`; `sum (4*azl − 0.10*kcal)*x <= 0`; `sum (9*grasa − 0.30*kcal)*x <= 0` |
| Exclusiones | `y[i] == 0` para i ∈ EXCL |
| K (E3) | `sum y[i] <= KMAX` |

Extensiones (todas configurables en `ConfigModelo`; describirlas en el paper si se usan):

- **Proteína mínima** (0.83/1.2/1.6 g/kg según objetivo, ≥ 1.0 g/kg desde 65 años, peso ajustado si
  IMC ≥ 30) y **grasa ≥ 15 % E** (`usar_macros`).
- **Topes por categoría** (`data_foods.TOPES_CATEGORIA`): aceites ≤ 30 g, legumbres secas ≤ 150 g,
  harinas ≤ 100 g, azúcar ≤ 25 g... evitan apilar sustitutos.
- **Piso energético** 1200/1500 kcal y sin déficit con IMC < 18.5.
- **Patologías**: hipertensión (Na ≤ 1500 mg), diabetes (azúcares libres ≤ 5 % E), dislipidemia
  (excluye alimentos altos en grasa saturada), celiaquía, intolerancia a la lactosa. Embarazo,
  lactancia, enfermedad renal, TCA y cáncer → fuera de alcance.
- **Diagnóstico elástico**: si el MILP es infactible se resuelve una versión con holguras
  penalizadas y se reporta qué meta habría que relajar.
- **Margen robusto** m: mínimos ×(1+m) y máximos ×(1−m) dentro del MILP; la verificación usa las
  cotas nominales.

`ConfigModelo(usar_macros=False)` quita la proteína y la grasa mínimas para acercarse a la lista
de restricciones del paper (las cotas de porción y los topes por categoría forman parte del bloque
de porciones); la línea base de E1 apaga todos los bloques salvo la energía.

## 8. Datos

- El dataset vive en memoria en `data_foods.py` (idéntico a `datos\Datos Proyecto.csv`, que está en
  Windows-1252). Para usar una versión ampliada del CSV:
  `ALIMENTOS = cargar_csv(Path("datos/Datos Proyecto.csv"))` y pase `alimentos=ALIMENTOS` a
  `optimizar_plan`. Lee UTF-8 o cp1252 y localiza las columnas por nombre; los productos nuevos
  reciben grupo y porción según su categoría (con advertencia): complete su entrada en `_META`.
- `python data_foods.py` imprime el conteo por grupo y la revisión de calidad.
- Correcciones aplicadas (desactivables con `cargar_alimentos(aplicar_correcciones=False)`):
  grasa del patacón (56.32 → 14.04 g, cierre de Atwater), precio por peso vivo de cerdo y pollo
  (÷0.56 y ÷0.50) y precio de quinua seca frente a nutrientes de quinua cocida (÷3.07).
- Los azúcares libres son estimaciones (definición OMS); verifíquelos con etiquetas INEN.

## 9. Solución de problemas en Windows

| Síntoma | Causa y solución |
|---|---|
| `"zimpl"/"scip" no se reconoce como un comando` | PATH sin la carpeta `bin`; ver sección 2 y abrir terminal nueva |
| Funciona en la terminal pero Python dice *No se encontró 'scip'* | VS Code/Jupyter se abrió antes de cambiar el PATH: reinícielo, o use `NUTRI_SCIP` |
| `PermissionError` al crear `corridas` | Ejecute el proyecto desde una carpeta de usuario (no `C:\Program Files`); evite carpetas de OneDrive en sincronización o use `--dir-corridas` |
| El antivirus bloquea o demora `zimpl.exe`/`scip.exe` | Permita los ejecutables; la primera ejecución puede tardar más por el análisis |
| `Activate.ps1 no se puede cargar` | `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` o use CMD con `activate.bat` |
| Tildes o símbolos raros (`Ã³`, `?`) | Use Windows Terminal; en CMD ejecute `chcp 65001`; defina `$env:PYTHONUTF8=1`. Para Excel use `--excel-es` |
| `[Claude Code] No se encontró el comando 'claude'` | Instale Claude Code o defina `NUTRI_CLAUDE` con la ruta a `claude.exe` |
| `[Claude Code] ... devolvió un error` (sesión, límite de uso) | Abra `claude` y use `/login`; si alcanzó el límite de la suscripción, espere a que se renueve |
| `No hay clave configurada (GEMINI_API_KEY)` | `setx GEMINI_API_KEY "AIza..."` y abra una terminal nueva (sección 3) |
| `[API de Gemini] Error 400/403 ... API key` | La clave no es válida o fue revocada: cree otra en AI Studio |
| `[API de Gemini] Límite gratuito alcanzado` | Se superó el límite por minuto o por día del nivel gratuito: espere (el diario se renueva cada día) |
| `[API de Gemini] Error 400 ... thought_signature` | El historial perdió la firma de pensamiento de una llamada a herramienta: escriba `reiniciar` y avise al desarrollador |
| `No hay clave configurada (ANTHROPIC_API_KEY)` (solo `--motor api`) | `setx ANTHROPIC_API_KEY "sk-ant-..."` y abra una terminal nueva (sección 3) |
| `La clave ANTHROPIC_API_KEY no es válida` | Revise la clave en platform.claude.com; vuelva a ejecutar `setx` |
| `Error 400` sobre saldo o crédito | Cargue saldo en *Billing* de platform.claude.com |
| `Límite de uso alcanzado` | Espere un momento; los límites dependen del nivel de su cuenta |
| `Sin conexión` | Revise internet, proxy o firewall (la API usa `api.anthropic.com`) |
| El modelo inventa datos | El control de anclaje bloquea valores no escritos por el usuario y se los vuelve a preguntar |
| Respuestas lentas | `--sin-resumen` ahorra una llamada por plan; `--modelo claude-haiku-5-5` responde más rápido |
| `ZIMPL terminó con código ...` | Revise el `.zpl` de la carpeta de la corrida; ejecute `zimpl -t lp -o modelo modelo.zpl` allí para ver la línea del error |
| `SCIP superó el tiempo máximo` | Aumente `ConfigSolver.limite_tiempo_scip_s` (el MILP normal tarda < 1 s) |
| "No existe una dieta que cumpla..." | Exclusiones demasiado restrictivas o K muy pequeño; el reporte indica qué restricción falla |
| Rutas con espacios o tildes (`C:\Users\José Pérez`) | Soportadas: cada programa corre con `cwd` en la carpeta de la corrida y nombres relativos |
| `[Web] No hay contraseña configurada (NUTRI_CLAVE_WEB)` | Defínala con `SetEnvironmentVariable` (sección 5.1) y abra una terminal nueva |
| `[Túnel] No se encontró 'cloudflared'` | `winget install --id Cloudflare.cloudflared` y abra una terminal nueva, o defina `NUTRI_CLOUDFLARED` |
| La dirección `trycloudflare.com` dejó de abrir | El servidor se cerró o se reinició (la dirección cambia en cada inicio): vuelva a ejecutar `python servidor_web.py --tunel` |
| "Demasiados intentos fallidos" en la página | 5 contraseñas erróneas: espere 15 minutos (o reinicie el servidor) |
| "Hay demasiadas conversaciones abiertas" | Se alcanzó `--max-sesiones`; las sesiones caducan tras 2 h sin uso o al pulsar *Salir* |
| `No se pudo abrir el puerto 8000` | Otro programa lo usa: `--puerto 8080` |
