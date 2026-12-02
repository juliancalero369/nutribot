"""
bot_agent.py
============

Capa conversacional de NutriBot, la asistente nutricional de Mikuy (CLI). Tres motores de chat:
Gemini (API de Google AI Studio, defecto), Claude Code (suscripción) y la API de Claude.

Flujo de cada turno:
  usuario ──> LLM (Claude, con la herramienta ``optimizar_dieta``)
          └─> si el LLM llama a la herramienta:
                1. se validan y normalizan los argumentos (nutrition_math)
                2. control anti-alucinación: peso, altura, edad y sexo deben
                   aparecer en lo que escribió el usuario
                3. se resuelve el MILP con ZIMPL + SCIP (solver_service)
                4. se imprime el reporte DETERMINISTA (cifras exactas, sin LLM)
                5. el LLM recibe un resumen compacto y redacta un comentario breve

Uso:
  python bot_agent.py                           # chat con Gemini (requiere GEMINI_API_KEY)
  python bot_agent.py --modelo gemini-flash-lite-latest  # otro modelo de Gemini
  python bot_agent.py --motor claude-code       # chat con Claude Code (suscripción de Claude)
  python bot_agent.py --motor api               # chat con la API de Claude (ANTHROPIC_API_KEY)
  python bot_agent.py --demo                    # perfiles P1-P4 sin LLM (prueba ZIMPL/SCIP)
  python bot_agent.py --diagnostico             # verifica Python, ZIMPL, SCIP y el motor elegido
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import uuid
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Final, Sequence

import anthropic
import openai

from data_foods import ALIMENTOS, COMPUESTOS, normalizar_texto
from nutrition_math import (
    NIVELES_PAL,
    PERFILES_REFERENCIA,
    SBU_MENSUAL_USD,
    ConfigModelo,
    PerfilUsuario,
    a_numero,
    costo_relativo_sbu,
    normalizar_parametros,
)
from solver_service import ConfigSolver, ErrorSolver, ResultadoPlan, optimizar_plan, verificar_instalacion

MODELO_DEFECTO: Final[str] = os.environ.get("NUTRI_MODELO", "claude-opus-5-5")
ESFUERZO_DEFECTO: Final[str] = "low"          # conversación sencilla: menos latencia y menos tokens
MAX_TOKENS: Final[int] = 16000
#: Modelos que aceptan el reintento automático del servidor ante un rechazo (refusal).
_MODELOS_CON_FALLBACK: Final[frozenset[str]] = frozenset(
    {"claude-opus-5-5", "claude-opus-5", "claude-fable-5-1", "claude-sonnet-5-5"})
_BETA_FALLBACK: Final[str] = "server-side-fallback-2026-07-01"
#: Gemini por la API compatible con OpenAI de Google AI Studio. El alias apunta al Flash vigente.
MODELO_GEMINI: Final[str] = os.environ.get("NUTRI_MODELO_GEMINI", "gemini-flash-latest")
URL_GEMINI: Final[str] = "https://generativelanguage.googleapis.com/v1beta/openai/"
MAX_TOKENS_GEMINI: Final[int] = 8000         # incluye el razonamiento; la respuesta visible es corta
#: --esfuerzo → reasoning_effort de Gemini (solo admite low, medium y high).
_ESFUERZO_GEMINI: Final[dict[str, str]] = {"low": "low", "medium": "medium", "high": "high", "xhigh": "high",
                                           "max": "high"}
ANCHO: Final[int] = 92

GRUPOS_CORTOS: Final[dict[int, str]] = {
    0: "— (no cuenta)", 1: "Cereales/raíces/plátanos", 2: "Legumbres", 3: "Nueces y semillas",
    4: "Lácteos", 5: "Carnes/aves/pescado", 6: "Huevos", 7: "Hojas verde oscuro",
    8: "Frutas/verduras vit. A", 9: "Otras verduras", 10: "Otras frutas",
}

SALUDO: Final[str] = ("¡Hola! Soy NutriBot, la asistente de Mikuy. Te ayudo a armar un plan de alimentación diario económico y "
                      "saludable con alimentos y precios de Ecuador. Para empezar, ¿cuál es tu peso en kg "
                      "y tu altura en cm?")
RESPUESTA_RECHAZO: Final[str] = ("No puedo ayudarte con esa solicitud. Si quieres, seguimos con tu plan de "
                                 "alimentación.")

# ---------------------------------------------------------------------------
# Definición de la herramienta (JSON Schema para function calling)
# ---------------------------------------------------------------------------

HERRAMIENTA_OPTIMIZAR_DIETA: Final[dict[str, Any]] = {
    "name": "optimizar_dieta",
    "description": (
        "Calcula el plan de alimentación diario de MÍNIMO COSTO con alimentos y precios de Ecuador, "
        "cumpliendo límites de la OMS (sodio, azúcares libres, grasas), proteína mínima y diversidad "
        "MDD-W de la FAO. Úsala SOLO cuando el usuario ya dio su peso, altura, edad, sexo, nivel de "
        "actividad y objetivo. Nunca inventes valores."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "peso_kg": {"type": "number", "description": "Peso corporal actual en kilogramos (m)."},
            "altura_cm": {"type": "number", "description": "Altura en centímetros (h). 1.70 m = 170 cm."},
            "edad": {"type": "integer", "description": "Edad en años cumplidos (a). Solo adultos."},
            "sexo": {"type": "string", "enum": ["masculino", "femenino"],
                     "description": "Sexo biológico (define la constante de Mifflin-St Jeor)."},
            "actividad": {"type": "string", "enum": list(NIVELES_PAL),
                          "description": "sedentario (sin ejercicio), ligero (1-3 días/semana), "
                                         "moderado (3-5 días/semana), activo (6-7 días/semana)."},
            "objetivo": {"type": "string", "enum": ["perdida", "mantenimiento", "ganancia"],
                         "description": "perdida = bajar de peso; mantenimiento = mantener; "
                                        "ganancia = ganar masa muscular."},
            "delta_kcal": {"type": "number",
                           "description": "Opcional. Ajuste calórico Δ: entre -500 y -300 para pérdida, "
                                          "0 mantenimiento, entre 300 y 500 para ganancia."},
            "patologias": {"type": "array", "items": {"type": "string"},
                           "description": "Condiciones de salud declaradas, p. ej. hipertensión, diabetes, "
                                          "colesterol alto, celiaquía. Lista vacía si no tiene."},
            "exclusiones": {"type": "array", "items": {"type": "string"},
                            "description": "Alimentos o grupos que no come o le causan alergia, p. ej. "
                                           "vegetariano, vegano, lácteos, gluten, mariscos, cerdo, fresas. "
                                           "Lista vacía si no tiene."},
            "inclusiones": {"type": "array", "items": {"type": "string"},
                            "description": "Opcional. Alimentos que el usuario quiere que aparezcan."},
        },
        "required": ["peso_kg", "altura_cm", "edad", "sexo", "actividad", "objetivo"],
    },
}

PROMPT_SISTEMA: Final[str] = f"""Eres NutriBot, la asistente nutricional de Mikuy: amable y habla español de Ecuador.
Tu trabajo es conversar para obtener los datos del usuario, llamar a la herramienta optimizar_dieta
y explicar el resultado con palabras sencillas. La conversación ya empezó con este saludo tuyo:
"{SALUDO}"

Datos OBLIGATORIOS antes de llamar a la herramienta:
1. peso en kg   2. altura en cm   3. edad en años   4. sexo (masculino o femenino)
5. nivel de actividad: sedentario, ligero, moderado o activo
6. objetivo: perdida (bajar de peso), mantenimiento o ganancia (ganar músculo)
Datos opcionales (pregúntalos UNA vez, juntos): patologías (hipertensión, diabetes, colesterol alto,
celiaquía...) y alimentos que no come o alergias (vegetariano, lácteos, mariscos...).

Reglas:
- Pide como máximo dos datos por mensaje. Nunca inventes ni supongas un dato: si falta, pregúntalo.
- Cuando tengas los seis datos obligatorios y ya preguntaste por patologías y exclusiones, llama a
  optimizar_dieta. Si el usuario no tiene patologías o exclusiones, envía listas vacías.
- No calcules calorías, porciones ni costos por tu cuenta: eso lo hace la herramienta.
- Después de un resultado exitoso el usuario YA VE la tabla completa. Responde en máximo 6 líneas:
  costo diario, energía, dos o tres alimentos clave y un consejo práctico. No cambies ninguna cifra.
- Si la herramienta responde "ok": false, explica el motivo en lenguaje sencillo y pide el dato
  faltante o propone flexibilizar exclusiones.
- Si el usuario pide un cambio (por ejemplo "sin lácteos"), vuelve a llamar a la herramienta con TODOS
  los datos anteriores más el cambio.
- No das diagnósticos médicos. Si el usuario menciona embarazo, lactancia, enfermedad renal, un trastorno
  alimentario o es menor de 18 años, recomienda acudir a un profesional de salud y no generes un plan."""

#: La misma herramienta en el formato de la API compatible con OpenAI (Gemini).
HERRAMIENTA_GEMINI: Final[dict[str, Any]] = {
    "type": "function",
    "function": {"name": HERRAMIENTA_OPTIMIZAR_DIETA["name"],
                 "description": HERRAMIENTA_OPTIMIZAR_DIETA["description"],
                 "parameters": HERRAMIENTA_OPTIMIZAR_DIETA["input_schema"]},
}

#: Con Claude Code no hay herramientas: el modelo responde un JSON validado con este esquema y el
#: programa ejecuta optimizar_dieta cuando accion = "optimizar".
ESQUEMA_CLAUDE_CODE: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "accion": {"type": "string", "enum": ["responder", "optimizar"]},
        "mensaje": {"type": "string", "description": "Texto para el usuario."},
        "datos": HERRAMIENTA_OPTIMIZAR_DIETA["input_schema"],
    },
    "required": ["accion", "mensaje"],
}

PROMPT_CLAUDE_CODE: Final[str] = PROMPT_SISTEMA + """

Formato de respuesta: devuelve SIEMPRE el JSON del esquema.
- accion "responder": "mensaje" es lo que le dices al usuario.
- accion "optimizar": equivale a llamar a optimizar_dieta; pon los argumentos en "datos" y una frase breve en
  "mensaje". El programa resolverá el plan, se lo mostrará al usuario y te enviará el resultado en un mensaje
  que empieza con [Resultado de optimizar_dieta]; a ese mensaje respondes con accion "responder"."""


# ---------------------------------------------------------------------------
# Control de anclaje (anti-alucinación de parámetros)
# ---------------------------------------------------------------------------

_NUMEROS_PALABRA: Final[dict[str, int]] = {
    "uno": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5, "seis": 6, "siete": 7, "ocho": 8, "nueve": 9,
    "diez": 10, "once": 11, "doce": 12, "trece": 13, "catorce": 14, "quince": 15, "dieciseis": 16,
    "diecisiete": 17, "dieciocho": 18, "diecinueve": 19, "veinte": 20, "veintiuno": 21, "veintiun": 21,
    "veintiuna": 21, "veintidos": 22, "veintitres": 23, "veinticuatro": 24, "veinticinco": 25,
    "veintiseis": 26, "veintisiete": 27, "veintiocho": 28, "veintinueve": 29, "treinta": 30, "cuarenta": 40,
    "cincuenta": 50, "sesenta": 60, "setenta": 70, "ochenta": 80, "noventa": 90, "cien": 100, "ciento": 100,
    "doscientos": 200,
}
_PALABRAS_SEXO: Final[dict[str, frozenset[str]]] = {
    "masculino": frozenset({"hombre", "varon", "masculino", "chico", "senor", "caballero", "masc"}),
    "femenino": frozenset({"mujer", "femenino", "chica", "senora", "dama", "fem"}),
}
_RESPUESTA_SEXO_CORTA: Final[dict[str, str]] = {"m": "masculino", "h": "masculino", "f": "femenino"}


def palabras_a_numeros(texto: str) -> str:
    """'treinta y dos años, un metro setenta' → '32 años, 1 metro 70' (texto ya normalizado)."""
    texto = re.sub(r"\bun\s+metro", "1 metro", texto)
    salida: list[str] = []
    acumulado: int | None = None
    pendiente_y = False
    for token in texto.split():
        valor = _NUMEROS_PALABRA.get(token)
        if valor is not None:
            compone = acumulado is not None and (pendiente_y or acumulado % 10 == 0 or acumulado >= 100)
            if acumulado is not None and not compone:
                salida.append(str(acumulado))
                acumulado = None
            acumulado = (acumulado or 0) + valor
            pendiente_y = False
            continue
        if token == "y" and acumulado is not None and acumulado % 10 == 0 and not pendiente_y:
            pendiente_y = True
            continue
        if acumulado is not None:
            salida.append(str(acumulado))
            if pendiente_y:
                salida.append("y")
            acumulado, pendiente_y = None, False
        salida.append(token)
    if acumulado is not None:
        salida.append(str(acumulado))
    return " ".join(salida)


def numeros_mencionados(textos: Sequence[str]) -> list[float]:
    """Números que el usuario escribió (dígitos o palabras), con conversiones m→cm y lb→kg."""
    numeros: list[float] = []
    for original in textos:
        plano = original.replace(",", ".").lower()
        valores = [float(v) for v in re.findall(r"\d+(?:\.\d+)?", plano)]
        texto = palabras_a_numeros(normalizar_texto(original))
        valores += [float(v) for v in re.findall(r"\d+", texto)]
        # "1 metro 70", "1 m con 70" y "uno setenta" (→ "1 70")
        for metros, cm in re.findall(r"\b([12])\s*(?:(?:m|mt|mts|metro|metros)\s*(?:con\s*)?)?(\d{2})\b", texto):
            valores.append(int(metros) * 100 + int(cm))
        # Metros → cm solo con decimales ("1.75") o con la unidad ("2 m"): "2 días" no es una altura de 200 cm.
        metros = re.findall(r"\b([12]\.\d{1,2})\b", plano) + re.findall(r"\b([12])\s*(?:m|mt|mts|metro|metros)\b", plano)
        valores += [round(float(v) * 100, 1) for v in metros]
        if re.search(r"\b(lb|lbs|libra|libras)\b", normalizar_texto(original)):
            valores += [round(v * 0.45359237, 1) for v in list(valores)]
        numeros.extend(valores)
    return numeros


def verificar_anclaje(argumentos: dict[str, Any], textos_usuario: Sequence[str]) -> dict[str, str]:
    """Devuelve {campo: problema} para datos que no aparecen en lo escrito por el usuario."""
    numeros = numeros_mencionados(textos_usuario)
    problemas: dict[str, str] = {}
    for campo, tolerancia in (("peso_kg", 1.0), ("altura_cm", 1.5), ("edad", 0.5)):
        valor = a_numero(argumentos.get(campo))
        if valor is None:
            continue                       # la validación de datos faltantes la hace normalizar_parametros
        if campo == "altura_cm" and valor < 3:
            valor *= 100
        if not any(abs(valor - n) <= tolerancia for n in numeros):
            problemas[campo] = (f"El valor {argumentos.get(campo)} de {campo} no aparece en los mensajes del "
                                "usuario. Pregúntale ese dato y espera su respuesta; no lo supongas.")
    # Vale el último mensaje que menciona un sexo; si nombra los dos ("no soy mujer, soy hombre") es ambiguo.
    declarados: set[str] = set()
    for texto in (normalizar_texto(t) for t in reversed(textos_usuario)):
        if texto in _RESPUESTA_SEXO_CORTA:                 # respuesta de una letra: "M", "F"
            declarados = {_RESPUESTA_SEXO_CORTA[texto]}
            break
        palabras = set(texto.split())
        declarados = {sexo for sexo, claves in _PALABRAS_SEXO.items() if palabras & claves}
        if declarados:
            break
    sexo_arg = normalizar_texto(str(argumentos.get("sexo") or ""))
    sexo_arg = next((s for s, claves in _PALABRAS_SEXO.items() if sexo_arg == s or sexo_arg in claves), sexo_arg)
    if sexo_arg and len(declarados) > 1:
        problemas["sexo"] = ("El usuario mencionó ambos sexos y no está claro cuál es el suyo. Pregúntale si "
                             "es masculino o femenino.")
    elif sexo_arg and sexo_arg not in declarados:
        problemas["sexo"] = ("El usuario no ha indicado su sexo explícitamente (o indicó otro). Pregúntale "
                             "si es masculino o femenino.")
    return problemas


# ---------------------------------------------------------------------------
# Reportes deterministas
# ---------------------------------------------------------------------------

def _linea(caracter: str = "-") -> str:
    return caracter * ANCHO


def _cortar(texto: str, ancho: int) -> str:
    return texto if len(texto) <= ancho else texto[: ancho - 1] + "…"


def _envolver(texto: str, sangria: str = "   ") -> list[str]:
    return textwrap.wrap(texto, ANCHO, subsequent_indent=sangria) or [""]


def formatear_reporte(resultado: ResultadoPlan) -> str:
    """Reporte de consola con las cifras exactas del solver (no pasa por el LLM)."""
    req = resultado.requerimientos
    L: list[str] = [_linea("="), " PLAN ALIMENTARIO DE MÍNIMO COSTO (1 día)", _linea("=")]
    if req is not None:
        p = req.perfil
        objetivo_txt = {"perdida": "pérdida de peso", "mantenimiento": "mantenimiento",
                        "ganancia": "ganancia muscular"}[req.objetivo_aplicado]
        L.append(f" Perfil   : {p.sexo}, {p.edad} años, {p.peso_kg:g} kg, {p.altura_cm:g} cm "
                 f"| IMC {req.imc:.1f} ({req.clasificacion_imc})")
        L.append(f" Actividad: {p.actividad} (PAL {p.pal:g}) | Objetivo: {objetivo_txt} "
                 f"(Δ = {req.delta_aplicado:+.0f} kcal)")
        L.append(f" Energía  : BMR {req.bmr:.0f} kcal → GET {req.get:.0f} kcal → meta E = "
                 f"{req.energia_objetivo:.0f} kcal (rango {req.energia_min:.0f}–{req.energia_max:.0f})")
    if not resultado.ok:
        L.append(_linea())
        L.extend(_envolver(f" {resultado.mensaje}", " "))
        if req is not None:
            for aviso in req.avisos:
                L.extend(_envolver(f" ! {aviso}"))
        L.append(_linea("="))
        return "\n".join(L)

    L.append(_linea())
    L.append(f" {'Alimento':<36}{'Cantidad':>17}{'Costo':>10}   Grupo MDD-W")
    L.append(_linea())
    for f in resultado.porciones:
        cantidad = f"{f['gramos']:.0f} g" if f["gramos"] >= 10 else f"{f['gramos']:.1f} g"
        if f.get("ml"):
            cantidad += f" ({f['ml']:.0f} ml)"
        grupo = f"G{f['grupo_mddw']} " + GRUPOS_CORTOS[f["grupo_mddw"]] if f["grupo_mddw"] else GRUPOS_CORTOS[0]
        costo_txt = "$" + format(f["costo_usd"], ".3f")
        L.append(f" {_cortar(f['alimento'], 35):<36}{cantidad:>17}{costo_txt:>10}   {grupo}")
    L.append(_linea())
    costo = resultado.costo_total_usd or 0.0
    L.append(f" COSTO DIARIO TOTAL: ${costo:.2f}  ({costo_relativo_sbu(costo):.1f} % del SBU diario de "
             f"${SBU_MENSUAL_USD / 30:.2f}) | {len(resultado.porciones)} alimentos | {resultado.tiempo_s:.2f} s")
    a = resultado.analisis
    if a is not None:
        L.append(_linea())
        L.append(" DESGLOSE NUTRICIONAL Y SALVAGUARDAS")
        L.append(f"   {'Criterio':<28}{'Valor':>14}   {'Límite':<26}Estado")
        for c in a.chequeos:
            entero = c.unidad in {"kcal", "mg", "grupos", "alimentos"}
            valor = f"{c.valor:.0f} {c.unidad}" if entero else f"{c.valor:.1f} {c.unidad}"
            L.append(f"   {_cortar(c.criterio, 27):<28}{valor:>14}   {_cortar(c.limite, 25):<26}"
                     f"{'[OK]' if c.cumple else '[NO CUMPLE]'}")
        L.append(f"   Macros: proteína {a.proteina_g:.0f} g ({a.pct_proteina:.0f} % E) · grasa {a.grasa_g:.0f} g "
                 f"({a.pct_grasa:.0f} % E) · carbohidratos {a.carbohidratos_g:.0f} g ({a.pct_carbohidratos:.0f} % E)")
        grupos = ", ".join(GRUPOS_CORTOS[g] for g in a.grupos_mddw)
        L.extend(_envolver(f" Diversidad MDD-W: {len(a.grupos_mddw)}/10 grupos → {grupos}"))
        cubiertos = len(COMPUESTOS) - len(resultado.compuestos_no_cubiertos)
        texto_comp = f" Compuestos funcionales: {cubiertos}/{len(COMPUESTOS)} cubiertos"
        if resultado.compuestos_no_cubiertos:
            texto_comp += " (sin cubrir: " + ", ".join(resultado.compuestos_no_cubiertos) + ")"
        L.extend(_envolver(texto_comp))
    if req is not None:
        if req.detalle_exclusiones:
            nombres = {x.id: x.nombre for x in ALIMENTOS}
            excluidos = sorted({nombres.get(i, str(i)) for _, _, ids in req.detalle_exclusiones for i in ids})
            L.extend(_envolver(f" Excluidos ({len(excluidos)}): " + ", ".join(excluidos)))
        L.append(" Reglas aplicadas:")
        for regla in req.reglas:
            L.extend(_envolver(f"   • {regla}", "     "))
        for aviso in req.avisos:
            L.extend(_envolver(f" ! {aviso}"))
    if resultado.archivos.get("zpl"):
        L.append(f" Modelo ZIMPL: {resultado.archivos['zpl']}")
    L.append(_linea("="))
    L.append(" Plan orientativo: no reemplaza la consulta con un profesional de nutrición o medicina.")
    return "\n".join(L)


def resumen_para_llm(resultado: ResultadoPlan, avisos_extra: Sequence[str] = ()) -> dict[str, Any]:
    """Resumen compacto (pocos tokens) que el LLM usa para redactar su comentario."""
    req, a = resultado.requerimientos, resultado.analisis
    if not resultado.ok or a is None or req is None:
        return {
            "ok": False, "estado": resultado.estado, "mensaje": resultado.mensaje,
            "diagnostico": [f"{d['descripcion']}: {d['holgura']} {d.get('unidad', '')}"
                            for d in resultado.diagnostico if d.get("holgura") is not None],
            "accion": "Explica el problema con palabras sencillas y propone flexibilizar exclusiones o "
                      "patologías declaradas. No inventes un plan.",
        }
    principales = sorted(resultado.porciones, key=lambda f: -f["kcal"])[:6]
    return {
        "ok": True,
        "costo_total_usd": round(resultado.costo_total_usd or 0, 2),
        "porcentaje_sbu_diario": round(costo_relativo_sbu(resultado.costo_total_usd or 0), 1),
        "energia_kcal": round(a.energia_kcal), "meta_kcal": round(req.energia_objetivo),
        "proteina_g": round(a.proteina_g), "grasa_pct_energia": round(a.pct_grasa, 1),
        "azucares_libres_pct_energia": round(a.pct_azucares_libres, 1), "sodio_mg": round(a.sodio_mg),
        "grupos_mddw": len(a.grupos_mddw), "cumple_todas_las_salvaguardas": a.cumple_todo,
        "numero_alimentos": len(resultado.porciones),
        "alimentos_principales": [f"{f['alimento']} {f['gramos']:.0f} g" for f in principales],
        "avisos": list(req.avisos) + list(avisos_extra),
        "nota": "El usuario ya ve la tabla completa. Resume en máximo 6 líneas sin cambiar cifras.",
    }


# ---------------------------------------------------------------------------
# Implementación de la herramienta
# ---------------------------------------------------------------------------

def ejecutar_optimizar_dieta(argumentos: dict[str, Any], config_modelo: ConfigModelo,
                             config_solver: ConfigSolver) -> tuple[dict[str, Any], ResultadoPlan | None,
                                                                   PerfilUsuario | None]:
    """Valida θ, resuelve el MILP y devuelve (resumen para el LLM, resultado completo, perfil)."""
    perfil, errores, avisos = normalizar_parametros(argumentos)
    if errores or perfil is None:
        return ({"ok": False, "errores": errores,
                 "accion": "Pide al usuario los datos faltantes o corregidos. No inventes valores."}, None, None)
    try:
        resultado = optimizar_plan(perfil, config_modelo, config_solver)
    except ErrorSolver as exc:
        return ({"ok": False, "estado": "error_solver", "mensaje": str(exc),
                 "accion": "Informa que hubo un problema técnico con el optimizador local y sugiere "
                           "ejecutar 'python bot_agent.py --diagnostico'."}, None, perfil)
    if avisos and resultado.requerimientos is not None:
        resultado.requerimientos = replace(resultado.requerimientos,
                                           avisos=tuple(avisos) + resultado.requerimientos.avisos)
    return resumen_para_llm(resultado), resultado, perfil


AYUDA_CLAVE: Final[str] = ("Cree una clave en platform.claude.com y ejecute:  setx ANTHROPIC_API_KEY \"sk-ant-...\"  "
                           "(luego abra una terminal nueva)")
AYUDA_CLAVE_GEMINI: Final[str] = ("Cree una clave gratuita en aistudio.google.com (Get API key) y ejecute:  "
                                  "setx GEMINI_API_KEY \"AIza...\"  (luego abra una terminal nueva)")


def tiene_credenciales(cliente: anthropic.Anthropic) -> bool:
    """Sin credenciales el SDK solo falla (con TypeError) al enviar la primera petición."""
    return any(getattr(cliente, campo, None) for campo in ("api_key", "auth_token", "credentials"))


def _texto(respuesta: Any) -> str:
    """Texto visible de una respuesta de la API (ignora bloques de thinking y tool_use)."""
    return "\n".join(b.text for b in respuesta.content if b.type == "text").strip()


# ---------------------------------------------------------------------------
# Agente conversacional
# ---------------------------------------------------------------------------

class AgenteNutricional:
    """Gestiona la memoria de la conversación y el ciclo LLM ↔ herramienta."""

    def __init__(self, modelo: str = MODELO_DEFECTO, config_modelo: ConfigModelo | None = None,
                 config_solver: ConfigSolver | None = None, esfuerzo: str = ESFUERZO_DEFECTO,
                 resumen_llm: bool = True, mostrar: Callable[[str], None] = print,
                 cliente: anthropic.Anthropic | None = None) -> None:
        self.cliente = cliente   # None: se crea al primer uso (credenciales: ANTHROPIC_API_KEY)
        self.modelo = modelo
        self.config_modelo = config_modelo or ConfigModelo()
        self.config_solver = config_solver or ConfigSolver()
        self.esfuerzo = esfuerzo
        self.resumen_llm = resumen_llm
        self.mostrar = mostrar
        self.mensajes: list[dict[str, Any]] = []
        self.ultimo_resultado: ResultadoPlan | None = None
        self.ultimos_argumentos: dict[str, Any] | None = None
        self.reiniciar()

    def reiniciar(self) -> None:
        # La API exige que el primer mensaje sea del usuario: el saludo va en PROMPT_SISTEMA.
        # El historial solo crece (nunca se recorta ni se edita): los bloques de thinking siguen válidos.
        self.mensajes = []
        self.ultimo_resultado = None
        self.ultimos_argumentos = None

    # -- utilidades -----------------------------------------------------------
    def _textos_usuario(self) -> list[str]:
        return [m["content"] for m in self.mensajes if m["role"] == "user" and isinstance(m["content"], str)]

    def _chat(self, con_herramientas: bool) -> Any:
        # Tras la herramienta se pide solo texto (tool_choice "none"): evita bucles de llamadas.
        if self.cliente is None:
            self.cliente = anthropic.Anthropic()
        extra: dict[str, Any] = ({"betas": [_BETA_FALLBACK], "fallbacks": "default"}
                                 if self.modelo in _MODELOS_CON_FALLBACK else {})
        return self.cliente.beta.messages.create(
            model=self.modelo, max_tokens=MAX_TOKENS, system=PROMPT_SISTEMA, messages=self.mensajes,
            tools=[HERRAMIENTA_OPTIMIZAR_DIETA], tool_choice={"type": "auto" if con_herramientas else "none"},
            output_config={"effort": self.esfuerzo}, cache_control={"type": "ephemeral"}, **extra)

    def _ejecutar_herramienta(self, argumentos: dict[str, Any]) -> dict[str, Any]:
        # Un dato que no aparece en lo escrito por el usuario se bloquea siempre, aunque el LLM insista.
        problemas = verificar_anclaje(argumentos, self._textos_usuario())
        if problemas:
            return {"ok": False, "errores": list(problemas.values()),
                    "accion": "Pregunta al usuario estos datos antes de volver a llamar a la herramienta."}

        resumen, resultado, _ = ejecutar_optimizar_dieta(argumentos, self.config_modelo, self.config_solver)
        if resultado is not None:
            self.ultimo_resultado = resultado
            self.ultimos_argumentos = dict(argumentos)
            self.mostrar("\n" + formatear_reporte(resultado) + "\n")
        return resumen

    def _salidas_herramientas(self, llamadas: Sequence[tuple[str, Any]]) -> list[dict[str, Any]]:
        """Una salida por llamada (nombre, argumentos); solo se ejecuta la primera."""
        salidas: list[dict[str, Any]] = []
        for i, (nombre, argumentos) in enumerate(llamadas):
            if i > 0:
                salida = {"ok": False, "errores": ["Solo se ejecuta una llamada por turno."]}
            elif nombre != "optimizar_dieta":
                salida = {"ok": False, "errores": [f"Herramienta desconocida: {nombre}"]}
            elif not isinstance(argumentos, dict):
                salida = {"ok": False, "errores": ["Los argumentos no son un objeto JSON válido; vuelve a "
                                                   "llamar a la herramienta."]}
            else:
                salida = self._ejecutar_herramienta(dict(argumentos))
            salidas.append(salida)
        return salidas

    # -- turno de conversación --------------------------------------------------
    def responder(self, texto_usuario: str) -> str:
        """Procesa un mensaje del usuario y devuelve la respuesta del asistente."""
        self.mensajes.append({"role": "user", "content": texto_usuario})
        respuesta = self._chat(con_herramientas=True)
        if respuesta.stop_reason == "refusal":
            self.mensajes.pop()
            return RESPUESTA_RECHAZO
        # Se guarda el contenido completo (thinking incluido) tal como llegó.
        self.mensajes.append({"role": "assistant", "content": respuesta.content})
        llamadas = [b for b in respuesta.content if b.type == "tool_use"]
        if not llamadas:
            return _texto(respuesta) or "¿Podrías repetirlo, por favor?"

        # Cada tool_use necesita su tool_result, todos en un solo mensaje.
        salidas = self._salidas_herramientas([(b.name, b.input) for b in llamadas])
        self.mensajes.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": b.id, "content": json.dumps(s, ensure_ascii=False)}
            for b, s in zip(llamadas, salidas)]})
        exito = bool(salidas[0].get("ok"))
        if exito and not self.resumen_llm:
            contenido = self._resumen_fijo()
            self.mensajes.append({"role": "assistant", "content": contenido})
            return contenido
        seguimiento = self._chat(con_herramientas=False)
        contenido = _texto(seguimiento) if seguimiento.stop_reason != "refusal" else ""
        if not contenido:
            contenido = self._resumen_fijo() if exito else self._texto_error(salidas)
        self.mensajes.append({"role": "assistant", "content": seguimiento.content or contenido})
        return contenido

    def _resumen_fijo(self) -> str:
        r = self.ultimo_resultado
        if r is None or not r.ok or r.analisis is None:
            return "No fue posible generar el plan con esos datos."
        return (f"Listo: tu plan cuesta ${r.costo_total_usd:.2f} al día y aporta {r.analisis.energia_kcal:.0f} kcal "
                f"con {len(r.analisis.grupos_mddw)} grupos de alimentos. ¿Quieres ajustar algo?")

    @staticmethod
    def _texto_error(salidas: Sequence[dict[str, Any]]) -> str:
        partes = []
        for s in salidas:
            partes.extend(s.get("errores", []))
            if s.get("mensaje"):
                partes.append(s["mensaje"])
        return "Necesito revisar algunos datos: " + " ".join(partes) if partes else "¿Podrías repetirlo?"

    def guardar_ultimo_plan(self, carpeta: Path = Path("planes")) -> Path | None:
        if self.ultimo_resultado is None:
            return None
        carpeta.mkdir(parents=True, exist_ok=True)
        marca = datetime.now().strftime("%Y%m%d_%H%M%S")
        txt = carpeta / f"plan_{marca}.txt"
        txt.write_text(formatear_reporte(self.ultimo_resultado), encoding="utf-8")
        (carpeta / f"plan_{marca}.json").write_text(
            json.dumps(self.ultimo_resultado.a_dict(), ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        return txt


class ErrorClaudeCode(RuntimeError):
    """`claude -p` no se encontró, falló o no devolvió el JSON esperado."""


def localizar_claude() -> str | None:
    """Ruta del CLI de Claude Code (PATH o variable NUTRI_CLAUDE)."""
    return shutil.which(os.environ.get("NUTRI_CLAUDE", "claude"))


class AgenteClaudeCode(AgenteNutricional):
    """Mismo agente, pero cada turno lo procesa Claude Code (`claude -p`) con la suscripción del usuario.

    Claude Code corre sin herramientas, con --safe-mode (sin CLAUDE.md, plugins ni hooks) y en una
    carpeta temporal propia; la conversación continúa entre turnos con --resume. El prompt del sistema
    va en un archivo y el mensaje por la entrada estándar: así el texto con saltos de línea, comillas,
    & o % no pasa por la línea de comandos (que se rompe si 'claude' es un claude.cmd de npm).
    """

    ARCHIVO_PROMPT: Final[str] = "prompt_sistema.txt"

    def __init__(self, modelo: str | None = None, config_modelo: ConfigModelo | None = None,
                 config_solver: ConfigSolver | None = None, esfuerzo: str = ESFUERZO_DEFECTO,
                 resumen_llm: bool = True, mostrar: Callable[[str], None] = print,
                 ejecutable: str | None = None, timeout_s: float = 180.0) -> None:
        ejecutable = ejecutable or localizar_claude()
        if ejecutable is None:
            raise ErrorClaudeCode("No se encontró el comando 'claude' (Claude Code). Instálelo o defina "
                                  "NUTRI_CLAUDE con la ruta a claude.exe.")
        self.ejecutable = ejecutable
        self.timeout_s = timeout_s
        self.carpeta = Path(tempfile.mkdtemp(prefix="miku_"))
        (self.carpeta / self.ARCHIVO_PROMPT).write_text(PROMPT_CLAUDE_CODE, encoding="utf-8")
        self.sesion: str | None = None
        super().__init__(modelo or "Claude Code (suscripción)", config_modelo, config_solver, esfuerzo,
                         resumen_llm, mostrar)
        self.modelo_cli = modelo

    def reiniciar(self) -> None:
        super().reiniciar()
        self.sesion = None    # la próxima llamada abre una sesión nueva de Claude Code

    def _claude(self, texto: str) -> dict[str, Any]:
        """Envía un mensaje a la sesión y devuelve {accion, mensaje, datos?}."""
        comando = [self.ejecutable, "-p", "--output-format", "json", "--tools", "", "--safe-mode",
                   "--effort", self.esfuerzo, "--system-prompt-file", self.ARCHIVO_PROMPT,
                   "--json-schema", json.dumps(ESQUEMA_CLAUDE_CODE, ensure_ascii=True)]
        if self.modelo_cli:
            comando += ["--model", self.modelo_cli]
        nueva = self.sesion is None
        sesion = self.sesion or str(uuid.uuid4())
        comando += ["--session-id" if nueva else "--resume", sesion]
        try:
            proceso = subprocess.run(comando, input=texto, cwd=self.carpeta, capture_output=True, text=True,
                                     encoding="utf-8", errors="replace", timeout=self.timeout_s,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired as exc:
            raise ErrorClaudeCode(f"Claude Code no respondió en {self.timeout_s:.0f} s.") from exc
        except OSError as exc:                     # no se puede ejecutar: ruta inválida, permisos, antivirus
            raise ErrorClaudeCode(f"No se pudo ejecutar Claude Code ({self.ejecutable}): {exc}") from exc
        try:
            salida = json.loads(proceso.stdout)
        except json.JSONDecodeError:
            detalle = (proceso.stderr or proceso.stdout).strip()[-500:]
            raise ErrorClaudeCode(f"Claude Code terminó con código {proceso.returncode}: {detalle}") from None
        if salida.get("is_error") or not isinstance(salida.get("structured_output"), dict):
            raise ErrorClaudeCode(f"Claude Code devolvió un error: {str(salida.get('result'))[:500]}")
        self.sesion = sesion
        return salida["structured_output"]

    def responder(self, texto_usuario: str) -> str:
        n_previos = len(self.mensajes)
        sesion_previa = self.sesion
        self.mensajes.append({"role": "user", "content": texto_usuario})
        try:
            salida = self._claude(texto_usuario)
        except ErrorClaudeCode:
            del self.mensajes[n_previos:]
            self.sesion = sesion_previa
            raise
        mensaje = str(salida.get("mensaje") or "").strip()
        if salida.get("accion") != "optimizar":
            contenido = mensaje or "¿Podrías repetirlo, por favor?"
            self.mensajes.append({"role": "assistant", "content": contenido})
            return contenido

        resultado = self._ejecutar_herramienta(dict(salida.get("datos") or {}))
        exito = bool(resultado.get("ok"))
        if exito and not self.resumen_llm:
            contenido = self._resumen_fijo()
        else:
            seguimiento = self._claude("[Resultado de optimizar_dieta]\n" + json.dumps(resultado, ensure_ascii=False))
            contenido = str(seguimiento.get("mensaje") or "").strip() if seguimiento.get("accion") == "responder" \
                else ""
            if not contenido:
                contenido = self._resumen_fijo() if exito else self._texto_error([resultado])
        self.mensajes.append({"role": "assistant", "content": contenido})
        return contenido


def crear_cliente_gemini() -> openai.OpenAI:
    """Cliente de la API de Gemini (formato OpenAI); la clave se lee de GEMINI_API_KEY."""
    clave = os.environ.get("GEMINI_API_KEY")
    if not clave:
        raise openai.OpenAIError("no hay clave configurada (GEMINI_API_KEY).")
    return openai.OpenAI(api_key=clave, base_url=URL_GEMINI)


class AgenteGemini(AgenteNutricional):
    """Mismo agente sobre la API de Gemini (Google AI Studio), en su modo compatible con OpenAI.

    El historial usa el formato de OpenAI: el prompt del sistema se antepone en cada llamada y cada
    tool_call del asistente va seguido de un mensaje con rol "tool". Las tool_calls se guardan tal como
    llegaron: Gemini 3 exige recibir de vuelta su firma de pensamiento (extra_content.google).
    """

    def __init__(self, modelo: str = MODELO_GEMINI, config_modelo: ConfigModelo | None = None,
                 config_solver: ConfigSolver | None = None, esfuerzo: str = ESFUERZO_DEFECTO,
                 resumen_llm: bool = True, mostrar: Callable[[str], None] = print,
                 cliente: openai.OpenAI | None = None) -> None:
        super().__init__(modelo, config_modelo, config_solver, esfuerzo, resumen_llm, mostrar)
        self.cliente: Any = cliente   # None: se crea al primer uso (credenciales: GEMINI_API_KEY)

    def _chat(self, con_herramientas: bool) -> Any:
        # Tras la herramienta se pide solo texto (tool_choice "none"): evita bucles de llamadas.
        if self.cliente is None:
            self.cliente = crear_cliente_gemini()
        return self.cliente.chat.completions.create(
            model=self.modelo, max_tokens=MAX_TOKENS_GEMINI, reasoning_effort=_ESFUERZO_GEMINI[self.esfuerzo],
            messages=[{"role": "system", "content": PROMPT_SISTEMA}, *self.mensajes],
            tools=[HERRAMIENTA_GEMINI], tool_choice="auto" if con_herramientas else "none")

    def _texto_seguimiento(self) -> str:
        eleccion = self._chat(con_herramientas=False).choices[0]
        return "" if eleccion.finish_reason == "content_filter" else (eleccion.message.content or "").strip()

    def responder(self, texto_usuario: str) -> str:
        self.mensajes.append({"role": "user", "content": texto_usuario})
        eleccion = self._chat(con_herramientas=True).choices[0]
        if eleccion.finish_reason == "content_filter":     # bloqueado por los filtros de seguridad
            self.mensajes.pop()
            return RESPUESTA_RECHAZO
        mensaje = eleccion.message
        llamadas = mensaje.tool_calls or []
        entrada: dict[str, Any] = {"role": "assistant", "content": mensaje.content or ""}
        if llamadas:
            entrada["tool_calls"] = [c.model_dump(exclude_none=True) for c in llamadas]
        self.mensajes.append(entrada)
        if not llamadas:
            return (mensaje.content or "").strip() or "¿Podrías repetirlo, por favor?"

        def argumentos(texto: str | None) -> Any:
            try:
                return json.loads(texto or "{}")
            except json.JSONDecodeError:
                return None

        salidas = self._salidas_herramientas([(c.function.name, argumentos(c.function.arguments)) for c in llamadas])
        self.mensajes.extend({"role": "tool", "tool_call_id": c.id, "content": json.dumps(s, ensure_ascii=False)}
                             for c, s in zip(llamadas, salidas))
        exito = bool(salidas[0].get("ok"))
        contenido = "" if exito and not self.resumen_llm else self._texto_seguimiento()
        if not contenido:
            contenido = self._resumen_fijo() if exito else self._texto_error(salidas)
        self.mensajes.append({"role": "assistant", "content": contenido})
        return contenido


# ---------------------------------------------------------------------------
# Modos de ejecución
# ---------------------------------------------------------------------------

def _configurar_consola() -> None:
    """UTF-8 en la consola de Windows (tildes, ñ y símbolos) aunque se redirija la salida."""
    for flujo in (sys.stdout, sys.stderr):
        try:
            flujo.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass


def modo_demo(config_modelo: ConfigModelo, config_solver: ConfigSolver) -> int:
    """Resuelve los perfiles de referencia P1-P4 sin LLM (verifica ZIMPL + SCIP)."""
    for clave, datos in PERFILES_REFERENCIA.items():
        print(f"\n### {clave}: {datos['descripcion']}")
        perfil, errores, _ = normalizar_parametros(datos)
        if perfil is None:
            print("Errores:", errores)
            return 1
        try:
            print(formatear_reporte(optimizar_plan(perfil, config_modelo, config_solver)))
        except ErrorSolver as exc:
            print(f"[ERROR en {exc.etapa}] {exc}")
            if exc.salida:
                print(exc.salida[-1500:])
            return 2
    return 0


def modo_plan(argumentos_json: str, config_modelo: ConfigModelo, config_solver: ConfigSolver) -> int:
    """Resuelve un plan con θ en JSON (mismos campos que la herramienta) sin LLM: lo usa Claude Code.

    ``@ruta.json`` lee el JSON de un archivo UTF-8 (PowerShell 5.1 quita las comillas de los argumentos).
    """
    try:
        if argumentos_json.startswith("@"):
            argumentos_json = Path(argumentos_json[1:]).read_text(encoding="utf-8-sig")
        argumentos = json.loads(argumentos_json)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"JSON inválido: {exc}")
        return 1
    resumen, resultado, _ = ejecutar_optimizar_dieta(argumentos, config_modelo, config_solver)
    if resultado is None:
        print(json.dumps(resumen, ensure_ascii=False, indent=2))
        return 1
    print(formatear_reporte(resultado))
    return 0 if resultado.ok else 2


def modo_diagnostico(motor: str, modelo: str | None, config_solver: ConfigSolver) -> int:
    print(_linea("="))
    print(" DIAGNÓSTICO DEL ENTORNO")
    print(_linea("="))
    print(f" Python  : {sys.version.split()[0]} ({platform.system()} {platform.release()})")
    print(f" Carpeta : {Path.cwd()}")
    print(f" Consola : stdout={getattr(sys.stdout, 'encoding', '?')}  PYTHONUTF8={os.environ.get('PYTHONUTF8', '-')}")
    estado = 0
    for programa, info in verificar_instalacion(config_solver).items():
        if info["ok"]:
            print(f" [OK] {programa:6s}: {info['version']}  ({info['ruta']})")
        else:
            estado = 1
            print(f" [X]  {programa:6s}: {info.get('error', 'no responde')}")
    if estado == 0:
        perfil, _, _ = normalizar_parametros(PERFILES_REFERENCIA["P2"])
        try:
            prueba = replace(config_solver, conservar_archivos=False)
            r = optimizar_plan(perfil, ConfigModelo(), prueba)  # type: ignore[arg-type]
            print(f" [OK] MILP de prueba (P2): {r.estado}, costo ${r.costo_total_usd or 0:.2f}, {r.tiempo_s:.2f} s")
        except ErrorSolver as exc:
            estado = 1
            print(f" [X]  MILP de prueba falló en {exc.etapa}: {exc}")
    if motor == "claude-code":
        ruta = localizar_claude()
        if ruta is None:
            print(" [X]  No se encontró 'claude' (Claude Code). Instálelo o defina NUTRI_CLAUDE.")
            estado = 1
        else:
            try:
                version = subprocess.run([ruta, "--version"], capture_output=True, text=True, encoding="utf-8",
                                         errors="replace", timeout=60).stdout.strip()
                print(f" [OK] Claude Code: {version}  ({ruta})")
                # Turno real mínimo: comprueba la sesión de la suscripción y la respuesta JSON del esquema.
                agente = AgenteClaudeCode(modelo, timeout_s=120)
                salida = agente._claude("Diagnóstico técnico: responde con accion 'responder' y mensaje 'ok'.")
                print(f" [OK] Sesión de Claude Code: respondió '{str(salida.get('mensaje', ''))[:40]}' "
                      "con el formato esperado (usa tu suscripción)")
            except (subprocess.TimeoutExpired, OSError) as exc:
                estado = 1
                print(f" [X]  Claude Code no responde ({ruta}): {exc}")
            except ErrorClaudeCode as exc:
                estado = 1
                print(f" [X]  Claude Code: {exc}")
                print("      Abra 'claude' y use /login si la sesión no está iniciada.")
        print(_linea("="))
        return estado
    if motor == "gemini":
        modelo = modelo or MODELO_GEMINI
        try:
            info = crear_cliente_gemini().models.retrieve(modelo)    # no consume tokens
            print(f" [OK] API de Gemini: modelo {modelo} disponible ({info.id})")
        except openai.NotFoundError:
            estado = 1
            print(f" [X]  El modelo '{modelo}' no existe o su cuenta no tiene acceso.")
        except openai.APIConnectionError:
            estado = 1
            print(" [X]  Sin conexión con la API de Gemini: revise su internet.")
        except openai.OpenAIError as exc:    # sin clave, clave inválida (HTTP 400/401/403) o límite alcanzado
            estado = 1
            print(f" [X]  API de Gemini: {exc}")
            print(f"      {AYUDA_CLAVE_GEMINI}")
        print(_linea("="))
        return estado
    try:
        modelo = modelo or MODELO_DEFECTO
        cliente = anthropic.Anthropic()
        if not tiene_credenciales(cliente):
            raise anthropic.AnthropicError("no hay clave configurada (ANTHROPIC_API_KEY).")
        info = cliente.models.retrieve(modelo)    # no consume tokens
        print(f" [OK] API de Claude: modelo {info.id} ({info.display_name}) disponible")
    except anthropic.AuthenticationError:
        estado = 1
        print(" [X]  API de Claude: la clave ANTHROPIC_API_KEY no es válida.")
    except anthropic.NotFoundError:
        estado = 1
        print(f" [X]  El modelo '{modelo}' no existe o su cuenta no tiene acceso.")
    except anthropic.APIConnectionError:
        estado = 1
        print(" [X]  Sin conexión con la API de Claude: revise su internet.")
    except anthropic.AnthropicError as exc:    # p. ej. sin credenciales configuradas
        estado = 1
        print(f" [X]  API de Claude: {exc}")
        print(f"      {AYUDA_CLAVE}")
    print(_linea("="))
    return estado


AYUDA_CHAT: Final[str] = ("Comandos: 'salir' termina · 'reiniciar' nueva conversación · 'perfil' datos usados\n"
                          "          'guardar' exporta el último plan (TXT y JSON) · 'ayuda' muestra esta ayuda")


class ErrorCredenciales(RuntimeError):
    """Falta la clave del motor elegido (GEMINI_API_KEY o ANTHROPIC_API_KEY)."""


def crear_agente(motor: str, modelo: str | None, config_modelo: ConfigModelo, config_solver: ConfigSolver,
                 esfuerzo: str = ESFUERZO_DEFECTO, resumen_llm: bool = True,
                 mostrar: Callable[[str], None] = print) -> AgenteNutricional:
    """Agente del motor indicado (gemini | claude-code | api).

    Lanza ErrorCredenciales si falta la clave y ErrorClaudeCode si no se encuentra 'claude'.
    """
    if motor == "gemini":
        if not os.environ.get("GEMINI_API_KEY"):
            raise ErrorCredenciales(f"[API de Gemini] No hay clave configurada (GEMINI_API_KEY).\n{AYUDA_CLAVE_GEMINI}")
        return AgenteGemini(modelo or MODELO_GEMINI, config_modelo, config_solver, esfuerzo=esfuerzo,
                            resumen_llm=resumen_llm, mostrar=mostrar)
    if motor == "claude-code":
        return AgenteClaudeCode(modelo, config_modelo, config_solver, esfuerzo=esfuerzo, resumen_llm=resumen_llm,
                                mostrar=mostrar)
    cliente = anthropic.Anthropic()
    if not tiene_credenciales(cliente):
        raise ErrorCredenciales(f"[API de Claude] No hay clave configurada (ANTHROPIC_API_KEY).\n{AYUDA_CLAVE}")
    return AgenteNutricional(modelo or MODELO_DEFECTO, config_modelo, config_solver, esfuerzo=esfuerzo,
                             resumen_llm=resumen_llm, mostrar=mostrar, cliente=cliente)


def turno_seguro(agente: AgenteNutricional, texto: str) -> tuple[str, bool]:
    """Ejecuta un turno y devuelve (texto, ok). Ante un error de la API se deshace el turno del
    historial y el texto explica el problema al usuario."""
    n_previos = len(agente.mensajes)
    try:
        return agente.responder(texto), True
    except ErrorClaudeCode as exc:         # AgenteClaudeCode ya deshizo el turno
        return f"[Claude Code] {exc}", False
    except anthropic.AuthenticationError:
        error = "[API de Claude] La clave ANTHROPIC_API_KEY no es válida. Revise con --diagnostico."
    except anthropic.RateLimitError:
        error = "[API de Claude] Límite de uso alcanzado: espere un momento y vuelva a intentar."
    except anthropic.APIStatusError as exc:
        error = f"[API de Claude] Error {exc.status_code}: {exc.message}"
    except anthropic.APIConnectionError:
        error = "[API de Claude] Sin conexión: revise su internet y vuelva a intentar."
    except openai.RateLimitError:
        error = "[API de Gemini] Límite gratuito alcanzado (por minuto o por día): espere y vuelva a intentar."
    except openai.APIStatusError as exc:     # clave inválida llega como 400/401/403
        error = f"[API de Gemini] Error {exc.status_code}: {exc.message}. Revise con --diagnostico."
    except openai.APIConnectionError:
        error = "[API de Gemini] Sin conexión: revise su internet y vuelva a intentar."
    except Exception as exc:
        error = f"[Error] {type(exc).__name__}: {exc}"
    del agente.mensajes[n_previos:]
    return error, False


def modo_chat(agente: AgenteNutricional) -> int:
    print(_linea("="))
    print(f" NutriBot · Asistente nutricional de Mikuy (MILP, OMS/FAO) · modelo: {agente.modelo}")
    print(_linea("="))
    print(AYUDA_CHAT)
    print(f"\nAsistente: {SALUDO}")
    while True:
        try:
            texto = input("\nTú: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nHasta pronto.")
            return 0
        if not texto:
            continue
        comando = normalizar_texto(texto)
        if comando in {"salir", "exit", "quit", "chao", "adios"}:
            print("Asistente: ¡Hasta pronto! Cuida tu alimentación.")
            return 0
        if comando == "reiniciar":
            agente.reiniciar()
            print(f"Asistente: {SALUDO}")
            continue
        if comando == "ayuda":
            print(AYUDA_CHAT)
            continue
        if comando == "perfil":
            print(json.dumps(agente.ultimos_argumentos or {}, ensure_ascii=False, indent=2))
            continue
        if comando == "guardar":
            ruta = agente.guardar_ultimo_plan()
            print(f"Plan guardado en: {ruta}" if ruta else "Aún no hay un plan para guardar.")
            continue
        print("  (pensando...)", end="\r", flush=True)
        respuesta, ok = turno_seguro(agente, texto)
        print(" " * 20, end="\r")
        print(f"Asistente: {respuesta}" if ok else f"\n{respuesta}")


def main(argv: Sequence[str] | None = None) -> int:
    _configurar_consola()
    parser = argparse.ArgumentParser(description="NutriBot, asistente nutricional MILP de Mikuy (LLM + ZIMPL + SCIP).")
    parser.add_argument("--motor", default="gemini", choices=["gemini", "claude-code", "api"],
                        help="gemini: API de Gemini con GEMINI_API_KEY (defecto); claude-code: Claude Code con tu "
                             "suscripción; api: API de Claude con ANTHROPIC_API_KEY")
    parser.add_argument("--modelo", default=None,
                        help=f"Modelo del LLM (gemini: {MODELO_GEMINI}; claude-code: el de tu suscripción; "
                             f"api: {MODELO_DEFECTO})")
    parser.add_argument("--esfuerzo", default=ESFUERZO_DEFECTO, choices=["low", "medium", "high", "xhigh", "max"],
                        help=f"Esfuerzo de razonamiento (defecto: {ESFUERZO_DEFECTO}; en Gemini xhigh/max = high)")
    parser.add_argument("--demo", action="store_true", help="Resolver los perfiles P1-P4 sin LLM")
    parser.add_argument("--plan", metavar="JSON", default=None,
                        help="Resolver un plan sin LLM a partir de θ en JSON (campos de optimizar_dieta)")
    parser.add_argument("--diagnostico", action="store_true", help="Verificar Python, ZIMPL, SCIP y la API de Claude")
    parser.add_argument("--sin-resumen", action="store_true", help="No pedir comentario al LLM tras el plan")
    parser.add_argument("--max-alimentos", type=int, default=None, help="Tamaño máximo de la canasta (K)")
    parser.add_argument("--lambda", dest="lambda_", type=float, default=10.0,
                        help="Penalización Λ (USD) por compuesto funcional no cubierto")
    parser.add_argument("--margen-robusto", type=float, default=0.0,
                        help="Endurece mínimos/máximos en el MILP (p. ej. 0.05) para tolerar errores de porción")
    parser.add_argument("--dir-corridas", type=Path, default=None, help="Carpeta para .zpl/.lp/sol.txt")
    parser.add_argument("--no-conservar", action="store_true", help="Borrar los archivos de cada corrida")
    args = parser.parse_args(argv)

    config_modelo = ConfigModelo(max_alimentos=args.max_alimentos, lambda_compuestos=args.lambda_,
                                 margen_robusto=args.margen_robusto)
    config_solver = ConfigSolver(conservar_archivos=not args.no_conservar)
    if args.dir_corridas is not None:
        config_solver.dir_corridas = args.dir_corridas

    if args.diagnostico:
        return modo_diagnostico(args.motor, args.modelo, config_solver)
    if args.demo:
        return modo_demo(config_modelo, config_solver)
    if args.plan is not None:
        return modo_plan(args.plan, config_modelo, config_solver)

    for programa, info in verificar_instalacion(config_solver).items():
        if not info["ok"]:
            print(f"[Aviso] {programa} no disponible: {info.get('error')}")
    try:
        agente = crear_agente(args.motor, args.modelo, config_modelo, config_solver, esfuerzo=args.esfuerzo,
                              resumen_llm=not args.sin_resumen)
    except ErrorCredenciales as exc:
        print(exc)
        return 1
    except ErrorClaudeCode as exc:
        print(f"[Claude Code] {exc}")
        return 1
    return modo_chat(agente)


if __name__ == "__main__":
    sys.exit(main())
