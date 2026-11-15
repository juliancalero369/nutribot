"""Pruebas del agente: anclaje anti-alucinación y conversación completa contra una API de Claude simulada.

El servidor falso implementa POST /v1/messages con el mismo JSON que la API de Anthropic, de modo que se
ejercita el SDK oficial `anthropic` (serialización de mensajes, tool_use y tool_result) sin gastar tokens.
"""

from __future__ import annotations

import json
import shutil
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import anthropic
import openai
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot_agent import (  # noqa: E402
    PROMPT_SISTEMA,
    AgenteClaudeCode,
    AgenteGemini,
    AgenteNutricional,
    numeros_mencionados,
    verificar_anclaje,
)
from data_foods import normalizar_texto  # noqa: E402
from solver_service import ConfigSolver  # noqa: E402

requiere_solver = pytest.mark.skipif(not (shutil.which("zimpl") and shutil.which("scip")),
                                     reason="zimpl/scip no están en el PATH")


# --------------------------------------------------------------------------- unidades
def test_numeros_en_digitos_y_palabras():
    numeros = numeros_mencionados(["Peso 70,5 kilos y mido 1.75", "tengo treinta y dos años",
                                   "mido un metro sesenta y ocho", "peso 160 libras"])
    for esperado in (70.5, 175, 32, 168, 72.6):
        assert any(abs(n - esperado) < 0.11 for n in numeros), esperado


def test_anclaje_detecta_valores_inventados():
    textos = ["peso 70 kg, mido 175 cm", "tengo 30 años y soy hombre"]
    assert verificar_anclaje({"peso_kg": 70, "altura_cm": 175, "edad": 30, "sexo": "masculino"}, textos) == {}
    problemas = verificar_anclaje({"peso_kg": 82, "altura_cm": 175, "edad": 30, "sexo": "femenino"},
                                  ["peso 70 kg, mido 175 cm", "tengo 30 años"])
    assert set(problemas) == {"peso_kg", "sexo"}


def test_anclaje_altura_solo_con_decimales_o_unidad():
    datos = {"peso_kg": 70, "edad": 30, "sexo": "masculino"}
    # "2 días" no es una altura de 200 cm
    assert "altura_cm" in verificar_anclaje(dict(datos, altura_cm=200),
                                            ["peso 70, tengo 30 años, entreno 2 días, soy hombre"])
    for texto in ("mido 1,75", "mido 1.75 m", "mido 2 m", "mido uno setenta y cinco", "mido 1 metro 75"):
        altura = 200 if "2 m" in texto else 175
        assert "altura_cm" not in verificar_anclaje(dict(datos, altura_cm=altura),
                                                    [f"peso 70, 30 años, soy hombre, {texto}"]), texto


def test_anclaje_sexo_ambiguo_y_ultimo_declarado():
    datos = {"peso_kg": 70, "altura_cm": 175, "edad": 30}
    textos = ["peso 70, mido 175, 30 años, no soy mujer, soy hombre"]
    assert "sexo" in verificar_anclaje(dict(datos, sexo="femenino"), textos)
    assert "sexo" in verificar_anclaje(dict(datos, sexo="masculino"), textos)     # ambiguo: se pregunta
    textos.append("hombre")                                                         # respuesta a la pregunta
    assert verificar_anclaje(dict(datos, sexo="masculino"), textos) == {}
    assert "sexo" in verificar_anclaje(dict(datos, sexo="femenino"), textos)


# --------------------------------------------------------------------------- API de Claude simulada
ARGS_BASE = {"peso_kg": 70, "altura_cm": 175, "edad": 30, "sexo": "masculino", "actividad": "moderado",
             "objetivo": "perdida", "patologias": ["hipertensión"], "exclusiones": ["cerdo"]}


class _Manejador(BaseHTTPRequestHandler):
    peticiones: list[dict] = []

    def log_message(self, *args):  # silencio
        pass

    def do_POST(self):  # noqa: N802
        cuerpo = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _Manejador.peticiones.append(cuerpo)
        contenido = self._cerebro(cuerpo["messages"])
        motivo = "tool_use" if any(b["type"] == "tool_use" for b in contenido) else "end_turn"
        datos = json.dumps({"id": f"msg_{len(_Manejador.peticiones)}", "type": "message", "role": "assistant",
                            "model": cuerpo["model"], "content": contenido, "stop_reason": motivo,
                            "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 10}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(datos)))
        self.end_headers()
        self.wfile.write(datos)

    @staticmethod
    def _llamada(args: dict) -> list[dict]:
        return [{"type": "tool_use", "id": f"toolu_{len(_Manejador.peticiones)}", "name": "optimizar_dieta",
                 "input": args}]

    @staticmethod
    def _texto(texto: str) -> list[dict]:
        return [{"type": "text", "text": texto}]

    def _cerebro(self, mensajes: list[dict]) -> list[dict]:
        ultimo = mensajes[-1]["content"]
        if isinstance(ultimo, list) and ultimo[0]["type"] == "tool_result":
            datos = json.loads(ultimo[0]["content"])
            if datos.get("ok"):
                return self._texto(f"Tu plan cuesta ${datos['costo_total_usd']} al día.")
            return self._texto("Necesito confirmar: " + " ".join(datos.get("errores", [])))
        texto = normalizar_texto(ultimo if isinstance(ultimo, str) else ultimo[0]["text"])
        if "presion alta" in texto:
            return self._llamada(ARGS_BASE)
        if "lacteos" in texto:
            return self._llamada(dict(ARGS_BASE, exclusiones=["cerdo", "lácteos"]))
        if "hermana" in texto:
            return self._llamada(dict(ARGS_BASE, peso_kg=60, sexo="femenino"))
        return self._texto("Entendido. ¿Qué más me cuentas?")


@pytest.fixture()
def cliente():
    _Manejador.peticiones = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Manejador)
    hilo = threading.Thread(target=httpd.serve_forever, daemon=True)
    hilo.start()
    yield anthropic.Anthropic(api_key="prueba", base_url=f"http://127.0.0.1:{httpd.server_address[1]}",
                              max_retries=0)
    httpd.shutdown()


@requiere_solver
def test_conversacion_completa(cliente, tmp_path):
    reportes: list[str] = []
    agente = AgenteNutricional("claude-opus-5-5", config_solver=ConfigSolver(dir_corridas=tmp_path),
                               mostrar=reportes.append, cliente=cliente)
    agente.responder("Hola, peso 70 kilos y mido 1,75")
    agente.responder("tengo treinta años y soy hombre")
    agente.responder("hago ejercicio 4 veces por semana y quiero bajar de peso")
    respuesta = agente.responder("tengo presión alta y no como cerdo")

    assert "Tu plan cuesta $" in respuesta
    assert len(reportes) == 1 and "COSTO DIARIO TOTAL" in reportes[0] and "1500" in reportes[0]
    assert agente.ultimo_resultado.ok and agente.ultimo_resultado.requerimientos.sodio_max_mg == 1500
    assert any(m["role"] == "user" and isinstance(m["content"], list) and m["content"][0]["type"] == "tool_result"
               for m in agente.mensajes)
    primera = _Manejador.peticiones[0]
    assert primera["messages"][0]["role"] == "user" and primera["fallbacks"] == "default"
    # la llamada de seguimiento (tras la herramienta) prohíbe herramientas para evitar bucles
    assert _Manejador.peticiones[-2]["tool_choice"]["type"] == "auto"
    assert _Manejador.peticiones[-1]["tool_choice"]["type"] == "none"

    # cambio de preferencias: nueva llamada con todos los datos + lácteos
    agente.responder("¿y si además fuera sin lácteos?")
    assert len(reportes) == 2 and "Leche Entera" not in reportes[1].split("Excluidos")[0]

    # valor inventado: se bloquea...
    respuesta = agente.responder("¿y para mi hermana?")
    assert "Necesito confirmar" in respuesta and len(reportes) == 2
    # ...y sigue bloqueado aunque el modelo insista con el mismo valor
    respuesta = agente.responder("sí, hazlo para mi hermana")
    assert "Necesito confirmar" in respuesta and len(reportes) == 2


class _ClaudeCodeGuionado(AgenteClaudeCode):
    """Sustituye `claude -p` por respuestas fijas para probar el protocolo responder/optimizar."""

    def __init__(self, guion: list[dict], **kwargs):
        self.guion, self.enviados = list(guion), []
        super().__init__(ejecutable="claude-falso", **kwargs)

    def _claude(self, texto: str) -> dict:
        self.enviados.append(texto)
        return self.guion.pop(0)


@requiere_solver
def test_claude_code_optimiza_y_comenta(tmp_path):
    reportes: list[str] = []
    agente = _ClaudeCodeGuionado(
        [{"accion": "responder", "mensaje": "¿Cuál es tu actividad?"},
         {"accion": "optimizar", "mensaje": "Calculando...", "datos": ARGS_BASE},
         {"accion": "responder", "mensaje": "Tu plan es económico."}],
        config_solver=ConfigSolver(dir_corridas=tmp_path), mostrar=reportes.append)
    assert agente.responder("peso 70 kilos, mido 175, 30 años, hombre") == "¿Cuál es tu actividad?"
    assert agente.responder("moderado, bajar de peso, presión alta, no como cerdo") == "Tu plan es económico."
    assert len(reportes) == 1 and agente.ultimo_resultado.ok
    resultado = json.loads(agente.enviados[-1].split("\n", 1)[1])
    assert agente.enviados[-1].startswith("[Resultado de optimizar_dieta]") and resultado["ok"]


def test_sin_fallback_en_modelos_que_no_lo_admiten(cliente):
    agente = AgenteNutricional("claude-haiku-5-5", cliente=cliente)
    assert agente.responder("hola") == "Entendido. ¿Qué más me cuentas?"
    assert "fallbacks" not in _Manejador.peticiones[-1]


# --------------------------------------------------------------------------- API de Gemini simulada
FIRMA = {"google": {"thought_signature": "firma-de-prueba"}}


class _ManejadorGemini(BaseHTTPRequestHandler):
    """Imita POST /v1/chat/completions del modo compatible con OpenAI de Gemini (con firma de pensamiento)."""

    peticiones: list[dict] = []

    def log_message(self, *args):  # silencio
        pass

    def do_POST(self):  # noqa: N802
        cuerpo = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _ManejadorGemini.peticiones.append(cuerpo)
        ultimo = cuerpo["messages"][-1]
        if ultimo["role"] == "tool":
            resultado = json.loads(ultimo["content"])
            mensaje = {"role": "assistant", "content": f"Tu plan cuesta ${resultado['costo_total_usd']} al día."
                       if resultado.get("ok") else "Necesito confirmar: " + " ".join(resultado.get("errores", []))}
        elif "presion alta" in normalizar_texto(ultimo["content"]):
            mensaje = {"role": "assistant", "content": None, "tool_calls": [
                {"id": f"call_{len(_ManejadorGemini.peticiones)}", "type": "function", "extra_content": FIRMA,
                 "function": {"name": "optimizar_dieta", "arguments": json.dumps(ARGS_BASE)}}]}
        else:
            mensaje = {"role": "assistant", "content": "Entendido. ¿Qué más me cuentas?"}
        datos = json.dumps({"id": "chatcmpl-1", "object": "chat.completion", "created": 0, "model": cuerpo["model"],
                            "choices": [{"index": 0, "message": mensaje,
                                         "finish_reason": "tool_calls" if mensaje.get("tool_calls") else "stop"}],
                            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(datos)))
        self.end_headers()
        self.wfile.write(datos)


@requiere_solver
def test_gemini_conversacion_completa(tmp_path):
    _ManejadorGemini.peticiones = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _ManejadorGemini)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        cliente = openai.OpenAI(api_key="prueba", base_url=f"http://127.0.0.1:{httpd.server_address[1]}/v1",
                                max_retries=0)
        reportes: list[str] = []
        agente = AgenteGemini("gemini-flash-latest", config_solver=ConfigSolver(dir_corridas=tmp_path),
                              mostrar=reportes.append, cliente=cliente)
        assert agente.responder("Hola, peso 70 kilos y mido 1,75") == "Entendido. ¿Qué más me cuentas?"
        agente.responder("tengo treinta años y soy hombre")
        agente.responder("hago ejercicio 4 veces por semana y quiero bajar de peso")
        respuesta = agente.responder("tengo presión alta y no como cerdo")
    finally:
        httpd.shutdown()

    assert "Tu plan cuesta $" in respuesta
    assert len(reportes) == 1 and "COSTO DIARIO TOTAL" in reportes[0]
    assert agente.ultimo_resultado.ok and agente.ultimo_resultado.requerimientos.sodio_max_mg == 1500
    primera = _ManejadorGemini.peticiones[0]
    assert primera["messages"][0] == {"role": "system", "content": PROMPT_SISTEMA}
    assert primera["tools"][0]["function"]["name"] == "optimizar_dieta" and primera["reasoning_effort"] == "low"
    # cada tool_call va seguido de su mensaje "tool"; el seguimiento prohíbe herramientas
    ultima = _ManejadorGemini.peticiones[-1]
    assert [m["role"] for m in ultima["messages"]][-2:] == ["assistant", "tool"] and ultima["tool_choice"] == "none"
    assert _ManejadorGemini.peticiones[-2]["tool_choice"] == "auto"
    # la firma de pensamiento de Gemini 3 vuelve intacta en el historial
    assert ultima["messages"][-2]["tool_calls"][0]["extra_content"] == FIRMA
