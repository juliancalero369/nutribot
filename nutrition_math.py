"""
nutrition_math.py
=================

Motor determinista (parte matemática) del asistente nutricional:

1. Validación y normalización del vector de parámetros θ = [m, h, a, sexo, PAL, Δ,
   patologías, exclusiones] que extrae la capa conversacional.
2. Gasto energético: BMR (Mifflin-St Jeor) y requerimiento E = PAL·BMR + Δ.
3. Cotas personalizadas OMS/FAO (energía ±5 %, sodio, azúcares libres, grasas,
   proteína, diversidad MDD-W) y reglas clínicas por patología.
4. Generación del modelo ZIMPL (.zpl) del MILP:

       min  Σ_i c_i x_i + Λ Σ_j s_j
       s.a. (1-τ)E ≤ Σ_i kcal_i x_i ≤ (1+τ)E                  energía
            Σ_i Na_i x_i ≤ Na_max                              sodio (OMS)
            Σ_i (4·azl_i − 0.10·kcal_i) x_i ≤ 0                azúcares libres ≤ 10 % E
            Σ_i (9·g_i − 0.30·kcal_i) x_i ≤ 0                  grasa total ≤ 30 % E
            Σ_i (9·g_i − 0.15·kcal_i) x_i ≥ 0                  grasa ≥ 15 % E (extensión)
            Σ_i p_i x_i ≥ P_min                                proteína (extensión)
            lo_i y_i ≤ x_i ≤ up_i y_i                          porciones lógicas
            Σ_{i∈T_k} x_i ≤ U_k                                topes por categoría (aceites ≤ 30 g...)
            Σ_{i∈g} x_i ≥ 15 z_g ,  Σ_g z_g ≥ 5               MDD-W (FAO 2021)
            Σ_i a_ij y_i + s_j ≥ 1                             compuestos funcionales
            y_i = 0  ∀ i ∈ Excl ;  Σ_i y_i ≤ K (opcional)
            x_i ≥ 0, y_i, z_g, s_j ∈ {0,1}

5. Verificación independiente de una dieta (``analizar_dieta``): recalcula todos
   los nutrientes a partir de las porciones y comprueba cada salvaguarda.

Unidades: x_i en gramos/día; coeficientes por gramo (ver data_foods.Alimento).
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from typing import Any, Final, Iterable, Mapping, Sequence

from data_foods import (
    ALIMENTOS,
    COMPUESTOS,
    GRUPOS_MDDW,
    TOPES_CATEGORIA,
    Alimento,
    buscar_por_nombre,
    normalizar_texto,
)

# ---------------------------------------------------------------------------
# Constantes del modelo
# ---------------------------------------------------------------------------

NIVELES_PAL: Final[dict[str, float]] = {
    "sedentario": 1.2, "ligero": 1.375, "moderado": 1.55, "activo": 1.725,
}
OBJETIVOS: Final[tuple[str, ...]] = ("perdida", "mantenimiento", "ganancia")
RANGO_DELTA: Final[dict[str, tuple[float, float]]] = {
    "perdida": (-500.0, -300.0), "mantenimiento": (0.0, 0.0), "ganancia": (300.0, 500.0),
}
DELTA_DEFECTO: Final[dict[str, float]] = {"perdida": -400.0, "mantenimiento": 0.0, "ganancia": 400.0}
S_SEXO: Final[dict[str, float]] = {"masculino": 5.0, "femenino": -161.0}

#: Aporte mínimo para planes sin supervisión (rango inferior habitual en guías clínicas).
PISO_ENERGIA: Final[dict[str, float]] = {"masculino": 1500.0, "femenino": 1200.0}

#: Proteína (g/kg/día): FAO/OMS/UNU 2007 (0.83, nivel seguro), pérdida de peso con
#: preservación de masa magra (1.2) y ganancia muscular con entrenamiento (1.6, ISSN).
PROTEINA_G_KG: Final[dict[str, float]] = {"perdida": 1.2, "mantenimiento": 0.83, "ganancia": 1.6}
PROTEINA_G_KG_MAYOR_65: Final[float] = 1.0   # ESPEN: 1.0-1.2 g/kg en adultos mayores

#: Salario Básico Unificado de Ecuador 2026 (USD/mes) para expresar el costo relativo.
SBU_MENSUAL_USD: Final[float] = 482.0

EDAD_MIN, EDAD_MAX = 18, 100
PESO_MIN, PESO_MAX = 30.0, 300.0
ALTURA_MIN, ALTURA_MAX = 120.0, 230.0

#: Perfiles contrastantes del experimento E2 del paper (editables).
PERFILES_REFERENCIA: Final[dict[str, dict[str, Any]]] = {
    "P1": {"descripcion": "Hombre estudiante atleta", "peso_kg": 75, "altura_cm": 178, "edad": 21,
           "sexo": "masculino", "actividad": "activo", "objetivo": "ganancia", "delta_kcal": 400,
           "patologias": [], "exclusiones": []},
    "P2": {"descripcion": "Mujer estudiante activa", "peso_kg": 58, "altura_cm": 160, "edad": 20,
           "sexo": "femenino", "actividad": "activo", "objetivo": "mantenimiento",
           "patologias": [], "exclusiones": []},
    "P3": {"descripcion": "Mujer vegetariana", "peso_kg": 60, "altura_cm": 158, "edad": 32,
           "sexo": "femenino", "actividad": "ligero", "objetivo": "mantenimiento",
           "patologias": [], "exclusiones": ["vegetariano"]},
    "P4": {"descripcion": "Hombre adulto mayor hipertenso", "peso_kg": 82, "altura_cm": 168, "edad": 67,
           "sexo": "masculino", "actividad": "sedentario", "objetivo": "perdida", "delta_kcal": -300,
           "patologias": ["hipertension"], "exclusiones": []},
}


# ---------------------------------------------------------------------------
# Patologías y exclusiones
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class ReglaPatologia:
    clave: str
    descripcion: str
    sodio_max_mg: float | None = None
    azucar_libre_max: float | None = None
    excluir_etiquetas: frozenset[str] = frozenset()


REGLAS_PATOLOGIA: Final[dict[str, ReglaPatologia]] = {
    "hipertension": ReglaPatologia(
        "hipertension", "Hipertensión: sodio ≤ 1500 mg/día", sodio_max_mg=1500.0),
    "diabetes": ReglaPatologia(
        "diabetes", "Diabetes/prediabetes: azúcares libres ≤ 5 % de la energía (OMS)", azucar_libre_max=0.05),
    "dislipidemia": ReglaPatologia(
        "dislipidemia", "Colesterol/triglicéridos altos: se excluyen alimentos altos en grasa saturada "
        "o trans y embutidos (aproximación: el dataset no trae ácidos grasos saturados)",
        excluir_etiquetas=frozenset({"alto_grasa_saturada", "embutido"})),
    "celiaquia": ReglaPatologia(
        "celiaquia", "Enfermedad celíaca: se excluyen alimentos con gluten",
        excluir_etiquetas=frozenset({"gluten"})),
    "intolerancia_lactosa": ReglaPatologia(
        "intolerancia_lactosa", "Intolerancia a la lactosa: se excluyen lácteos",
        excluir_etiquetas=frozenset({"lacteo"})),
    "obesidad": ReglaPatologia(
        "obesidad", "Sobrepeso/obesidad: sin restricción extra (el déficit Δ lo gestiona el objetivo)"),
}

_SINONIMOS_PATOLOGIA: Final[dict[str, tuple[str, ...]]] = {
    "hipertension": ("hipertension", "hipertenso", "hipertensa", "presion alta", "presion arterial", "hta"),
    "diabetes": ("diabetes", "diabetico", "diabetica", "prediabetes", "glucosa alta", "azucar alta",
                 "resistencia a la insulina", "insulino"),
    "dislipidemia": ("dislipidemia", "colesterol", "trigliceridos", "hipercolesterolemia", "hiperlipidemia"),
    "celiaquia": ("celiaquia", "celiaco", "celiaca", "intolerancia al gluten", "alergia al gluten"),
    "intolerancia_lactosa": ("lactosa",),
    "obesidad": ("obesidad", "obeso", "obesa", "sobrepeso"),
}

#: Condiciones que requieren evaluación profesional: el sistema no genera plan.
_FUERA_DE_ALCANCE: Final[dict[str, tuple[str, ...]]] = {
    "embarazo": ("embarazo", "embarazada", "gestacion", "gestante"),
    "lactancia": ("lactancia", "lactante", "amamantando", "dando de lactar"),
    "enfermedad renal": ("renal", "rinon", "rinones", "dialisis", "nefropatia"),
    "trastorno de la conducta alimentaria": ("anorexia", "bulimia", "trastorno alimentario",
                                            "trastorno de la conducta alimentaria", "atracon"),
    "cáncer en tratamiento": ("cancer", "quimioterapia", "oncologico"),
}

_VACIOS: Final[frozenset[str]] = frozenset(
    {"", "ninguna", "ninguno", "no", "nada", "ningun", "ninguna patologia", "sin patologias", "n a", "na",
     "ninguna exclusion", "sin exclusiones", "todo", "como de todo", "ninguna alergia", "sano", "sana"})

#: Palabras clave de exclusión → (etiquetas, descripción).
CATEGORIAS_EXCLUSION: Final[dict[str, tuple[frozenset[str], str]]] = {
    "vegetariano": (frozenset({"carne_res", "cerdo", "pollo", "pescado", "embutido"}),
                    "dieta vegetariana (sin carnes ni pescado)"),
    "vegano": (frozenset({"carne_res", "cerdo", "pollo", "pescado", "embutido", "lacteo", "huevo",
                          "miel", "origen_animal"}), "dieta vegana (sin productos de origen animal)"),
    "gluten": (frozenset({"gluten"}), "sin gluten"),
    "lacteo": (frozenset({"lacteo"}), "sin lácteos"),
    "huevo": (frozenset({"huevo"}), "sin huevo"),
    "pescado": (frozenset({"pescado"}), "sin pescado ni mariscos"),
    "frutos_secos": (frozenset({"frutos_secos"}), "sin frutos secos"),
    "soya": (frozenset({"soya"}), "sin soya"),
    "cerdo": (frozenset({"cerdo"}), "sin cerdo"),
    "carne_res": (frozenset({"carne_res"}), "sin carne de res"),
    "pollo": (frozenset({"pollo"}), "sin pollo"),
    "carne": (frozenset({"carne_res", "cerdo", "pollo", "embutido"}), "sin carnes"),
    "carne_roja": (frozenset({"carne_res", "cerdo"}), "sin carnes rojas"),
    "embutido": (frozenset({"embutido"}), "sin embutidos"),
    "ultraprocesado": (frozenset({"ultraprocesado"}), "sin ultraprocesados"),
    "azucar": (frozenset({"azucar_anadida"}), "sin azúcar añadida"),
    "frito": (frozenset({"frito"}), "sin frituras"),
    "picante": (frozenset({"picante"}), "sin picante"),
}

_ALIAS_EXCLUSION: Final[dict[str, str]] = {
    "vegetariano": "vegetariano", "vegetariana": "vegetariano", "ovolactovegetariano": "vegetariano",
    "vegano": "vegano", "vegana": "vegano",
    "gluten": "gluten", "celiaco": "gluten", "celiaca": "gluten", "celiaquia": "gluten", "trigo": "gluten",
    "lacteo": "lacteo", "lacteos": "lacteo", "lactosa": "lacteo", "leche": "lacteo",
    "leche de vaca": "lacteo", "derivados lacteos": "lacteo",
    "huevo": "huevo", "huevos": "huevo",
    "pescado": "pescado", "pescados": "pescado", "marisco": "pescado", "mariscos": "pescado",
    "frutos secos": "frutos_secos", "fruto seco": "frutos_secos", "nueces": "frutos_secos",
    "nuez": "frutos_secos", "almendra": "frutos_secos", "almendras": "frutos_secos", "mani": "frutos_secos",
    "cacahuate": "frutos_secos", "cacahuete": "frutos_secos",
    "soya": "soya", "soja": "soya",
    "cerdo": "cerdo", "chancho": "cerdo", "puerco": "cerdo", "carne de cerdo": "cerdo",
    "res": "carne_res", "carne de res": "carne_res", "vaca": "carne_res", "ternera": "carne_res",
    "pollo": "pollo", "carne de pollo": "pollo", "aves": "pollo",
    "carne": "carne", "carnes": "carne",
    "carne roja": "carne_roja", "carnes rojas": "carne_roja",
    "embutido": "embutido", "embutidos": "embutido",
    "procesados": "ultraprocesado", "ultraprocesados": "ultraprocesado", "ultraprocesado": "ultraprocesado",
    "azucar": "azucar", "dulces": "azucar", "azucares": "azucar", "azucar anadida": "azucar",
    "frituras": "frito", "fritos": "frito", "frito": "frito",
    "picante": "picante", "picantes": "picante",
}

_PREFIJOS_EXCLUSION: Final[tuple[str, ...]] = (
    "soy alergico a ", "soy alergica a ", "alergia al ", "alergia a la ", "alergia a los ", "alergia a las ",
    "alergia a ", "alergico al ", "alergico a ", "alergica a ", "intolerancia a la ", "intolerancia al ",
    "intolerancia a ", "no como ", "no consumo ", "no tomo ", "no me gusta el ", "no me gusta la ",
    "no me gustan los ", "no me gustan las ", "no me gusta ", "no me gustan ", "sin ", "evitar ",
    "excluir ", "nada de ", "quiero que incluya ", "quiero ", "me gustaria ", "incluir ", "incluye ",
    "agregar ", "con ", "no ",
)


def _normalizar_lista(valor: Any) -> list[str]:
    """Acepta lista, tupla o texto separado por comas/'y'; elimina valores vacíos."""
    if valor is None:
        return []
    if isinstance(valor, str):
        partes = re.split(r"[,;/\n]|\s+y\s+|\s+e\s+", valor)
    elif isinstance(valor, (list, tuple, set)):
        partes = []
        for v in valor:
            partes.extend(_normalizar_lista(v))
        return partes
    else:
        partes = [str(valor)]
    salida = []
    for p in partes:
        p = p.strip()
        if normalizar_texto(p) not in _VACIOS:
            salida.append(p)
    return salida


def _limpiar_termino(termino: str) -> str:
    texto = normalizar_texto(termino)
    cambiado = True
    while cambiado:
        cambiado = False
        for prefijo in _PREFIJOS_EXCLUSION:
            if texto.startswith(prefijo):
                texto = texto[len(prefijo):].strip()
                cambiado = True
    texto = re.sub(r"^(el|la|los|las|un|una)\s+", "", texto)
    return texto.strip()


@dataclass(frozen=True, slots=True)
class ResolucionTermino:
    termino: str
    ids: tuple[int, ...]
    criterio: str                 # "categoria: ..." | "nombre" | "no_reconocido"


def resolver_terminos(terminos: Iterable[str], alimentos: Sequence[Alimento],
                      preferir_nombre: bool = False) -> list[ResolucionTermino]:
    """Traduce términos libres ('vegetariano', 'sin lácteos', 'fresas') a IDs de alimentos.

    Para exclusiones se prioriza la categoría (p. ej. 'huevo' excluye también lo que contiene huevo);
    para inclusiones (preferir_nombre=True) se prioriza el nombre ('huevos' → Huevos Medianos).
    """
    resultado: list[ResolucionTermino] = []
    for termino in terminos:
        limpio = _limpiar_termino(termino)
        if not limpio or limpio in _VACIOS:
            continue
        if preferir_nombre:
            por_nombre = buscar_por_nombre(limpio, alimentos)
            if por_nombre:
                resultado.append(ResolucionTermino(termino, tuple(a.id for a in por_nombre), "nombre"))
                continue
        clave = _ALIAS_EXCLUSION.get(limpio)
        if clave is None:  # ¿alguna palabra es una categoría? ("dieta vegana", "alimentos con gluten")
            for palabra in limpio.split():
                if palabra in _ALIAS_EXCLUSION and palabra not in {"leche", "res", "pollo", "carne"}:
                    clave = _ALIAS_EXCLUSION[palabra]
                    break
        if clave is not None:
            etiquetas, descripcion = CATEGORIAS_EXCLUSION[clave]
            ids = tuple(a.id for a in alimentos if a.etiquetas & etiquetas)
            resultado.append(ResolucionTermino(termino, ids, f"categoria: {descripcion}"))
            continue
        coincidencias = buscar_por_nombre(limpio, alimentos)
        if coincidencias:
            resultado.append(ResolucionTermino(termino, tuple(a.id for a in coincidencias), "nombre"))
        else:
            resultado.append(ResolucionTermino(termino, (), "no_reconocido"))
    return resultado


_NEGACIONES: Final[frozenset[str]] = frozenset(
    {"no", "sin", "ni", "nunca", "tampoco", "jamas", "ningun", "ninguna", "ninguno"})
#: Expresiones de duda: anulan la negación ("no sé si tengo diabetes" cuenta como mención).
_DUDAS: Final[tuple[str, ...]] = ("no se", "no estoy segur", "tal vez", "quizas", "creo", "posible", "sospech",
                                  "parece", "puede")
_RE_CLAUSULA: Final[re.Pattern[str]] = re.compile(r"[,.;:()!?\n]|\s(?:pero|aunque|y|e|o)\s", re.IGNORECASE)
_VENTANA_NEGACION: Final[int] = 4     # palabras previas en las que se busca la negación


def _mencion(clausula: str, claves: Iterable[str]) -> str | None:
    """'afirmada', 'negada' o None según alguna clave aparezca al inicio de una palabra de la cláusula.

    Al inicio de palabra (no como fragmento): "renal" no se detecta en "suprarrenal", pero
    "renales" y "diabetica" sí. Ante la duda gana "afirmada" (criterio prudente).
    """
    resultado = None
    for clave in claves:
        for coincidencia in re.finditer(rf"\b{re.escape(clave)}", clausula):
            previas = clausula[:coincidencia.start()].split()[-_VENTANA_NEGACION:]
            ventana = " ".join(previas)
            if _NEGACIONES & set(previas) and not any(d in ventana for d in _DUDAS):
                resultado = "negada"
            else:
                return "afirmada"
    return resultado


def clasificar_patologias(patologias: Iterable[str]) -> tuple[list[str], list[str], list[str]]:
    """Devuelve (claves soportadas, condiciones fuera de alcance, términos no reconocidos).

    Cada término se divide en cláusulas (comas, "pero", "y"...) y una condición solo cuenta si se
    menciona sin negación cercana: "no tengo cáncer" no excluye; "tengo cáncer" sí. Un término
    cuyas menciones están todas negadas se ignora sin aviso.
    """
    soportadas: list[str] = []
    fuera: list[str] = []
    desconocidas: list[str] = []
    for termino in patologias:
        texto = normalizar_texto(termino)
        if not texto or texto in _VACIOS:
            continue
        clausulas = [normalizar_texto(c) for c in _RE_CLAUSULA.split(termino)]
        reconocido = False
        for nombre, claves in _FUERA_DE_ALCANCE.items():
            menciones = {_mencion(c, claves) for c in clausulas}
            if "afirmada" in menciones:
                fuera.append(nombre)
            reconocido |= menciones != {None}
        for clave, sinonimos in _SINONIMOS_PATOLOGIA.items():
            menciones = {_mencion(c, sinonimos) for c in clausulas}
            if "afirmada" in menciones and clave not in soportadas:
                soportadas.append(clave)
            reconocido |= menciones != {None}
        if not reconocido:
            desconocidas.append(termino)
    return soportadas, fuera, desconocidas


# ---------------------------------------------------------------------------
# Perfil del usuario (θ) y normalización de parámetros
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class PerfilUsuario:
    peso_kg: float
    altura_cm: float
    edad: int
    sexo: str
    actividad: str
    objetivo: str
    delta_kcal: float
    patologias: tuple[str, ...] = ()
    exclusiones: tuple[str, ...] = ()
    inclusiones: tuple[str, ...] = ()

    @property
    def pal(self) -> float:
        return NIVELES_PAL[self.actividad]


_SINONIMOS_SEXO: Final[dict[str, tuple[str, ...]]] = {
    "masculino": ("masculino", "hombre", "varon", "male", "m", "h", "masc", "caballero", "senor", "chico"),
    "femenino": ("femenino", "mujer", "female", "f", "fem", "dama", "senora", "chica"),
}
_SINONIMOS_ACTIVIDAD: Final[dict[str, tuple[str, ...]]] = {
    "sedentario": ("sedentario", "sedentaria", "nada", "ninguna", "poca", "poco", "oficina", "inactivo",
                   "inactiva", "poco activo", "poco activa", "nada activo", "nada activa"),
    "ligero": ("ligero", "ligera", "leve", "bajo", "baja", "liviano", "1 3", "1 a 3", "ligeramente activo",
               "ligeramente activa", "levemente activo", "levemente activa"),
    "moderado": ("moderado", "moderada", "medio", "media", "intermedio", "3 5", "3 a 5", "moderadamente activo",
                 "moderadamente activa", "medianamente activo", "medianamente activa"),
    "activo": ("activo", "activa", "alto", "alta", "intenso", "intensa", "muy activo", "muy activa", "atleta",
               "deportista", "6 7", "diario", "todos los dias"),
}
_SINONIMOS_OBJETIVO: Final[dict[str, tuple[str, ...]]] = {
    "perdida": ("perdida", "perder", "bajar", "adelgazar", "deficit", "reducir peso", "quemar", "definir"),
    "ganancia": ("ganancia", "ganar", "subir", "aumentar", "musculo", "muscular", "volumen", "hipertrofia"),
    "mantenimiento": ("mantenimiento", "mantener", "mantenerme", "conservar", "igual", "equilibrio"),
}


def a_numero(valor: Any) -> float | None:
    if valor is None or isinstance(valor, bool):
        return None
    if isinstance(valor, (int, float)):
        return float(valor) if math.isfinite(float(valor)) else None
    coincidencia = re.search(r"-?\d+(?:[.,]\d+)?", str(valor))
    if not coincidencia:
        return None
    return float(coincidencia.group().replace(",", "."))


#: Sinónimos que ya expresan ausencia: "no hago nada" sigue siendo sedentario, no una negación.
_SIN_NEGACION: Final[frozenset[str]] = frozenset({"nada", "ninguna", "ninguno", "poca", "poco"})


def _negado(texto: str, inicio: int, termino: str) -> bool:
    """¿Hay una negación en las dos palabras previas? ("no quiero subir de peso")."""
    return termino not in _SIN_NEGACION and bool(_NEGACIONES & set(texto[:inicio].split()[-2:]))


def _mapear(valor: Any, sinonimos: Mapping[str, tuple[str, ...]]) -> tuple[str | None, list[str]]:
    """Devuelve (clave, candidatas): la clave solo si el texto menciona una única opción sin negar.

    Las expresiones de varias palabras ("poco activo", "1 a 3") se evalúan antes que las palabras
    sueltas y las tapan; los adverbios en -mente usan su base ("moderadamente" → "moderada").
    Si quedan varias opciones ("bajar grasa y ganar músculo"), clave = None y el llamador pregunta.
    """
    if valor is None:
        return None, []
    texto = normalizar_texto(str(valor))
    if not texto:
        return None, []
    if texto in sinonimos:
        return texto, [texto]
    encontrados: list[tuple[int, str]] = []
    frases = sorted(((s, c) for c, lista in sinonimos.items() for s in lista if " " in s), key=lambda x: -len(x[0]))
    for frase, clave in frases:
        patron = rf"\b{re.escape(frase)}\b"
        encontrados += [(m.start(), clave) for m in re.finditer(patron, texto)
                        if not _negado(texto, m.start(), frase)]
        texto = re.sub(patron, lambda m: "_" * len(m.group()), texto)   # misma longitud: posiciones intactas
    for m in re.finditer(r"\S+", texto):
        palabra = m.group()
        base = palabra[:-5] if palabra.endswith("mente") and len(palabra) > 7 else palabra
        clave = next((c for c, lista in sinonimos.items() if palabra in lista or base in lista), None)
        if clave is not None and not _negado(texto, m.start(), base):
            encontrados.append((m.start(), clave))
    candidatas = list(dict.fromkeys(c for _, c in sorted(encontrados)))
    return (candidatas[0] if len(candidatas) == 1 else None), candidatas


def normalizar_parametros(args: Mapping[str, Any]) -> tuple[PerfilUsuario | None, list[str], list[str]]:
    """Valida y normaliza los argumentos del function calling.

    Devuelve (perfil, errores, avisos). Si hay errores, perfil es None y los
    errores explican qué dato falta o es inválido (para que el LLM lo pregunte).
    """
    errores: list[str] = []
    avisos: list[str] = []

    peso = a_numero(args.get("peso_kg", args.get("peso", args.get("m"))))
    if peso is not None and re.search(r"lb|libra", str(args.get("peso_kg", "")), re.IGNORECASE):
        peso = round(peso * 0.45359237, 1)
        avisos.append(f"Peso convertido de libras a {peso} kg.")
    if peso is None:
        errores.append("Falta el peso corporal en kg (peso_kg).")
    elif not PESO_MIN <= peso <= PESO_MAX:
        errores.append(f"Peso fuera de rango ({peso:g} kg); debe estar entre {PESO_MIN:g} y {PESO_MAX:g} kg.")

    altura = a_numero(args.get("altura_cm", args.get("altura", args.get("h"))))
    if altura is not None and altura < 3.0:      # vino en metros (1.75)
        altura = round(altura * 100.0, 1)
        avisos.append(f"Altura interpretada en metros y convertida a {altura:g} cm.")
    if altura is None:
        errores.append("Falta la altura en cm (altura_cm).")
    elif not ALTURA_MIN <= altura <= ALTURA_MAX:
        errores.append(f"Altura fuera de rango ({altura:g} cm); debe estar entre "
                       f"{ALTURA_MIN:g} y {ALTURA_MAX:g} cm.")

    edad_num = a_numero(args.get("edad", args.get("a")))
    edad = int(round(edad_num)) if edad_num is not None else None
    if edad is None:
        errores.append("Falta la edad en años (edad).")
    elif edad < EDAD_MIN:
        errores.append("El sistema es solo para adultos (18 años o más); los menores requieren "
                       "evaluación pediátrica profesional.")
    elif edad > EDAD_MAX:
        errores.append(f"Edad fuera de rango ({edad} años).")
    elif edad > 80:
        avisos.append("Mifflin-St Jeor se validó en adultos de 19 a 78 años; interprete con cautela.")

    def ambiguo(dato: str, candidatas: list[str]) -> str:
        return (f"El {dato} es ambiguo (menciona {' y '.join(candidatas)}): pregunta al usuario cuál es "
                "antes de continuar.")

    sexo, candidatas = _mapear(args.get("sexo"), _SINONIMOS_SEXO)
    if len(candidatas) > 1:
        errores.append(ambiguo("sexo", candidatas))
    elif sexo is None:
        errores.append("Falta el sexo biológico: 'masculino' o 'femenino' (sexo).")

    actividad_raw = args.get("actividad", args.get("pal", args.get("nivel_actividad")))
    actividad, candidatas = _mapear(actividad_raw, _SINONIMOS_ACTIVIDAD)
    if len(candidatas) > 1:
        errores.append(ambiguo("nivel de actividad", candidatas))
    elif actividad is None:
        pal_num = a_numero(actividad_raw)
        if pal_num is not None and 1.0 <= pal_num <= 2.5:
            actividad = min(NIVELES_PAL, key=lambda k: abs(NIVELES_PAL[k] - pal_num))
            if abs(NIVELES_PAL[actividad] - pal_num) > 1e-9:
                avisos.append(f"PAL {pal_num:g} aproximado al nivel '{actividad}' ({NIVELES_PAL[actividad]}).")
        if actividad is None:
            errores.append("Falta el nivel de actividad: sedentario, ligero, moderado o activo (actividad).")

    objetivo, candidatas = _mapear(args.get("objetivo"), _SINONIMOS_OBJETIVO)
    if len(candidatas) > 1:
        errores.append(ambiguo("objetivo", candidatas))
    elif objetivo is None:
        errores.append("Falta el objetivo: perdida, mantenimiento o ganancia (objetivo).")

    patologias = tuple(_normalizar_lista(args.get("patologias")))
    exclusiones = tuple(_normalizar_lista(args.get("exclusiones")))
    inclusiones = tuple(_normalizar_lista(args.get("inclusiones")))

    if errores or objetivo is None:
        return None, errores, avisos

    delta = a_numero(args.get("delta_kcal", args.get("delta")))
    minimo, maximo = RANGO_DELTA[objetivo]
    if delta is None:
        delta = DELTA_DEFECTO[objetivo]
    else:
        if objetivo == "perdida" and delta > 0:
            delta = -delta                      # "déficit de 400" → −400
        if objetivo == "ganancia" and delta < 0:
            delta = -delta
        acotado = min(max(delta, minimo), maximo)
        if acotado != delta:
            avisos.append(f"Δ = {delta:+.0f} kcal fuera del rango permitido para '{objetivo}' "
                          f"[{minimo:+.0f}, {maximo:+.0f}]; se usa {acotado:+.0f} kcal.")
        delta = acotado

    perfil = PerfilUsuario(
        peso_kg=float(peso), altura_cm=float(altura), edad=int(edad), sexo=sexo,   # type: ignore[arg-type]
        actividad=actividad, objetivo=objetivo, delta_kcal=float(delta),           # type: ignore[arg-type]
        patologias=patologias, exclusiones=exclusiones, inclusiones=inclusiones,
    )
    return perfil, [], avisos


# ---------------------------------------------------------------------------
# Energía y antropometría
# ---------------------------------------------------------------------------

def calcular_bmr(peso_kg: float, altura_cm: float, edad: int, sexo: str) -> float:
    """BMR = 10·m + 6.25·h − 5·a + s_sexo (Mifflin-St Jeor, 1990)."""
    return 10.0 * peso_kg + 6.25 * altura_cm - 5.0 * edad + S_SEXO[sexo]


def calcular_get(bmr: float, pal: float) -> float:
    """Gasto energético total = PAL · BMR."""
    return pal * bmr


def calcular_imc(peso_kg: float, altura_cm: float) -> float:
    return peso_kg / (altura_cm / 100.0) ** 2


def clasificar_imc(imc: float) -> str:
    if imc < 18.5:
        return "bajo peso"
    if imc < 25:
        return "normal"
    if imc < 30:
        return "sobrepeso"
    return "obesidad"


# ---------------------------------------------------------------------------
# Configuración del modelo y requerimientos personalizados
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ConfigModelo:
    """Parámetros y bloques activables del MILP (los valores por defecto = modelo completo)."""

    tolerancia_energia: float = 0.05
    sodio_max_mg: float = 2000.0
    azucar_libre_max: float = 0.10
    grasa_max: float = 0.30
    grasa_min: float = 0.15
    mddw_min_grupos: int = 5
    mddw_umbral_g: float = 15.0
    lambda_compuestos: float = 10.0
    max_alimentos: int | None = None
    usar_oms: bool = True            # sodio, azúcares libres, grasa máx. (paper)
    usar_macros: bool = True         # proteína mín. y grasa mín. (extensión)
    usar_porciones: bool = True      # y_i y cotas lógicas (paper)
    usar_diversidad: bool = True     # z_g, MDD-W (paper)
    usar_compuestos: bool = True     # s_j y Λ (paper)
    modo_elastico: bool = False      # holguras penalizadas para diagnosticar infactibilidad
    penalizacion_elastica: float = 1000.0
    #: Fracción m para endurecer las cotas SOLO dentro del MILP (robustez ante errores de porción):
    #: mínimos ×(1+m), máximos ×(1−m), energía acotada hacia E. La verificación usa las cotas nominales.
    margen_robusto: float = 0.0
    multiplicador_precio: Mapping[int, float] = field(default_factory=dict)   # simulación E4
    no_disponibles: frozenset[int] = frozenset()                                # desabastecimiento E4

    def bloques_activos(self) -> list[str]:
        bloques = ["energía ±{:.0%}".format(self.tolerancia_energia)]
        if self.usar_oms:
            bloques.append("OMS (sodio, azúcares libres, grasa total)")
        if self.usar_macros:
            bloques.append("macronutrientes (proteína y grasa mínimas)")
        if self.usar_porciones:
            bloques.append("porciones lógicas (y_i)")
        if self.usar_diversidad:
            bloques.append(f"MDD-W ≥ {self.mddw_min_grupos} grupos (z_g)")
        if self.usar_compuestos:
            bloques.append(f"compuestos funcionales (s_j, Λ={self.lambda_compuestos:g})")
        if self.max_alimentos:
            bloques.append(f"canasta ≤ {self.max_alimentos} alimentos")
        if self.margen_robusto > 0:
            bloques.append(f"margen robusto {self.margen_robusto:.0%}")
        return bloques


@dataclass(frozen=True)
class Requerimientos:
    """Cotas personalizadas que alimentan el MILP (todas en unidades diarias)."""

    perfil: PerfilUsuario
    bmr: float
    get: float
    objetivo_aplicado: str
    delta_aplicado: float
    energia_objetivo: float
    energia_min: float
    energia_max: float
    sodio_max_mg: float
    azucar_libre_max: float
    grasa_max: float
    grasa_min: float
    proteina_min_g: float
    proteina_g_kg: float
    mddw_min_grupos: int
    mddw_umbral_g: float
    imc: float
    clasificacion_imc: str
    excluidos: tuple[int, ...]
    inclusiones: tuple[tuple[str, tuple[int, ...]], ...]
    detalle_exclusiones: tuple[tuple[str, str, tuple[int, ...]], ...]
    no_reconocidos: tuple[str, ...]
    patologias_aplicadas: tuple[str, ...]
    reglas: tuple[str, ...]
    avisos: tuple[str, ...]
    fuera_de_alcance: tuple[str, ...]

    def a_dict(self) -> dict[str, Any]:
        datos = asdict(self)
        datos["perfil"]["pal"] = self.perfil.pal
        return datos


def calcular_requerimientos(perfil: PerfilUsuario, config: ConfigModelo | None = None,
                            alimentos: Sequence[Alimento] = ALIMENTOS) -> Requerimientos:
    """Traduce θ en cotas numéricas (energía, OMS, proteína) y conjuntos (Excl, inclusiones)."""
    config = config or ConfigModelo()
    avisos: list[str] = []
    reglas: list[str] = []

    bmr = calcular_bmr(perfil.peso_kg, perfil.altura_cm, perfil.edad, perfil.sexo)
    get = calcular_get(bmr, perfil.pal)
    imc = calcular_imc(perfil.peso_kg, perfil.altura_cm)
    clase_imc = clasificar_imc(imc)

    objetivo, delta = perfil.objetivo, perfil.delta_kcal
    if objetivo == "perdida" and imc < 18.5:
        objetivo, delta = "mantenimiento", 0.0
        avisos.append(f"IMC {imc:.1f} (bajo peso): no se aplica déficit; el plan es de mantenimiento.")

    energia = get + delta
    piso = PISO_ENERGIA[perfil.sexo]
    if energia < piso:
        avisos.append(f"E = {energia:.0f} kcal está bajo el mínimo seguro sin supervisión "
                      f"({piso:.0f} kcal); se usa {piso:.0f} kcal.")
        energia = piso
    tol = config.tolerancia_energia
    reglas.append(f"E = PAL·BMR + Δ = {perfil.pal:g}×{bmr:.0f} {delta:+.0f} → {energia:.0f} kcal (±{tol:.0%})")

    # Patologías
    soportadas, fuera, desconocidas = clasificar_patologias(perfil.patologias)
    sodio_max = config.sodio_max_mg
    azucar_max = config.azucar_libre_max
    etiquetas_excluidas: set[str] = set()
    for clave in soportadas:
        regla = REGLAS_PATOLOGIA[clave]
        reglas.append(regla.descripcion)
        if regla.sodio_max_mg is not None:
            sodio_max = min(sodio_max, regla.sodio_max_mg)
        if regla.azucar_libre_max is not None:
            azucar_max = min(azucar_max, regla.azucar_libre_max)
        etiquetas_excluidas |= regla.excluir_etiquetas
    for termino in desconocidas:
        avisos.append(f"Patología '{termino}' no reconocida: no se aplicaron reglas específicas; "
                      "consulte a un profesional de salud.")

    # Proteína (peso ajustado si IMC ≥ 30 para no sobreestimar el requerimiento)
    g_kg = PROTEINA_G_KG[objetivo]
    if perfil.edad >= 65:
        g_kg = max(g_kg, PROTEINA_G_KG_MAYOR_65)
    peso_ref = perfil.peso_kg
    if imc >= 30:
        peso_ideal = 25.0 * (perfil.altura_cm / 100.0) ** 2
        peso_ref = peso_ideal + 0.25 * (perfil.peso_kg - peso_ideal)
        reglas.append(f"Proteína calculada con peso ajustado ({peso_ref:.1f} kg) por IMC ≥ 30")
    proteina_min = g_kg * peso_ref

    # Exclusiones (usuario + patologías + desabastecimiento)
    detalle: list[tuple[str, str, tuple[int, ...]]] = []
    no_reconocidos: list[str] = []
    excluidos: set[int] = set()
    for res in resolver_terminos(perfil.exclusiones, alimentos):
        if res.criterio == "no_reconocido":
            no_reconocidos.append(res.termino)
        else:
            excluidos.update(res.ids)
            detalle.append((res.termino, res.criterio, res.ids))
    if etiquetas_excluidas:
        ids = tuple(a.id for a in alimentos if a.etiquetas & etiquetas_excluidas)
        excluidos.update(ids)
        detalle.append(("patologías", "reglas clínicas", ids))
    if config.no_disponibles:
        excluidos.update(config.no_disponibles)
    for termino in no_reconocidos:
        avisos.append(f"Exclusión '{termino}' no coincide con ningún alimento de la canasta.")

    # Inclusiones (al menos un alimento de cada término)
    inclusiones: list[tuple[str, tuple[int, ...]]] = []
    for res in resolver_terminos(perfil.inclusiones, alimentos, preferir_nombre=True):
        ids = tuple(i for i in res.ids if i not in excluidos)
        if res.criterio == "no_reconocido" or not ids:
            avisos.append(f"Inclusión '{res.termino}' no disponible en la canasta (o excluida); se ignora.")
            continue
        inclusiones.append((res.termino, ids))
    if inclusiones and not config.usar_porciones:
        avisos.append("Las inclusiones requieren el bloque de porciones; se ignoran.")
        inclusiones = []

    if config.usar_oms:
        reglas.append(f"OMS: sodio ≤ {sodio_max:.0f} mg, azúcares libres ≤ {azucar_max:.0%} E, "
                      f"grasa total ≤ {config.grasa_max:.0%} E")
    if config.usar_macros:
        reglas.append(f"Proteína ≥ {proteina_min:.1f} g ({g_kg:g} g/kg), grasa ≥ {config.grasa_min:.0%} E")

    return Requerimientos(
        perfil=perfil, bmr=bmr, get=get, objetivo_aplicado=objetivo, delta_aplicado=delta,
        energia_objetivo=energia, energia_min=energia * (1 - tol), energia_max=energia * (1 + tol),
        sodio_max_mg=sodio_max, azucar_libre_max=azucar_max, grasa_max=config.grasa_max,
        grasa_min=config.grasa_min, proteina_min_g=proteina_min, proteina_g_kg=g_kg,
        mddw_min_grupos=config.mddw_min_grupos, mddw_umbral_g=config.mddw_umbral_g,
        imc=imc, clasificacion_imc=clase_imc, excluidos=tuple(sorted(excluidos)),
        inclusiones=tuple(inclusiones), detalle_exclusiones=tuple(detalle),
        no_reconocidos=tuple(no_reconocidos), patologias_aplicadas=tuple(soportadas),
        reglas=tuple(reglas), avisos=tuple(avisos), fuera_de_alcance=tuple(dict.fromkeys(fuera)),
    )


# ---------------------------------------------------------------------------
# Generación del modelo ZIMPL
# ---------------------------------------------------------------------------

def _n(valor: float) -> str:
    """Número en notación decimal fija (sin exponente) apto para ZIMPL."""
    if valor == 0 or abs(valor) < 1e-15:
        return "0"
    texto = f"{valor:.12f}".rstrip("0").rstrip(".")
    return texto if texto not in {"", "-0"} else "0"


_SIMBOLOS_ASCII: Final[dict[str, str]] = {
    "±": "+/-", "≥": ">=", "≤": "<=", "Λ": "Lambda", "Δ": "Delta", "τ": "tau", "·": "*",
    "×": "x", "µ": "u", "→": "->", "–": "-", "—": "-", "’": "'", "“": '"', "”": '"',
}


def _ascii(texto: str) -> str:
    """Comentarios ZIMPL en ASCII puro (evita problemas de codificación en Windows)."""
    for simbolo, reemplazo in _SIMBOLOS_ASCII.items():
        texto = texto.replace(simbolo, reemplazo)
    plano = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^\x20-\x7e]", "", plano)


def _conjunto(ids: Iterable[int]) -> str:
    return "{ " + ", ".join(str(i) for i in sorted(ids)) + " }"


#: Pesos de normalización de las holguras del modo elástico (1/escala de cada restricción).
def _pesos_elasticos(req: Requerimientos, config: ConfigModelo) -> dict[str, float]:
    pesos = {"emin": 1 / req.energia_objetivo, "emax": 1 / req.energia_objetivo}
    if config.usar_oms:
        pesos |= {"sodio": 1 / req.sodio_max_mg, "azucar": 1 / req.energia_objetivo,
                  "grasa_max": 1 / req.energia_objetivo}
    if config.usar_macros:
        pesos |= {"grasa_min": 1 / req.energia_objetivo, "proteina": 1 / max(req.proteina_min_g, 1.0)}
    if config.usar_diversidad:
        pesos["mddw"] = 1 / max(req.mddw_min_grupos, 1)
    # Exclusiones, inclusiones, porciones y tamaño de canasta K se mantienen duros:
    # son decisiones del usuario/experimento; el diagnóstico indica qué metas fallan con ellos.
    return pesos


DESCRIPCION_HOLGURAS: Final[dict[str, str]] = {
    "emin": "energía mínima", "emax": "energía máxima", "sodio": "sodio máximo",
    "azucar": "azúcares libres máximos", "grasa_max": "grasa total máxima",
    "grasa_min": "grasa mínima", "proteina": "proteína mínima", "mddw": "diversidad MDD-W",
    "canasta": "tamaño máximo de canasta",
}


def generar_modelo_zpl(req: Requerimientos, config: ConfigModelo | None = None,
                       alimentos: Sequence[Alimento] = ALIMENTOS) -> str:
    """Devuelve el texto del modelo ZIMPL personalizado (ASCII)."""
    config = config or ConfigModelo()
    if config.usar_compuestos and not config.usar_porciones:
        raise ValueError("El bloque de compuestos requiere el bloque de porciones (y_i ligado a x_i).")
    p = req.perfil
    ids = [a.id for a in alimentos]
    contiguos = ids == list(range(1, len(ids) + 1))
    conjunto_i = f"{{ 1 .. {len(ids)} }}" if contiguos else _conjunto(ids)
    elastico = config.modo_elastico
    pesos = _pesos_elasticos(req, config) if elastico else {}

    def holgura(clave: str, signo: str) -> str:
        return f' {signo} d["{clave}"]' if elastico and clave in pesos else ""

    L: list[str] = []
    w = L.append
    w("# " + "=" * 74)
    w("#  MILP - Dieta de minimo costo con salvaguardas OMS/FAO (MDD-W)")
    w("#  Archivo generado por nutrition_math.py - no editar a mano")
    w(f"#  Perfil: {p.sexo}, {p.edad} anios, {p.peso_kg:g} kg, {p.altura_cm:g} cm, "
      f"PAL={p.pal:g} ({p.actividad}), objetivo={req.objetivo_aplicado}, Delta={req.delta_aplicado:+.0f} kcal")
    w(f"#  BMR={req.bmr:.1f} kcal  GET={req.get:.1f} kcal  E={req.energia_objetivo:.1f} kcal")
    w("#  Bloques: " + _ascii("; ".join(config.bloques_activos())))
    if elastico:
        w("#  MODO ELASTICO: restricciones nutricionales con holguras penalizadas (diagnostico)")
    w("# " + "=" * 74)
    w("")
    w(f"set I := {conjunto_i};                 # alimentos (x_i en g/dia)")
    w("set G := { 1 .. 10 };                 # grupos FAO MDD-W")
    w(f"set J := {{ 1 .. {len(COMPUESTOS)} }};                 # compuestos funcionales")
    w("#  " + _ascii(", ".join(f"{j}={c}" for j, c in enumerate(COMPUESTOS, start=1))))
    w("")
    w("# --- Datos por alimento (por gramo comestible) " + "-" * 28)
    columnas = ["costo", "kcal", "prot", "grasa", "azl", "sodio", "lo", "up", "grupo"]
    w('set N := { ' + ", ".join(f'"{c}"' for c in columnas) + " };")
    w("param dat[I * N] :=")
    w("      | " + ", ".join(f'"{c}"' for c in columnas) + " |")
    for a in alimentos:
        multiplicador = config.multiplicador_precio.get(a.id, 1.0)
        lo, up = a.cotas_porcion
        valores = [a.costo_g * multiplicador, a.kcal_g, a.proteina_g, a.grasa_g, a.azucares_libres_g,
                   a.sodio_g, lo, up, a.grupo_mddw]
        w(f"|{a.id:>4}| " + ", ".join(_n(v) for v in valores) + f" |   # {_ascii(a.nombre)}")
    w(";")
    for nombre in columnas:
        w(f'param {nombre}[<i> in I] := dat[i, "{nombre}"];')
    w("")
    if config.usar_compuestos:
        pares = [f"<{a.id},{j}> 1" for a in alimentos
                 for j, c in enumerate(COMPUESTOS, start=1) if c in a.compuestos]
        w("# a[i,j] = 1 si el alimento i aporta el compuesto j")
        w("param a[I * J] :=")
        for k in range(0, len(pares), 8):
            w("   " + ", ".join(pares[k:k + 8]) + ("," if k + 8 < len(pares) else ""))
        w("   default 0;")
        w("")

    m = max(0.0, config.margen_robusto)
    w("# --- Cotas personalizadas " + "-" * 49)
    if m > 0:
        w(f"# Margen robusto m = {_n(m)}: minimos x(1+m), maximos x(1-m); energia acotada hacia E")
    w(f"param EMIN      := {_n(min(req.energia_min * (1 + m), req.energia_objetivo))};   # (1 - tau) E")
    w(f"param EMAX      := {_n(max(req.energia_max * (1 - m), req.energia_objetivo))};   # (1 + tau) E")
    if config.usar_oms:
        w(f"param NA_MAX    := {_n(req.sodio_max_mg * (1 - m))};   # mg/dia")
        w(f"param AZL_MAX   := {_n(req.azucar_libre_max * (1 - m))};   # fraccion de la energia")
        w(f"param GRASA_MAX := {_n(req.grasa_max * (1 - m))};")
    if config.usar_macros:
        w(f"param GRASA_MIN := {_n(req.grasa_min * (1 + m))};")
        w(f"param PROT_MIN  := {_n(req.proteina_min_g * (1 + m))};   # g/dia")
    if config.usar_diversidad:
        w(f"param MDD_MIN   := {req.mddw_min_grupos};")
        w(f"param UMBRAL    := {_n(req.mddw_umbral_g * (1 + m))};   # g/dia por grupo (FAO)")
    if config.usar_compuestos:
        w(f"param LAMBDA    := {_n(config.lambda_compuestos)};   # penalizacion por compuesto no cubierto")
    if config.usar_porciones and config.max_alimentos:
        w(f"param KMAX      := {int(config.max_alimentos)};")
    if req.excluidos:
        w(f"set EXCL := {_conjunto(req.excluidos)};")
    if elastico:
        w("set R := { " + ", ".join(f'"{r}"' for r in pesos) + " };")
        w("param wd[R] := " + ", ".join(f'<"{r}"> {_n(v)}' for r, v in pesos.items()) + ";")
        w(f"param PEN := {_n(config.penalizacion_elastica)};")
    w("")

    w("# --- Variables " + "-" * 60)
    w("var x[I] real >= 0;                   # gramos/dia del alimento i")
    if config.usar_porciones:
        w("var y[I] binary;                      # 1 si el alimento i se selecciona")
    if config.usar_diversidad:
        w("var z[G] binary;                      # 1 si el grupo g cuenta para MDD-W")
    if config.usar_compuestos:
        w("var s[J] binary;                      # 1 si el compuesto j queda sin cubrir")
    if elastico:
        w("var d[R] real >= 0;                   # holguras (modo elastico)")
    w("")

    w("# --- Funcion objetivo " + "-" * 53)
    terminos = ["(sum <i> in I: costo[i] * x[i])"]
    if config.usar_compuestos:
        terminos.append("(sum <j> in J: LAMBDA * s[j])")
    if elastico:
        terminos.append("(sum <r> in R: PEN * wd[r] * d[r])")
    w("minimize costo_total:\n    " + "\n  + ".join(terminos) + ";")
    w("")

    w("# --- Restricciones " + "-" * 56)
    w(f"subto energia_min: sum <i> in I: kcal[i] * x[i]{holgura('emin', '+')} >= EMIN;")
    w(f"subto energia_max: sum <i> in I: kcal[i] * x[i]{holgura('emax', '-')} <= EMAX;")
    if config.usar_oms:
        w(f"subto sodio_oms: sum <i> in I: sodio[i] * x[i]{holgura('sodio', '-')} <= NA_MAX;")
        w("subto azucar_oms: sum <i> in I: (4 * azl[i] - AZL_MAX * kcal[i]) * x[i]"
          f"{holgura('azucar', '-')} <= 0;")
        w("subto grasa_oms: sum <i> in I: (9 * grasa[i] - GRASA_MAX * kcal[i]) * x[i]"
          f"{holgura('grasa_max', '-')} <= 0;")
    if config.usar_macros:
        w("subto grasa_min: sum <i> in I: (9 * grasa[i] - GRASA_MIN * kcal[i]) * x[i]"
          f"{holgura('grasa_min', '+')} >= 0;")
        w(f"subto proteina_min: sum <i> in I: prot[i] * x[i]{holgura('proteina', '+')} >= PROT_MIN;")
    if config.usar_porciones:
        w("subto porcion_min: forall <i> in I: x[i] >= lo[i] * y[i];")
        w("subto porcion_max: forall <i> in I: x[i] <= up[i] * y[i];")
        for tipo, tope in TOPES_CATEGORIA.items():
            miembros = [a.id for a in alimentos if a.tipo_porcion == tipo]
            if len(miembros) > 1:
                w(f"subto tope_{tipo}: sum <i> in {_conjunto(miembros)}: x[i] <= {_n(tope)};")
    if config.usar_diversidad:
        w("subto mddw_umbral: forall <g> in G: sum <i> in I with grupo[i] == g: x[i] >= UMBRAL * z[g];")
        w(f"subto mddw_minimo: sum <g> in G: z[g]{holgura('mddw', '+')} >= MDD_MIN;")
    if config.usar_compuestos:
        w("subto cobertura: forall <j> in J: sum <i> in I with a[i,j] == 1: y[i] + s[j] >= 1;")
    if req.excluidos:
        variable = "y" if config.usar_porciones else "x"
        w(f"subto exclusion: forall <i> in EXCL: {variable}[i] == 0;")
    if config.usar_porciones and config.max_alimentos:
        w(f"subto canasta_max: sum <i> in I: y[i]{holgura('canasta', '-')} <= KMAX;")
    for k, (termino, ids_inc) in enumerate(req.inclusiones, start=1):
        w(f"subto incluir_{k}: sum <i> in {_conjunto(ids_inc)}: y[i] >= 1;   # {_ascii(termino)}")
    w("")
    return "\n".join(L)


# ---------------------------------------------------------------------------
# Verificación independiente de una dieta
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class Chequeo:
    criterio: str
    valor: float
    limite: str
    cumple: bool
    unidad: str = ""


@dataclass(frozen=True)
class AnalisisDieta:
    costo_usd: float
    energia_kcal: float
    proteina_g: float
    grasa_g: float
    carbohidratos_g: float
    azucares_libres_g: float
    sodio_mg: float
    pct_proteina: float
    pct_grasa: float
    pct_carbohidratos: float
    pct_azucares_libres: float
    gramos_por_grupo: dict[int, float]
    grupos_mddw: tuple[int, ...]
    compuestos_cubiertos: tuple[str, ...]
    compuestos_faltantes: tuple[str, ...]
    n_alimentos: int
    chequeos: tuple[Chequeo, ...]

    @property
    def cumple_todo(self) -> bool:
        return all(c.cumple for c in self.chequeos)

    def a_dict(self) -> dict[str, Any]:
        datos = asdict(self)
        datos["cumple_todo"] = self.cumple_todo
        datos["grupos_mddw_nombres"] = [GRUPOS_MDDW[g] for g in self.grupos_mddw]
        return datos


def analizar_dieta(porciones: Mapping[int, float], req: Requerimientos, config: ConfigModelo | None = None,
                   alimentos: Sequence[Alimento] = ALIMENTOS, umbral_g: float = 1e-6) -> AnalisisDieta:
    """Recalcula nutrientes y comprueba cada salvaguarda a partir de gramos/día."""
    config = config or ConfigModelo()
    por_id = {a.id: a for a in alimentos}
    elegidos = {i: g for i, g in porciones.items() if g > umbral_g}

    def total(atributo: str) -> float:
        return sum(getattr(por_id[i], atributo) * g for i, g in elegidos.items())

    costo = sum(por_id[i].costo_g * config.multiplicador_precio.get(i, 1.0) * g for i, g in elegidos.items())
    kcal, prot, grasa = total("kcal_g"), total("proteina_g"), total("grasa_g")
    carb, azl, sodio = total("carbohidratos_g"), total("azucares_libres_g"), total("sodio_g")
    base = kcal if kcal > 0 else 1.0
    gramos_grupo: dict[int, float] = {g: 0.0 for g in range(1, 11)}
    for i, g in elegidos.items():
        if por_id[i].grupo_mddw:
            gramos_grupo[por_id[i].grupo_mddw] += g
    tol_rel = 1e-4
    grupos = tuple(g for g, gr in gramos_grupo.items() if gr >= req.mddw_umbral_g * (1 - tol_rel))
    cubiertos = set().union(*(por_id[i].compuestos for i in elegidos)) if elegidos else set()

    chequeos: list[Chequeo] = [
        Chequeo("Energía", kcal, f"{req.energia_min:.0f}-{req.energia_max:.0f} kcal",
                req.energia_min * (1 - tol_rel) <= kcal <= req.energia_max * (1 + tol_rel), "kcal"),
    ]
    if config.usar_macros:
        chequeos.append(Chequeo("Proteína", prot, f"≥ {req.proteina_min_g:.1f} g",
                                prot >= req.proteina_min_g * (1 - tol_rel), "g"))
        chequeos.append(Chequeo("Grasa total (mín.)", 9 * grasa / base * 100, f"≥ {req.grasa_min:.0%} E",
                                9 * grasa >= req.grasa_min * kcal * (1 - tol_rel), "% E"))
    if config.usar_oms:
        chequeos.append(Chequeo("Grasa total (OMS)", 9 * grasa / base * 100, f"≤ {req.grasa_max:.0%} E",
                                9 * grasa <= req.grasa_max * kcal * (1 + tol_rel) + 1e-6, "% E"))
        chequeos.append(Chequeo("Azúcares libres (OMS)", 4 * azl / base * 100,
                                f"≤ {req.azucar_libre_max:.0%} E",
                                4 * azl <= req.azucar_libre_max * kcal * (1 + tol_rel) + 1e-6, "% E"))
        chequeos.append(Chequeo("Sodio (OMS)", sodio, f"≤ {req.sodio_max_mg:.0f} mg",
                                sodio <= req.sodio_max_mg * (1 + tol_rel), "mg"))
    if config.usar_diversidad:
        chequeos.append(Chequeo("Diversidad MDD-W", float(len(grupos)), f"≥ {req.mddw_min_grupos} de 10 grupos",
                                len(grupos) >= req.mddw_min_grupos, "grupos"))
    if req.excluidos:
        violados = [i for i in req.excluidos if i in elegidos]
        chequeos.append(Chequeo("Exclusiones respetadas", float(len(violados)), "0 alimentos excluidos",
                                not violados, "alimentos"))
    if config.usar_porciones:
        fuera = [i for i, g in elegidos.items()
                 if not (por_id[i].cotas_porcion[0] * (1 - tol_rel) - 1e-6 <= g
                         <= por_id[i].cotas_porcion[1] * (1 + tol_rel) + 1e-6)]
        for tipo, tope in TOPES_CATEGORIA.items():
            suma = sum(g for i, g in elegidos.items() if por_id[i].tipo_porcion == tipo)
            if suma > tope * (1 + tol_rel) + 1e-6:
                fuera.extend(i for i in elegidos if por_id[i].tipo_porcion == tipo)
        chequeos.append(Chequeo("Porciones dentro de cotas", float(len(fuera)), "0 fuera de rango",
                                not fuera, "alimentos"))
        if config.max_alimentos:
            chequeos.append(Chequeo("Tamaño de canasta", float(len(elegidos)), f"≤ {config.max_alimentos}",
                                    len(elegidos) <= config.max_alimentos, "alimentos"))
    for termino, ids_inc in req.inclusiones:
        chequeos.append(Chequeo(f"Incluye '{termino}'", float(sum(1 for i in ids_inc if i in elegidos)),
                                "≥ 1", any(i in elegidos for i in ids_inc), "alimentos"))

    return AnalisisDieta(
        costo_usd=costo, energia_kcal=kcal, proteina_g=prot, grasa_g=grasa, carbohidratos_g=carb,
        azucares_libres_g=azl, sodio_mg=sodio, pct_proteina=4 * prot / base * 100,
        pct_grasa=9 * grasa / base * 100, pct_carbohidratos=4 * carb / base * 100,
        pct_azucares_libres=4 * azl / base * 100, gramos_por_grupo=gramos_grupo, grupos_mddw=grupos,
        compuestos_cubiertos=tuple(c for c in COMPUESTOS if c in cubiertos),
        compuestos_faltantes=tuple(c for c in COMPUESTOS if c not in cubiertos),
        n_alimentos=len(elegidos), chequeos=tuple(chequeos),
    )


def costo_relativo_sbu(costo_diario: float, sbu_mensual: float = SBU_MENSUAL_USD) -> float:
    """Porcentaje del SBU diario (SBU/30) que representa el costo de la dieta."""
    return 100.0 * costo_diario / (sbu_mensual / 30.0)
