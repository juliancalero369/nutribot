"""Pruebas de la interfaz web (servidor real en un puerto local, con un agente falso: sin LLM)."""

from __future__ import annotations

import http.client
import json
import shutil
import sys
import threading
import unicodedata
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nutrition_math import PERFILES_REFERENCIA, ConfigModelo, normalizar_parametros  # noqa: E402
from servidor_web import COOKIE, LimiteIntentos, ServidorMiku, Sesiones, plan_web  # noqa: E402
from solver_service import ConfigSolver, ResultadoPlan, optimizar_plan  # noqa: E402

requiere_solver = pytest.mark.skipif(not (shutil.which("zimpl") and shutil.which("scip")),
                                     reason="zimpl/scip no están en el PATH")

CLAVE = "piña-de-prueba"      # con ñ para probar la normalización; no es la contraseña real


class _AgenteFalso:
    """Imita la interfaz que usa el servidor: responder, reiniciar, mensajes y ultimo_resultado."""

    def __init__(self) -> None:
        self.mensajes: list[dict[str, Any]] = []
        self.ultimo_resultado: ResultadoPlan | None = None

    def reiniciar(self) -> None:
        self.mensajes = []
        self.ultimo_resultado = None

    def responder(self, texto: str) -> str:
        if texto == "falla":
            self.mensajes.append({"role": "user", "content": texto})
            raise RuntimeError("se cayó")
        self.mensajes += [{"role": "user", "content": texto}, {"role": "assistant", "content": "eco"}]
        if texto == "plan":
            self.ultimo_resultado = ResultadoPlan(ok=False, estado="infactible", mensaje="Sin solución.")
        return f"eco: {texto}"


@pytest.fixture()
def servidor():
    srv = ServidorMiku(("127.0.0.1", 0), CLAVE, Sesiones(_AgenteFalso, max_sesiones=2),
                       LimiteIntentos(max_fallos=3, ventana_s=60))
    hilo = threading.Thread(target=srv.serve_forever, daemon=True)
    hilo.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _pedir(srv: ServidorMiku, metodo: str, ruta: str, datos: Any = None, cookie: str | None = None,
           cabeceras: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    conexion = http.client.HTTPConnection(*srv.server_address[:2], timeout=10)
    h = dict(cabeceras or {})
    cuerpo = None
    if datos is not None:
        cuerpo = json.dumps(datos).encode("utf-8")
        h["Content-Type"] = "application/json"
    if cookie:
        h["Cookie"] = f"{COOKIE}={cookie}"
    conexion.request(metodo, ruta, body=cuerpo, headers=h)
    r = conexion.getresponse()
    resultado = r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
    conexion.close()
    return resultado


def _entrar(srv: ServidorMiku, clave: str = CLAVE) -> str:
    estado, cabeceras, _ = _pedir(srv, "POST", "/api/entrar", {"clave": clave})
    assert estado == 200
    assert "HttpOnly" in cabeceras["set-cookie"] and "SameSite=Strict" in cabeceras["set-cookie"]
    return cabeceras["set-cookie"].split(";", 1)[0].split("=", 1)[1]


def test_estaticos_y_cabeceras_de_seguridad(servidor):
    estado, cabeceras, cuerpo = _pedir(servidor, "GET", "/")
    assert estado == 200 and b"miku.js" in cuerpo
    assert "default-src 'self'" in cabeceras["content-security-policy"]
    assert cabeceras["x-frame-options"] == "DENY"
    assert _pedir(servidor, "GET", "/miku.js")[0] == 200
    for ruta in ("/../bot_agent.py", "/web/index.html", "/servidor_web.py"):
        assert _pedir(servidor, "GET", ruta)[0] == 404


def test_api_exige_sesion(servidor):
    assert _pedir(servidor, "POST", "/api/mensaje", {"texto": "hola"})[0] == 401
    assert _pedir(servidor, "POST", "/api/mensaje", {"texto": "hola"}, cookie="inventada")[0] == 401
    assert _pedir(servidor, "GET", "/api/plan.txt")[0] == 401
    assert json.loads(_pedir(servidor, "GET", "/api/estado")[2]) == {"autenticado": False, "saludo": ""}


def test_conversacion_completa(servidor):
    token = _entrar(servidor, unicodedata.normalize("NFD", CLAVE))   # la ñ escrita como n + tilde
    assert json.loads(_pedir(servidor, "GET", "/api/estado", cookie=token)[2])["autenticado"]

    estado, _, cuerpo = _pedir(servidor, "POST", "/api/mensaje", {"texto": "hola"}, cookie=token)
    assert estado == 200 and json.loads(cuerpo) == {"respuesta": "eco: hola", "ok": True, "plan": None}
    assert _pedir(servidor, "GET", "/api/plan.txt", cookie=token)[0] == 404

    datos = json.loads(_pedir(servidor, "POST", "/api/mensaje", {"texto": "plan"}, cookie=token)[2])
    assert datos["plan"] == {"ok": False, "perfil": [], "mensaje": "Sin solución.", "avisos": []}
    estado, cabeceras, cuerpo = _pedir(servidor, "GET", "/api/plan.txt", cookie=token)
    assert estado == 200 and "attachment" in cabeceras["content-disposition"] and "Sin solución." in cuerpo.decode()

    # Un error del agente no rompe la sesión y deshace el turno del historial.
    sesion = servidor.sesiones.obtener(token)
    n = len(sesion.agente.mensajes)
    datos = json.loads(_pedir(servidor, "POST", "/api/mensaje", {"texto": "falla"}, cookie=token)[2])
    assert not datos["ok"] and "se cayó" in datos["respuesta"] and len(sesion.agente.mensajes) == n

    assert _pedir(servidor, "POST", "/api/mensaje", {"texto": "x" * 2001}, cookie=token)[0] == 400
    assert _pedir(servidor, "POST", "/api/reiniciar", {}, cookie=token)[0] == 200
    assert sesion.agente.mensajes == []
    assert _pedir(servidor, "POST", "/api/salir", {}, cookie=token)[0] == 200
    assert _pedir(servidor, "POST", "/api/mensaje", {"texto": "hola"}, cookie=token)[0] == 401


def test_bloqueo_tras_intentos_fallidos(servidor):
    for _ in range(3):
        assert _pedir(servidor, "POST", "/api/entrar", {"clave": "otra"})[0] == 401
    assert _pedir(servidor, "POST", "/api/entrar", {"clave": CLAVE})[0] == 429   # bloqueada aunque acierte
    # Detrás del túnel cada visitante se identifica por CF-Connecting-IP: otro visitante sí entra.
    assert _pedir(servidor, "POST", "/api/entrar", {"clave": CLAVE},
                  cabeceras={"CF-Connecting-IP": "203.0.113.7"})[0] == 200


def test_peticiones_invalidas(servidor):
    assert _pedir(servidor, "POST", "/api/entrar", cabeceras={"Content-Type": "text/plain"})[0] == 415
    estado, _, _ = _pedir(servidor, "POST", "/api/entrar", cabeceras={"Content-Type": "application/json",
                                                                      "Content-Length": "999999"})
    assert estado == 413
    assert _pedir(servidor, "POST", "/api/no-existe", {})[0] == 404


def test_sesiones_caducan_y_tienen_limite():
    ahora = [0.0]
    sesiones = Sesiones(_AgenteFalso, max_sesiones=2, inactividad_s=100, reloj=lambda: ahora[0])
    a, b = sesiones.crear(), sesiones.crear()
    assert a and b and sesiones.crear() is None             # límite de conversaciones abiertas
    ahora[0] = 60
    assert sesiones.obtener(a) is not None                  # el uso renueva la sesión a
    ahora[0] = 120
    assert sesiones.obtener(b) is None and sesiones.obtener(a) is not None   # b caducó
    assert sesiones.crear() is not None


def test_limite_intentos_global():
    limite = LimiteIntentos(max_fallos=5, max_global=4)
    for i in range(4):
        limite.fallo(f"10.0.0.{i}")
    assert limite.bloqueado("10.0.0.99")


@requiere_solver
def test_plan_web_con_cifras_del_solver(tmp_path):
    perfil, _, _ = normalizar_parametros(PERFILES_REFERENCIA["P2"])
    resultado = optimizar_plan(perfil, ConfigModelo(), ConfigSolver(dir_corridas=tmp_path))
    plan = plan_web(resultado)
    assert plan["ok"] and len(plan["alimentos"]) == len(resultado.porciones)
    assert plan["costo_total"] == f"${resultado.costo_total_usd:.2f}"
    assert all(c["cumple"] for c in plan["chequeos"])
    json.dumps(plan)                                         # serializable para la respuesta HTTP
