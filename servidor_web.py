"""
servidor_web.py
===============

Interfaz web de Miku: la misma conversación de bot_agent.py en una página de chat, para usarla
desde el celular u otra computadora. Solo usa la biblioteca estándar de Python.

- Se entra con la contraseña de la variable NUTRI_CLAVE_WEB (nunca se guarda en el código).
- Cada navegador que entra tiene su propia conversación (sesión con cookie HttpOnly).
- Tras 5 contraseñas erróneas desde una misma dirección se bloquea esa dirección 15 minutos.
- El plan se muestra con las cifras exactas del solver: el LLM nunca produce cifras.
- Por defecto escucha solo en 127.0.0.1; con --tunel abre un túnel de Cloudflare (cloudflared)
  que da una dirección https pública sin abrir puertos del router.

Uso:
  python servidor_web.py                  # http://127.0.0.1:8000 (solo esta PC)
  python servidor_web.py --tunel          # además, dirección pública https://….trycloudflare.com
  python servidor_web.py --host 0.0.0.0   # visible en la red local (Wi-Fi)
  python servidor_web.py --motor claude-code
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Final

from bot_agent import (
    ESFUERZO_DEFECTO,
    GRUPOS_CORTOS,
    SALUDO,
    AgenteNutricional,
    ErrorClaudeCode,
    ErrorCredenciales,
    _configurar_consola,
    crear_agente,
    formatear_reporte,
    turno_seguro,
)
from data_foods import ALIMENTOS, COMPUESTOS
from nutrition_math import SBU_MENSUAL_USD, ConfigModelo, costo_relativo_sbu
from solver_service import ConfigSolver, ResultadoPlan, verificar_instalacion

CARPETA_WEB: Final[Path] = Path(__file__).resolve().parent / "web"
#: Archivos que se sirven (nada más de la carpeta es accesible).
ESTATICOS: Final[dict[str, tuple[str, str]]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/miku.js": ("miku.js", "text/javascript; charset=utf-8"),
    "/miku.css": ("miku.css", "text/css; charset=utf-8"),
}
COOKIE: Final[str] = "miku_sesion"
MAX_CUERPO: Final[int] = 16_000            # bytes por petición
MAX_MENSAJE: Final[int] = 2_000            # caracteres por mensaje del usuario
CABECERAS_SEGURIDAD: Final[dict[str, str]] = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}
AYUDA_CLAVE_WEB: Final[str] = ("Defina la contraseña de la página (una sola vez) y abra una terminal nueva:\n"
                               "  [Environment]::SetEnvironmentVariable('NUTRI_CLAVE_WEB', 'su contraseña', 'User')")
AYUDA_CLOUDFLARED: Final[str] = ("No se encontró 'cloudflared'. Instálelo con:  winget install --id Cloudflare.cloudflared"
                                 "  (o defina NUTRI_CLOUDFLARED con la ruta a cloudflared.exe)")


def _clave_normalizada(clave: str) -> bytes:
    # NFC: la "ñ" llega igual desde cualquier teclado (precompuesta o n + tilde combinada).
    return unicodedata.normalize("NFC", clave).encode("utf-8")


# ---------------------------------------------------------------------------
# Sesiones y límite de intentos
# ---------------------------------------------------------------------------

@dataclass
class Sesion:
    agente: AgenteNutricional
    ultimo_uso: float
    candado: threading.Lock = field(default_factory=threading.Lock)   # un turno a la vez


class Sesiones:
    """Una conversación por navegador; caducan tras ``inactividad_s`` sin uso."""

    def __init__(self, fabrica: Callable[[], AgenteNutricional], max_sesiones: int = 10,
                 inactividad_s: float = 2 * 3600, reloj: Callable[[], float] = time.monotonic) -> None:
        self.fabrica = fabrica
        self.max_sesiones = max_sesiones
        self.inactividad_s = inactividad_s
        self.reloj = reloj
        self._sesiones: dict[str, Sesion] = {}
        self._candado = threading.Lock()

    def _purgar(self) -> None:
        limite = self.reloj() - self.inactividad_s
        for token in [t for t, s in self._sesiones.items() if s.ultimo_uso < limite]:
            del self._sesiones[token]

    def crear(self) -> str | None:
        """Token de una sesión nueva, o None si ya hay ``max_sesiones`` activas."""
        with self._candado:
            self._purgar()
            if len(self._sesiones) >= self.max_sesiones:
                return None
            token = secrets.token_urlsafe(32)
            self._sesiones[token] = Sesion(self.fabrica(), self.reloj())
            return token

    def obtener(self, token: str | None) -> Sesion | None:
        with self._candado:
            self._purgar()
            sesion = self._sesiones.get(token or "")
            if sesion is not None:
                sesion.ultimo_uso = self.reloj()
            return sesion

    def cerrar(self, token: str | None) -> None:
        with self._candado:
            self._sesiones.pop(token or "", None)

    def __len__(self) -> int:
        with self._candado:
            self._purgar()
            return len(self._sesiones)


class LimiteIntentos:
    """Bloquea una dirección tras ``max_fallos`` contraseñas erróneas en ``ventana_s``; con
    ``max_global`` fallos en total (ataque desde muchas direcciones) se bloquea a todos."""

    def __init__(self, max_fallos: int = 5, ventana_s: float = 900, max_global: int = 30,
                 reloj: Callable[[], float] = time.monotonic) -> None:
        self.max_fallos = max_fallos
        self.ventana_s = ventana_s
        self.max_global = max_global
        self.reloj = reloj
        self._fallos: dict[str, list[float]] = {}
        self._candado = threading.Lock()

    def _recientes(self, ip: str) -> list[float]:
        limite = self.reloj() - self.ventana_s
        self._fallos = {k: [t for t in v if t > limite] for k, v in self._fallos.items()}
        self._fallos = {k: v for k, v in self._fallos.items() if v}
        return self._fallos.get(ip, [])

    def bloqueado(self, ip: str) -> bool:
        with self._candado:
            propios = self._recientes(ip)
            return len(propios) >= self.max_fallos or sum(map(len, self._fallos.values())) >= self.max_global

    def fallo(self, ip: str) -> None:
        with self._candado:
            self._recientes(ip)
            self._fallos.setdefault(ip, []).append(self.reloj())

    def exito(self, ip: str) -> None:
        with self._candado:
            self._fallos.pop(ip, None)


# ---------------------------------------------------------------------------
# Plan para la página (mismas cifras que formatear_reporte)
# ---------------------------------------------------------------------------

def plan_web(resultado: ResultadoPlan) -> dict[str, Any]:
    """Datos del plan ya formateados para mostrarlos como tablas en el navegador."""
    req, a = resultado.requerimientos, resultado.analisis
    perfil: list[str] = []
    if req is not None:
        p = req.perfil
        objetivo_txt = {"perdida": "pérdida de peso", "mantenimiento": "mantenimiento",
                        "ganancia": "ganancia muscular"}[req.objetivo_aplicado]
        perfil = [f"{p.sexo}, {p.edad} años, {p.peso_kg:g} kg, {p.altura_cm:g} cm · IMC {req.imc:.1f} "
                  f"({req.clasificacion_imc})",
                  f"Actividad: {p.actividad} (PAL {p.pal:g}) · Objetivo: {objetivo_txt} "
                  f"(Δ = {req.delta_aplicado:+.0f} kcal)",
                  f"Energía: BMR {req.bmr:.0f} kcal → GET {req.get:.0f} kcal → meta {req.energia_objetivo:.0f} kcal "
                  f"(rango {req.energia_min:.0f}–{req.energia_max:.0f})"]
    plan: dict[str, Any] = {"ok": resultado.ok, "perfil": perfil, "mensaje": "" if resultado.ok else resultado.mensaje,
                            "avisos": list(req.avisos) if req is not None else []}
    if not resultado.ok:
        return plan

    alimentos = []
    for f in resultado.porciones:
        cantidad = f"{f['gramos']:.0f} g" if f["gramos"] >= 10 else f"{f['gramos']:.1f} g"
        if f.get("ml"):
            cantidad += f" ({f['ml']:.0f} ml)"
        alimentos.append({"alimento": f["alimento"], "cantidad": cantidad, "costo": f"${f['costo_usd']:.3f}",
                          "grupo": GRUPOS_CORTOS[f["grupo_mddw"]]})
    costo = resultado.costo_total_usd or 0.0
    plan.update(alimentos=alimentos, costo_total=f"${costo:.2f}",
                costo_detalle=f"{costo_relativo_sbu(costo):.1f} % del SBU diario de ${SBU_MENSUAL_USD / 30:.2f} · "
                              f"{len(resultado.porciones)} alimentos")
    notas: list[str] = []
    if a is not None:
        chequeos = []
        for c in a.chequeos:
            entero = c.unidad in {"kcal", "mg", "grupos", "alimentos"}
            valor = f"{c.valor:.0f} {c.unidad}" if entero else f"{c.valor:.1f} {c.unidad}"
            chequeos.append({"criterio": c.criterio, "valor": valor, "limite": c.limite, "cumple": c.cumple})
        plan["chequeos"] = chequeos
        notas.append(f"Macros: proteína {a.proteina_g:.0f} g ({a.pct_proteina:.0f} % E) · grasa {a.grasa_g:.0f} g "
                     f"({a.pct_grasa:.0f} % E) · carbohidratos {a.carbohidratos_g:.0f} g "
                     f"({a.pct_carbohidratos:.0f} % E)")
        notas.append(f"Diversidad MDD-W: {len(a.grupos_mddw)}/10 grupos → "
                     + ", ".join(GRUPOS_CORTOS[g] for g in a.grupos_mddw))
        cubiertos = len(COMPUESTOS) - len(resultado.compuestos_no_cubiertos)
        texto_comp = f"Compuestos funcionales: {cubiertos}/{len(COMPUESTOS)} cubiertos"
        if resultado.compuestos_no_cubiertos:
            texto_comp += " (sin cubrir: " + ", ".join(resultado.compuestos_no_cubiertos) + ")"
        notas.append(texto_comp)
    if req is not None:
        if req.detalle_exclusiones:
            nombres = {x.id: x.nombre for x in ALIMENTOS}
            excluidos = sorted({nombres.get(i, str(i)) for _, _, ids in req.detalle_exclusiones for i in ids})
            notas.append(f"Excluidos ({len(excluidos)}): " + ", ".join(excluidos))
        plan["reglas"] = list(req.reglas)
    plan["notas"] = notas
    return plan


def reporte_descargable(resultado: ResultadoPlan) -> str:
    """El reporte de consola sin la ruta local del modelo ZIMPL (no se expone la carpeta de la PC)."""
    return "\n".join(linea for linea in formatear_reporte(resultado).splitlines()
                     if not linea.startswith(" Modelo ZIMPL:"))


# ---------------------------------------------------------------------------
# Servidor HTTP
# ---------------------------------------------------------------------------

class ServidorMiku(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, direccion: tuple[str, int], clave: str, sesiones: Sesiones,
                 limite: LimiteIntentos | None = None) -> None:
        super().__init__(direccion, ManejadorMiku)
        self.clave = _clave_normalizada(clave)
        self.sesiones = sesiones
        self.limite = limite or LimiteIntentos()


class ManejadorMiku(BaseHTTPRequestHandler):
    server: ServidorMiku
    server_version = "NutriBot"
    sys_version = ""

    # -- utilidades -------------------------------------------------------------
    def log_message(self, formato: str, *args: Any) -> None:   # una línea por petición, sin cuerpos
        sys.stderr.write(f"[{time.strftime('%H:%M:%S')}] {self._ip()} {formato % args}\n")

    def _ip(self) -> str:
        # Detrás del túnel todo llega desde 127.0.0.1: Cloudflare informa la dirección real.
        if self.client_address[0] in {"127.0.0.1", "::1"}:
            return self.headers.get("CF-Connecting-IP") or self.client_address[0]
        return self.client_address[0]

    def _https(self) -> bool:
        return self.headers.get("X-Forwarded-Proto", "").lower() == "https"

    def _token(self) -> str | None:
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except Exception:
            return None
        return cookie[COOKIE].value if COOKIE in cookie else None

    def _enviar(self, estado: int, cuerpo: bytes, tipo: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(estado)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(cuerpo)))
        for nombre, valor in {**CABECERAS_SEGURIDAD, **(extra or {})}.items():
            self.send_header(nombre, valor)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(cuerpo)

    def _json(self, estado: int, datos: dict[str, Any], extra: dict[str, str] | None = None) -> None:
        self._enviar(estado, json.dumps(datos, ensure_ascii=False).encode("utf-8"),
                     "application/json; charset=utf-8", extra)

    def _leer_json(self) -> dict[str, Any] | None:
        """Cuerpo JSON de la petición; None (y respuesta de error ya enviada) si no es válido."""
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "Se esperaba JSON."})
            return None
        try:
            largo = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            largo = -1
        if not 0 <= largo <= MAX_CUERPO:
            self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Mensaje demasiado largo."})
            self.close_connection = True
            return None
        try:
            datos = json.loads(self.rfile.read(largo) or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            datos = None
        if not isinstance(datos, dict):
            self._json(HTTPStatus.BAD_REQUEST, {"error": "JSON no válido."})
            return None
        return datos

    def _cookie(self, token: str, max_age: int) -> dict[str, str]:
        atributos = f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}"
        return {"Set-Cookie": atributos + ("; Secure" if self._https() else "")}

    # -- rutas --------------------------------------------------------------------
    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        ruta = self.path.split("?", 1)[0]
        if ruta in ESTATICOS:
            nombre, tipo = ESTATICOS[ruta]
            self._enviar(HTTPStatus.OK, (CARPETA_WEB / nombre).read_bytes(), tipo)
        elif ruta == "/api/estado":
            sesion = self.server.sesiones.obtener(self._token())
            self._json(HTTPStatus.OK, {"autenticado": sesion is not None, "saludo": SALUDO if sesion else ""})
        elif ruta == "/api/plan.txt":
            sesion = self.server.sesiones.obtener(self._token())
            if sesion is None:
                self._json(HTTPStatus.UNAUTHORIZED, {"error": "Inicie sesión."})
            elif sesion.agente.ultimo_resultado is None:
                self._json(HTTPStatus.NOT_FOUND, {"error": "Aún no hay un plan."})
            else:
                self._enviar(HTTPStatus.OK, reporte_descargable(sesion.agente.ultimo_resultado).encode("utf-8"),
                             "text/plain; charset=utf-8",
                             {"Content-Disposition": 'attachment; filename="plan_nutribot.txt"'})
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "No existe."})

    def do_POST(self) -> None:
        ruta = self.path.split("?", 1)[0]
        acciones = {"/api/entrar": self._entrar, "/api/mensaje": self._mensaje,
                    "/api/reiniciar": self._reiniciar, "/api/salir": self._salir}
        if ruta not in acciones:
            self._json(HTTPStatus.NOT_FOUND, {"error": "No existe."})
            return
        datos = self._leer_json()
        if datos is not None:
            acciones[ruta](datos)

    def _entrar(self, datos: dict[str, Any]) -> None:
        ip = self._ip()
        limite = self.server.limite
        if limite.bloqueado(ip):
            self._json(HTTPStatus.TOO_MANY_REQUESTS,
                       {"error": "Demasiados intentos fallidos. Espere 15 minutos y vuelva a intentar."})
            return
        clave = datos.get("clave")
        if not isinstance(clave, str) or not hmac.compare_digest(_clave_normalizada(clave), self.server.clave):
            limite.fallo(ip)
            time.sleep(0.5)                       # frena los intentos automáticos
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "Contraseña incorrecta."})
            return
        limite.exito(ip)
        self.server.sesiones.cerrar(self._token())
        token = self.server.sesiones.crear()
        if token is None:
            self._json(HTTPStatus.SERVICE_UNAVAILABLE,
                       {"error": "Hay demasiadas conversaciones abiertas. Intente más tarde."})
            return
        self._json(HTTPStatus.OK, {"saludo": SALUDO},
                   self._cookie(token, int(self.server.sesiones.inactividad_s)))

    def _sesion(self) -> Sesion | None:
        sesion = self.server.sesiones.obtener(self._token())
        if sesion is None:
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "La sesión expiró. Vuelva a ingresar la contraseña."})
        return sesion

    def _mensaje(self, datos: dict[str, Any]) -> None:
        sesion = self._sesion()
        if sesion is None:
            return
        texto = datos.get("texto")
        if not isinstance(texto, str) or not texto.strip():
            self._json(HTTPStatus.BAD_REQUEST, {"error": "Escriba un mensaje."})
            return
        if len(texto) > MAX_MENSAJE:
            self._json(HTTPStatus.BAD_REQUEST, {"error": f"El mensaje supera {MAX_MENSAJE} caracteres."})
            return
        if not sesion.candado.acquire(blocking=False):
            self._json(HTTPStatus.CONFLICT, {"error": "NutriBot todavía está respondiendo tu mensaje anterior."})
            return
        try:
            agente = sesion.agente
            previo = agente.ultimo_resultado
            respuesta, ok = turno_seguro(agente, texto.strip())
            nuevo = agente.ultimo_resultado
            plan = plan_web(nuevo) if nuevo is not None and nuevo is not previo else None
        finally:
            sesion.candado.release()
        self._json(HTTPStatus.OK, {"respuesta": respuesta, "ok": ok, "plan": plan})

    def _reiniciar(self, _datos: dict[str, Any]) -> None:
        sesion = self._sesion()
        if sesion is None:
            return
        with sesion.candado:
            sesion.agente.reiniciar()
        self._json(HTTPStatus.OK, {"saludo": SALUDO})

    def _salir(self, _datos: dict[str, Any]) -> None:
        self.server.sesiones.cerrar(self._token())
        self._json(HTTPStatus.OK, {}, self._cookie("", 0))


# ---------------------------------------------------------------------------
# Túnel de Cloudflare
# ---------------------------------------------------------------------------

_RE_URL_TUNEL: Final[re.Pattern[str]] = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


def localizar_cloudflared() -> str | None:
    """Ruta de cloudflared (PATH, NUTRI_CLOUDFLARED o la carpeta donde lo instala winget)."""
    encontrado = shutil.which(os.environ.get("NUTRI_CLOUDFLARED", "cloudflared"))
    if encontrado:
        return encontrado
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        candidato = Path(base or "") / "cloudflared" / "cloudflared.exe"
        if base and candidato.is_file():
            return str(candidato)
    return None


def abrir_tunel(puerto: int, al_conectar: Callable[[str], None]) -> subprocess.Popen[str]:
    """Inicia un túnel rápido de Cloudflare hacia el puerto local; ``al_conectar`` recibe la URL pública."""
    ejecutable = localizar_cloudflared()
    if ejecutable is None:
        raise FileNotFoundError(AYUDA_CLOUDFLARED)
    proceso = subprocess.Popen(
        [ejecutable, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{puerto}"],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def leer() -> None:      # hay que vaciar stderr siempre, o cloudflared se bloquea al escribir
        avisado = False
        for linea in proceso.stderr or ():
            coincidencia = _RE_URL_TUNEL.search(linea)
            if coincidencia and not avisado:
                avisado = True
                al_conectar(coincidencia.group(0))

    threading.Thread(target=leer, daemon=True).start()
    return proceso


def _ip_local() -> str:
    """IP de esta PC en la red local (para abrir la página desde el celular en el mismo Wi-Fi)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))          # no envía nada: solo elige la interfaz de salida
            return s.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def main(argv: list[str] | None = None) -> int:
    _configurar_consola()
    parser = argparse.ArgumentParser(description="NutriBot en el navegador (con contraseña NUTRI_CLAVE_WEB).")
    parser.add_argument("--host", default="127.0.0.1",
                        help="127.0.0.1 = solo esta PC o el túnel (defecto); 0.0.0.0 = también la red local")
    parser.add_argument("--puerto", type=int, default=8000)
    parser.add_argument("--tunel", action="store_true", help="Publicar en internet con un túnel de Cloudflare")
    parser.add_argument("--motor", default="gemini", choices=["gemini", "claude-code", "api"])
    parser.add_argument("--modelo", default=None)
    parser.add_argument("--esfuerzo", default=ESFUERZO_DEFECTO, choices=["low", "medium", "high", "xhigh", "max"])
    parser.add_argument("--max-sesiones", type=int, default=10, help="Conversaciones abiertas a la vez")
    args = parser.parse_args(argv)

    clave = os.environ.get("NUTRI_CLAVE_WEB", "")
    if not clave:
        print(f"[Web] No hay contraseña configurada (NUTRI_CLAVE_WEB).\n{AYUDA_CLAVE_WEB}")
        return 1
    config_solver = ConfigSolver()
    for programa, info in verificar_instalacion(config_solver).items():
        if not info["ok"]:
            print(f"[Aviso] {programa} no disponible: {info.get('error')}")

    def fabrica() -> AgenteNutricional:
        return crear_agente(args.motor, args.modelo, ConfigModelo(), config_solver, esfuerzo=args.esfuerzo,
                            mostrar=lambda _texto: None)    # el plan se envía como datos, no se imprime

    try:
        fabrica()                                 # comprueba la clave del motor antes de abrir el servidor
    except ErrorCredenciales as exc:
        print(exc)
        return 1
    except ErrorClaudeCode as exc:
        print(f"[Claude Code] {exc}")
        return 1

    try:
        servidor = ServidorMiku((args.host, args.puerto), clave, Sesiones(fabrica, args.max_sesiones))
    except OSError as exc:
        print(f"[Web] No se pudo abrir el puerto {args.puerto}: {exc}. Pruebe con --puerto 8080.")
        return 1
    print(f"NutriBot en el navegador · motor: {args.motor} · Ctrl+C para detener")
    print(f"  En esta PC:      http://127.0.0.1:{args.puerto}")
    if args.host == "0.0.0.0":
        print(f"  En la red local: http://{_ip_local()}:{args.puerto}  (permita Python en el Firewall de Windows)")
    tunel = None
    if args.tunel:
        try:
            tunel = abrir_tunel(args.puerto, lambda url: print(f"  Por internet:    {url}\n"
                                                                "  (la dirección cambia cada vez que se inicia)",
                                                                flush=True))
            print("  Abriendo el túnel de Cloudflare…", flush=True)
        except FileNotFoundError as exc:
            print(f"[Túnel] {exc}")
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("\nServidor detenido.")
    finally:
        servidor.server_close()
        if tunel is not None:
            tunel.terminate()
    return 0


if __name__ == "__main__":
    sys.exit(main())
