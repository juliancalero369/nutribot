"""Pruebas unitarias sin solver: datos, BMR, cotas, normalización y generación del .zpl."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from data_foods import ALIMENTOS, COMPUESTOS, buscar_por_nombre, cargar_alimentos, validar_datos  # noqa: E402
from nutrition_math import (  # noqa: E402
    PERFILES_REFERENCIA,
    ConfigModelo,
    analizar_dieta,
    calcular_bmr,
    calcular_requerimientos,
    clasificar_patologias,
    generar_modelo_zpl,
    normalizar_parametros,
    resolver_terminos,
)


def perfil(**cambios):
    datos = {"peso_kg": 80, "altura_cm": 178, "edad": 30, "sexo": "masculino",
             "actividad": "moderado", "objetivo": "perdida", "patologias": [], "exclusiones": []}
    datos.update(cambios)
    p, errores, _ = normalizar_parametros(datos)
    assert not errores, errores
    return p


def test_dataset_completo():
    assert len(ALIMENTOS) == 95
    assert [a.id for a in ALIMENTOS] == list(range(1, 96))
    assert all(a.costo_g > 0 for a in ALIMENTOS)
    assert len(COMPUESTOS) == 21
    # todos los compuestos los aporta al menos un alimento
    assert all(any(c in a.compuestos for a in ALIMENTOS) for c in COMPUESTOS)


def test_correcciones_documentadas():
    crudo = {a.nombre: a for a in cargar_alimentos(aplicar_correcciones=False)}
    corregido = {a.nombre: a for a in ALIMENTOS}
    assert crudo["Patacón (Verde frito)"].grasa == 56.32
    assert corregido["Patacón (Verde frito)"].grasa == pytest.approx(14.04)
    assert corregido["Pollo en Pie / Crudo"].costo_g == pytest.approx(1.74 / 1000 / 0.50)
    assert any("Patacón" in aviso for aviso in validar_datos(ALIMENTOS))


def test_liquidos_convertidos_a_gramos():
    aceite = next(a for a in ALIMENTOS if a.nombre.startswith("Aceite de Girasol"))
    assert aceite.kcal_g == pytest.approx(828 / 92)          # 100 ml = 92 g
    assert aceite.costo_g == pytest.approx(3.66 / 920)


def test_bmr_mifflin_st_jeor():
    assert calcular_bmr(80, 178, 30, "masculino") == pytest.approx(1767.5)
    assert calcular_bmr(60, 165, 25, "femenino") == pytest.approx(1345.25)


def test_requerimientos_y_patologias():
    req = calcular_requerimientos(perfil(patologias=["presión alta", "diabetes"]))
    assert req.energia_objetivo == pytest.approx(1.55 * 1767.5 - 400)
    assert req.energia_min == pytest.approx(req.energia_objetivo * 0.95)
    assert req.sodio_max_mg == 1500
    assert req.azucar_libre_max == 0.05
    assert req.proteina_min_g == pytest.approx(1.2 * 80)


def test_piso_energetico_y_bajo_peso():
    req = calcular_requerimientos(perfil(peso_kg=45, altura_cm=160, edad=60, sexo="femenino",
                                         actividad="sedentario"))
    assert req.objetivo_aplicado == "mantenimiento"        # IMC < 18.5: sin déficit
    assert req.energia_objetivo >= 1200


def test_normalizacion_tolerante():
    p, errores, avisos = normalizar_parametros(
        {"peso_kg": "72,5 kg", "altura_cm": 1.68, "edad": "41", "sexo": "Mujer",
         "actividad": 1.55, "objetivo": "bajar de peso", "delta_kcal": 450,
         "patologias": "ninguna", "exclusiones": "lácteos, mariscos"})
    assert not errores
    assert (p.peso_kg, p.altura_cm, p.sexo, p.actividad, p.objetivo) == (72.5, 168, "femenino", "moderado", "perdida")
    assert p.delta_kcal == -450
    assert p.patologias == () and p.exclusiones == ("lácteos", "mariscos")


def test_errores_explicitos():
    _, errores, _ = normalizar_parametros({"peso_kg": 70, "edad": 15})
    texto = " ".join(errores)
    assert "altura" in texto and "adultos" in texto and "sexo" in texto


def test_exclusiones_por_categoria_y_nombre():
    resoluciones = {r.termino: r for r in resolver_terminos(["vegetariano", "sin gluten", "fresas", "xyz"],
                                                            ALIMENTOS)}
    nombres = lambda r: {a.nombre for a in ALIMENTOS if a.id in r.ids}  # noqa: E731
    assert "Pollo en Pie / Crudo" in nombres(resoluciones["vegetariano"])
    assert "Huevos Medianos" not in nombres(resoluciones["vegetariano"])
    assert "Pan Blanco (Molde)" in nombres(resoluciones["sin gluten"])
    assert nombres(resoluciones["fresas"]) == {"Fresas", "Mermelada de Fresa"}
    assert resoluciones["xyz"].criterio == "no_reconocido"
    assert [a.nombre for a in buscar_por_nombre("tomates", ALIMENTOS)][0].startswith("Tomate")


def test_zpl_contiene_modelo_del_paper():
    req = calcular_requerimientos(perfil(exclusiones=["cerdo"]))
    texto = generar_modelo_zpl(req, ConfigModelo(max_alimentos=15))
    for fragmento in ("minimize costo_total", "LAMBDA * s[j]", "subto energia_min", "subto sodio_oms",
                      "subto azucar_oms", "subto grasa_oms", "subto mddw_minimo", "subto cobertura",
                      "subto exclusion", "subto canasta_max", "subto tope_aceite", "var y[I] binary"):
        assert fragmento in texto
    assert texto.isascii()


def test_zpl_linea_base_sin_bloques():
    req = calcular_requerimientos(perfil())
    config = ConfigModelo(usar_oms=False, usar_macros=False, usar_porciones=False,
                          usar_diversidad=False, usar_compuestos=False)
    texto = generar_modelo_zpl(req, config)
    assert "var y[I]" not in texto and "sodio_oms" not in texto and "subto energia_min" in texto
    with pytest.raises(ValueError):
        generar_modelo_zpl(req, ConfigModelo(usar_porciones=False))     # compuestos sin porciones


def test_analizar_dieta_detecta_incumplimientos():
    req = calcular_requerimientos(perfil())
    sal = next(a.id for a in ALIMENTOS if a.nombre.startswith("Sal de Mesa"))
    yuca = next(a.id for a in ALIMENTOS if a.nombre.startswith("Yuca"))
    analisis = analizar_dieta({yuca: 1400.0, sal: 6.0}, req)
    fallas = {c.criterio for c in analisis.chequeos if not c.cumple}
    assert {"Sodio (OMS)", "Proteína", "Diversidad MDD-W", "Porciones dentro de cotas"} <= fallas


@pytest.mark.parametrize("clave", list(PERFILES_REFERENCIA))
def test_perfiles_referencia_validos(clave):
    p, errores, _ = normalizar_parametros(PERFILES_REFERENCIA[clave])
    assert p is not None and not errores


@pytest.mark.parametrize("terminos, soportadas, fuera, desconocidas", [
    (["no tengo cáncer"], [], [], []),                                   # negada: se ignora sin aviso
    (["glándula suprarrenal"], [], [], ["glándula suprarrenal"]),        # fragmento: no es "renal"
    (["no tengo diabetes ni hipertensión"], [], [], []),
    (["tengo diabetes pero no hipertensión"], ["diabetes"], [], []),
    (["no fumo, tengo cáncer"], [], ["cáncer en tratamiento"], []),      # la negación no cruza la coma
    (["no sé si tengo diabetes"], ["diabetes"], [], []),                 # duda: prudente
    (["problemas renales"], [], ["enfermedad renal"], []),
    (["diabética", "embarazada"], ["diabetes"], ["embarazo"], []),
])
def test_patologias_negacion_y_palabras_completas(terminos, soportadas, fuera, desconocidas):
    assert clasificar_patologias(terminos) == (soportadas, fuera, desconocidas)


@pytest.mark.parametrize("campo, texto, esperado", [
    ("actividad", "moderadamente activo", "moderado"),
    ("actividad", "ligeramente activa", "ligero"),
    ("actividad", "poco activo", "sedentario"),
    ("actividad", "no hago nada", "sedentario"),
    ("actividad", "muy activa", "activo"),
    ("actividad", "entreno 3 a 5 días", "moderado"),
    ("actividad", 1.55, "moderado"),
    ("objetivo", "no quiero subir de peso, quiero mantener", "mantenimiento"),
    ("objetivo", "quiero bajar de peso", "perdida"),
    ("sexo", "no soy mujer, soy hombre", "masculino"),
])
def test_mapeo_actividad_objetivo_sexo(campo, texto, esperado):
    p, errores, _ = normalizar_parametros(dict(PERFILES_REFERENCIA["P2"], **{campo: texto}))
    assert not errores and getattr(p, campo) == esperado


@pytest.mark.parametrize("campo, texto", [
    ("objetivo", "bajar grasa y ganar músculo"),
    ("actividad", "entre sedentario y moderado"),
])
def test_mapeo_ambiguo_pide_aclarar(campo, texto):
    p, errores, _ = normalizar_parametros(dict(PERFILES_REFERENCIA["P2"], **{campo: texto}))
    assert p is None and any("ambiguo" in e for e in errores)
