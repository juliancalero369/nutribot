"""
solver_service.py
=================

Puente entre Python y los binarios locales de ZIMPL y SCIP (Windows 10/11 o Linux):

    modelo.zpl --(zimpl -t lp -o modelo modelo.zpl)--> modelo.lp
    modelo.lp  --(scip -c "read modelo.lp optimize write solution sol.txt quit")--> sol.txt

Decisiones de robustez para Windows:
* Cada corrida usa su propia carpeta y ambos programas se ejecutan con ``cwd`` en
  ella y nombres de archivo *relativos*: así las rutas con espacios o tildes
  (p. ej. ``C:\\Users\\José Pérez\\...``) nunca llegan al intérprete de comandos de SCIP.
* ``subprocess.run`` con lista de argumentos (sin shell), ``timeout``,
  ``encoding="utf-8", errors="replace"`` (la consola de Windows usa cp1252/cp850)
  y ``CREATE_NO_WINDOW`` para no abrir ventanas de consola.
* Los ejecutables se buscan en el PATH (``shutil.which`` respeta PATHEXT, así que
  ``zimpl`` encuentra ``zimpl.exe``) o en las variables NUTRI_ZIMPL / NUTRI_SCIP.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Final, Sequence

from data_foods import ALIMENTOS, COMPUESTOS, GRUPOS_MDDW, Alimento
from nutrition_math import (
    DESCRIPCION_HOLGURAS,
    AnalisisDieta,
    ConfigModelo,
    PerfilUsuario,
    Requerimientos,
    analizar_dieta,
    calcular_requerimientos,
    costo_relativo_sbu,
    generar_modelo_zpl,
)

_FLAGS_PROCESO: Final[int] = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
_UMBRAL_CERO: Final[float] = 1e-6
#: Nombre de las carpetas que crea resolver_zpl (solo esas se borran al limpiar).
_RE_CARPETA_CORRIDA: Final[re.Pattern[str]] = re.compile(r"^\d{8}_\d{6}_[0-9a-f]{6}$")


def _max_corridas_defecto() -> int:
    """NUTRI_MAX_CORRIDAS (0 = sin límite); 50 si no está definida o no es un entero."""
    try:
        return max(0, int(os.environ.get("NUTRI_MAX_CORRIDAS", "50")))
    except ValueError:
        return 50


# ---------------------------------------------------------------------------
# Excepciones y configuración
# ---------------------------------------------------------------------------

class ErrorSolver(RuntimeError):
    """Fallo al generar o resolver el modelo (incluye la salida del programa)."""

    def __init__(self, mensaje: str, etapa: str, codigo: int | None = None, salida: str = "") -> None:
        super().__init__(mensaje)
        self.etapa = etapa
        self.codigo = codigo
        self.salida = salida


class EjecutableNoEncontrado(ErrorSolver):
    """zimpl o scip no están en el PATH ni en la ruta configurada."""


@dataclass
class ConfigSolver:
    zimpl: str = field(default_factory=lambda: os.environ.get("NUTRI_ZIMPL", "zimpl"))
    scip: str = field(default_factory=lambda: os.environ.get("NUTRI_SCIP", "scip"))
    timeout_zimpl_s: float = 60.0
    timeout_scip_s: float = 120.0
    limite_tiempo_scip_s: float = 60.0
    dir_corridas: Path = field(
        default_factory=lambda: Path(os.environ.get("NUTRI_DIR_CORRIDAS", str(Path.cwd() / "corridas"))))
    conservar_archivos: bool = True
    max_corridas: int = field(default_factory=_max_corridas_defecto)   # carpetas conservadas (0 = todas)


@dataclass
class SolucionSCIP:
    estado: str                  # optimo | infactible | no_acotado | limite_tiempo | sin_solucion | desconocido
    estado_scip: str
    objetivo: float | None
    valores: dict[str, float]


@dataclass
class ResultadoSolver:
    estado: str
    estado_scip: str
    objetivo: float | None
    valores: dict[str, float]
    tiempo_total_s: float
    tiempo_zimpl_s: float
    tiempo_scip_s: float
    archivos: dict[str, str]
    salida_scip: str


# ---------------------------------------------------------------------------
# Ejecución de procesos
# ---------------------------------------------------------------------------

def localizar_ejecutable(nombre_o_ruta: str) -> str:
    """Ruta absoluta del ejecutable o EjecutableNoEncontrado con instrucciones."""
    candidato = Path(nombre_o_ruta).expanduser()
    if candidato.is_file():
        return str(candidato.resolve())
    encontrado = shutil.which(nombre_o_ruta)
    if encontrado:
        return encontrado
    raise EjecutableNoEncontrado(
        f"No se encontró '{nombre_o_ruta}'. Agregue la carpeta 'bin' de SCIPOptSuite al PATH "
        f"(p. ej. C:\\Program Files\\SCIPOptSuite 10.0.2\\bin) o defina la variable "
        f"NUTRI_{Path(nombre_o_ruta).stem.upper()} con la ruta completa al .exe.",
        etapa=Path(nombre_o_ruta).stem)


def _ejecutar(comando: Sequence[str], cwd: Path, timeout: float, etapa: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            list(comando), cwd=str(cwd), capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, check=False, creationflags=_FLAGS_PROCESO,
        )
    except FileNotFoundError as exc:
        raise EjecutableNoEncontrado(f"No se pudo ejecutar {comando[0]}: {exc}", etapa) from exc
    except PermissionError as exc:
        raise ErrorSolver(f"Permiso denegado al ejecutar {comando[0]} (¿antivirus o carpeta protegida?): {exc}",
                          etapa) from exc
    except subprocess.TimeoutExpired as exc:
        salida = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        raise ErrorSolver(f"{etapa} superó el tiempo máximo de {timeout:g} s.", etapa, None, salida) from exc
    except OSError as exc:
        raise ErrorSolver(f"Error del sistema al ejecutar {comando[0]}: {exc}", etapa) from exc


def _primer_error(salida: str, max_lineas: int = 6) -> str:
    lineas = [l.strip() for l in salida.splitlines()
              if re.search(r"error|\*\*\*|warning|aborted|cannot|unknown", l, re.IGNORECASE)]
    return " | ".join(lineas[:max_lineas]) or salida.strip()[-400:]


def ejecutar_zimpl(zpl: Path, config: ConfigSolver) -> Path:
    """Traduce el .zpl a formato LP. Devuelve la ruta del .lp generado."""
    exe = localizar_ejecutable(config.zimpl)
    lp = zpl.with_suffix(".lp")
    if lp.exists():
        lp.unlink()
    proceso = _ejecutar([exe, "-t", "lp", "-o", zpl.stem, zpl.name], zpl.parent, config.timeout_zimpl_s, "zimpl")
    salida = (proceso.stdout or "") + (proceso.stderr or "")
    if proceso.returncode != 0 or "*** Error" in salida or not lp.is_file():
        raise ErrorSolver(f"ZIMPL terminó con código {proceso.returncode}: {_primer_error(salida)}",
                          "zimpl", proceso.returncode, salida)
    return lp


def _estado_desde_texto(texto: str) -> str:
    t = texto.lower()
    if "optimal solution found" in t:
        return "optimo"
    if "infeasible or unbounded" in t or "unbounded" in t:
        return "no_acotado"
    if "infeasible" in t:
        return "infactible"
    if "time limit" in t or "gap limit" in t or "node limit" in t:
        return "limite_tiempo"
    if "no solution available" in t:
        return "sin_solucion"
    return "desconocido"


_RE_VARIABLE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<nombre>\S+)\s+(?P<valor>[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?|[-+]?inf(?:inity)?)\b")


def parsear_solucion(texto: str) -> SolucionSCIP:
    """Interpreta el archivo escrito por 'write solution' de SCIP.

    Formato:
        solution status: optimal solution found
        objective value:                    1.8523
        x#8                                    100   (obj:0.00117)
    Las variables con valor 0 no se escriben (se asumen 0).
    """
    estado_txt, objetivo, valores = "", None, {}
    for linea in texto.splitlines():
        linea = linea.strip()
        if not linea:
            continue
        minus = linea.lower()
        if minus.startswith("solution status"):
            estado_txt = linea.split(":", 1)[1].strip()
            continue
        if minus.startswith("objective value"):
            try:
                objetivo = float(linea.split(":", 1)[1].split()[0])
            except (IndexError, ValueError):
                objetivo = None
            continue
        if minus.startswith("no solution"):
            estado_txt = estado_txt or "no solution available"
            continue
        coincidencia = _RE_VARIABLE.match(linea)
        if coincidencia:
            valores[coincidencia.group("nombre")] = float(coincidencia.group("valor").replace("infinity", "inf"))
    estado = _estado_desde_texto(estado_txt) if estado_txt else ("optimo" if valores else "sin_solucion")
    if estado == "desconocido" and objetivo is not None:
        estado = "optimo"
    return SolucionSCIP(estado=estado, estado_scip=estado_txt, objetivo=objetivo, valores=valores)


def ejecutar_scip(lp: Path, config: ConfigSolver, nombre_sol: str = "sol.txt") -> tuple[SolucionSCIP, str]:
    """Resuelve el .lp con SCIP y parsea sol.txt. Devuelve (solución, salida de consola)."""
    exe = localizar_ejecutable(config.scip)
    sol = lp.parent / nombre_sol
    if sol.exists():
        sol.unlink()
    comandos = (f"set limits time {config.limite_tiempo_scip_s:g} "
                f"read {lp.name} optimize write solution {sol.name} quit")
    proceso = _ejecutar([exe, "-c", comandos], lp.parent, config.timeout_scip_s, "scip")
    salida = (proceso.stdout or "") + (proceso.stderr or "")
    if proceso.returncode != 0:
        raise ErrorSolver(f"SCIP terminó con código {proceso.returncode}: {_primer_error(salida)}",
                          "scip", proceso.returncode, salida)
    # Nota: SCIP siempre imprime "user parameter file <scip.set> not found"; eso no es un error.
    if re.search(r"error reading|no problem exists|syntax error|problem reading", salida, re.IGNORECASE):
        raise ErrorSolver(f"SCIP no pudo leer el modelo: {_primer_error(salida)}", "scip", 0, salida)
    estado_consola = ""
    coincidencia = re.search(r"SCIP Status\s*:\s*(.+)", salida)
    if coincidencia:
        estado_consola = coincidencia.group(1).strip()
    if not sol.is_file():
        estado = _estado_desde_texto(estado_consola) if estado_consola else "desconocido"
        return SolucionSCIP(estado, estado_consola, None, {}), salida
    solucion = parsear_solucion(sol.read_text(encoding="utf-8", errors="replace"))
    if estado_consola:
        estado_scip = _estado_desde_texto(estado_consola)
        if estado_scip == "limite_tiempo":
            solucion.estado = "limite_tiempo" if solucion.valores else "sin_solucion"
        elif estado_scip in {"infactible", "no_acotado"}:
            solucion.estado = estado_scip
        solucion.estado_scip = estado_consola
    return solucion, salida


def limpiar_corridas(dir_corridas: Path, conservar: int, actual: Path | None = None) -> int:
    """Borra las carpetas de corrida más antiguas y deja las ``conservar`` más recientes.

    Solo toca carpetas con el nombre que genera resolver_zpl (``AAAAMMDD_HHMMSS_xxxxxx``), que
    ordenado alfabéticamente es cronológico. ``actual`` (la recién creada) nunca se borra, aunque
    comparta segundo con otra. Devuelve cuántas borró; ``conservar`` = 0 no borra nada.
    """
    if conservar <= 0 or not Path(dir_corridas).is_dir():
        return 0
    carpetas = sorted(p for p in Path(dir_corridas).iterdir()
                      if p.is_dir() and _RE_CARPETA_CORRIDA.match(p.name) and p != actual)
    antiguas = carpetas[:len(carpetas) - (conservar - 1 if actual is not None else conservar)]
    for carpeta in antiguas:
        shutil.rmtree(carpeta, ignore_errors=True)
    return len(antiguas)


def resolver_zpl(texto_zpl: str, config: ConfigSolver | None = None, nombre: str = "modelo") -> ResultadoSolver:
    """Escribe el .zpl en una carpeta de corrida, ejecuta ZIMPL y SCIP y devuelve la solución."""
    config = config or ConfigSolver()
    inicio = time.perf_counter()
    if config.conservar_archivos:
        marca = datetime.now().strftime("%Y%m%d_%H%M%S")
        carpeta = Path(config.dir_corridas) / f"{marca}_{uuid.uuid4().hex[:6]}"
        carpeta.mkdir(parents=True, exist_ok=True)
        limpiar_corridas(Path(config.dir_corridas), config.max_corridas, actual=carpeta)
    else:
        carpeta = Path(tempfile.mkdtemp(prefix="nutri_"))
    try:
        zpl = carpeta / f"{nombre}.zpl"
        zpl.write_text(texto_zpl, encoding="ascii", errors="replace", newline="\n")
        t0 = time.perf_counter()
        lp = ejecutar_zimpl(zpl, config)
        t1 = time.perf_counter()
        solucion, salida = ejecutar_scip(lp, config)
        t2 = time.perf_counter()
        archivos = {"carpeta": str(carpeta), "zpl": str(zpl), "lp": str(lp), "sol": str(carpeta / "sol.txt")} \
            if config.conservar_archivos else {}
        return ResultadoSolver(
            estado=solucion.estado, estado_scip=solucion.estado_scip, objetivo=solucion.objetivo,
            valores=solucion.valores, tiempo_total_s=time.perf_counter() - inicio,
            tiempo_zimpl_s=t1 - t0, tiempo_scip_s=t2 - t1, archivos=archivos, salida_scip=salida)
    finally:
        if not config.conservar_archivos:
            shutil.rmtree(carpeta, ignore_errors=True)


def _indexadas(valores: dict[str, float], prefijo: str) -> dict[str, float]:
    """{'x#8': 100.0} → {'8': 100.0}. ZIMPL separa con '#' índices numéricos y con '$' textuales."""
    salida = {}
    for nombre, valor in valores.items():
        if nombre.startswith((prefijo + "#", prefijo + "$")):
            salida[nombre[len(prefijo) + 1:].strip('"')] = valor
    return salida


# ---------------------------------------------------------------------------
# Servicio de alto nivel: perfil → plan óptimo verificado
# ---------------------------------------------------------------------------

@dataclass
class ResultadoPlan:
    ok: bool
    estado: str
    mensaje: str
    requerimientos: Requerimientos | None = None
    costo_total_usd: float | None = None
    porciones: list[dict[str, Any]] = field(default_factory=list)
    gramos: dict[int, float] = field(default_factory=dict)          # x_i exactos (sin redondeo)
    analisis: AnalisisDieta | None = None
    compuestos_no_cubiertos: list[str] = field(default_factory=list)
    diagnostico: list[dict[str, Any]] = field(default_factory=list)
    tiempo_s: float = 0.0
    archivos: dict[str, str] = field(default_factory=dict)
    bloques: list[str] = field(default_factory=list)

    def a_dict(self) -> dict[str, Any]:
        """Representación JSON-serializable (para el LLM, archivos o pruebas)."""
        return {
            "ok": self.ok,
            "estado": self.estado,
            "mensaje": self.mensaje,
            "costo_total_usd": None if self.costo_total_usd is None else round(self.costo_total_usd, 4),
            "porcentaje_sbu_diario": None if self.costo_total_usd is None
            else round(costo_relativo_sbu(self.costo_total_usd), 2),
            "porciones": self.porciones,
            "requerimientos": self.requerimientos.a_dict() if self.requerimientos else None,
            "analisis": self.analisis.a_dict() if self.analisis else None,
            "compuestos_no_cubiertos": self.compuestos_no_cubiertos,
            "diagnostico": self.diagnostico,
            "tiempo_s": round(self.tiempo_s, 3),
            "archivos": self.archivos,
            "bloques": self.bloques,
        }


def _tabla_porciones(porciones: dict[int, float], alimentos: Sequence[Alimento],
                     config: ConfigModelo) -> list[dict[str, Any]]:
    por_id = {a.id: a for a in alimentos}
    filas = []
    for i, gramos in porciones.items():
        a = por_id[i]
        filas.append({
            "id": i,
            "alimento": a.nombre,
            "gramos": round(gramos, 1),
            "ml": round(gramos / a.densidad, 0) if a.es_liquido else None,
            "costo_usd": round(a.costo_g * config.multiplicador_precio.get(i, 1.0) * gramos, 4),
            "kcal": round(a.kcal_g * gramos, 1),
            "proteina_g": round(a.proteina_g * gramos, 1),
            "grupo_mddw": a.grupo_mddw,
            "grupo": GRUPOS_MDDW[a.grupo_mddw],
        })
    filas.sort(key=lambda f: (f["grupo_mddw"] == 0, f["grupo_mddw"], -f["gramos"]))
    return filas


def _diagnosticar(req: Requerimientos, config: ConfigModelo, alimentos: Sequence[Alimento],
                  config_solver: ConfigSolver) -> list[dict[str, Any]]:
    """Resuelve el modelo elástico y reporta qué restricciones habría que relajar."""
    elastico = replace(config, modo_elastico=True)
    resultado = resolver_zpl(generar_modelo_zpl(req, elastico, alimentos), config_solver, "diagnostico")
    if resultado.estado not in {"optimo", "limite_tiempo"}:
        return [{"restriccion": "estructura", "descripcion":
                 "Ni relajando las metas nutricionales existe solución: revise exclusiones e inclusiones.",
                 "holgura": None}]
    holguras = _indexadas(resultado.valores, "d")
    salida = []
    for clave, valor in holguras.items():
        if valor > 1e-4:
            unidad = {"sodio": "mg", "proteina": "g", "mddw": "grupos", "canasta": "alimentos"}.get(clave, "kcal")
            salida.append({"restriccion": clave, "descripcion": DESCRIPCION_HOLGURAS.get(clave, clave),
                           "holgura": round(valor, 2), "unidad": unidad})
    return salida


def optimizar_plan(perfil: PerfilUsuario, config_modelo: ConfigModelo | None = None,
                   config_solver: ConfigSolver | None = None, alimentos: Sequence[Alimento] = ALIMENTOS,
                   diagnosticar: bool = True) -> ResultadoPlan:
    """Pipeline completo: θ → cotas → .zpl → ZIMPL → SCIP → porciones → verificación."""
    config_modelo = config_modelo or ConfigModelo()
    config_solver = config_solver or ConfigSolver()
    inicio = time.perf_counter()
    req = calcular_requerimientos(perfil, config_modelo, alimentos)
    bloques = config_modelo.bloques_activos()
    if req.fuera_de_alcance:
        condiciones = ", ".join(req.fuera_de_alcance)
        return ResultadoPlan(False, "fuera_de_alcance",
                             f"Condición que requiere evaluación profesional: {condiciones}. "
                             "No se genera un plan automático.", requerimientos=req, bloques=bloques)

    resultado = resolver_zpl(generar_modelo_zpl(req, config_modelo, alimentos), config_solver)
    if resultado.estado in {"optimo", "limite_tiempo"} and resultado.valores:
        porciones = {int(k): v for k, v in _indexadas(resultado.valores, "x").items() if v > _UMBRAL_CERO}
        analisis = analizar_dieta(porciones, req, config_modelo, alimentos)
        s = _indexadas(resultado.valores, "s")
        no_cubiertos = [COMPUESTOS[int(j) - 1] for j, v in s.items() if v > 0.5] \
            if config_modelo.usar_compuestos else list(analisis.compuestos_faltantes)
        mensaje = "Plan óptimo encontrado." if resultado.estado == "optimo" else \
            "Se alcanzó el límite de tiempo: se reporta la mejor solución factible encontrada."
        if not analisis.cumple_todo:
            fallas = [c.criterio for c in analisis.chequeos if not c.cumple]
            mensaje += " ADVERTENCIA: la verificación independiente detectó incumplimientos: " + ", ".join(fallas)
        return ResultadoPlan(
            ok=True, estado=resultado.estado, mensaje=mensaje, requerimientos=req,
            costo_total_usd=analisis.costo_usd, porciones=_tabla_porciones(porciones, alimentos, config_modelo),
            gramos=porciones, analisis=analisis, compuestos_no_cubiertos=no_cubiertos,
            tiempo_s=time.perf_counter() - inicio, archivos=resultado.archivos, bloques=bloques)

    if resultado.estado in {"infactible", "no_acotado", "sin_solucion"}:
        diagnostico = _diagnosticar(req, config_modelo, alimentos, config_solver) if diagnosticar else []
        partes = [f"{d['descripcion']} (faltan/sobran {d['holgura']} {d.get('unidad', '')})".strip()
                  for d in diagnostico if d.get("holgura") is not None]
        mensaje = "No existe una dieta que cumpla todas las restricciones con los alimentos disponibles."
        if partes:
            mensaje += " Restricciones en conflicto: " + "; ".join(partes) + "."
        return ResultadoPlan(False, "infactible", mensaje, requerimientos=req, diagnostico=diagnostico,
                             tiempo_s=time.perf_counter() - inicio, archivos=resultado.archivos, bloques=bloques)

    return ResultadoPlan(False, resultado.estado,
                         f"SCIP devolvió un estado no esperado: '{resultado.estado_scip or resultado.estado}'.",
                         requerimientos=req, tiempo_s=time.perf_counter() - inicio,
                         archivos=resultado.archivos, bloques=bloques)


def verificar_instalacion(config: ConfigSolver | None = None) -> dict[str, Any]:
    """Comprueba que zimpl y scip existen y responden (versión)."""
    config = config or ConfigSolver()
    informe: dict[str, Any] = {}
    for clave, exe, argumento in (("zimpl", config.zimpl, "-V"), ("scip", config.scip, "-v")):
        try:
            ruta = localizar_ejecutable(exe)
            proceso = _ejecutar([ruta, argumento], Path.cwd(), 30, clave)
            texto = ((proceso.stdout or "") + (proceso.stderr or "")).strip()
            version = next((l for l in texto.splitlines() if re.search(r"\d+\.\d+", l)), texto[:80])
            informe[clave] = {"ok": proceso.returncode == 0, "ruta": ruta, "version": version.strip()}
        except ErrorSolver as exc:
            informe[clave] = {"ok": False, "ruta": None, "version": None, "error": str(exc)}
    return informe
