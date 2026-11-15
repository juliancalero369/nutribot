"""Pruebas de integración con los binarios reales de ZIMPL y SCIP (se omiten si no están en el PATH)."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nutrition_math import PERFILES_REFERENCIA, ConfigModelo, normalizar_parametros  # noqa: E402
from solver_service import (  # noqa: E402
    ConfigSolver,
    limpiar_corridas,
    optimizar_plan,
    parsear_solucion,
    verificar_instalacion,
)

requiere_solver = pytest.mark.skipif(not (shutil.which("zimpl") and shutil.which("scip")),
                                     reason="zimpl/scip no están en el PATH")


@pytest.fixture()
def config_solver(tmp_path: Path) -> ConfigSolver:
    return ConfigSolver(dir_corridas=tmp_path / "corridas", conservar_archivos=True)


def test_parsear_solucion_formato_scip():
    texto = ("solution status: optimal solution found\n"
             "objective value:                     1.49107133270898\n"
             "x#8                                              100 \t(obj:0.00117)\n"
             "y#8                                                1 \t(obj:0)\n"
             "d$emin                                      12.5 \t(obj:0.29)\n")
    sol = parsear_solucion(texto)
    assert sol.estado == "optimo" and sol.objetivo == pytest.approx(1.49107133270898)
    assert sol.valores == {"x#8": 100.0, "y#8": 1.0, "d$emin": 12.5}
    assert parsear_solucion("solution status: infeasible\nno solution available\n").estado == "infactible"


def test_limpiar_corridas_conserva_las_recientes(tmp_path: Path):
    nombres = [f"20261115_1000{s:02d}_abcdef" for s in range(6)]
    for nombre in nombres + ["mis_notas"]:                     # una carpeta ajena: nunca se toca
        (tmp_path / nombre).mkdir()
    actual = tmp_path / "20261115_100000_000000"               # mismo segundo que la más antigua
    actual.mkdir()
    assert limpiar_corridas(tmp_path, 3, actual=actual) == 4     # quedan la actual y las 2 más recientes
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([actual.name, *nombres[-2:], "mis_notas"])
    assert limpiar_corridas(tmp_path, 0) == 0                  # 0 = sin límite


def test_max_corridas_desde_variable_de_entorno(monkeypatch):
    monkeypatch.setenv("NUTRI_MAX_CORRIDAS", "7")
    assert ConfigSolver().max_corridas == 7
    monkeypatch.setenv("NUTRI_MAX_CORRIDAS", "muchas")
    assert ConfigSolver().max_corridas == 50


@requiere_solver
def test_instalacion_responde():
    informe = verificar_instalacion()
    assert informe["zimpl"]["ok"] and informe["scip"]["ok"]


@requiere_solver
@pytest.mark.parametrize("clave", list(PERFILES_REFERENCIA))
def test_perfiles_optimos_y_seguros(clave, config_solver):
    perfil, _, _ = normalizar_parametros(PERFILES_REFERENCIA[clave])
    resultado = optimizar_plan(perfil, ConfigModelo(), config_solver)
    assert resultado.ok and resultado.estado == "optimo"
    assert resultado.analisis is not None and resultado.analisis.cumple_todo, \
        [c for c in resultado.analisis.chequeos if not c.cumple]
    assert 0.5 < resultado.costo_total_usd < 5.0
    carpeta = Path(resultado.archivos["carpeta"])
    assert (carpeta / "modelo.zpl").is_file() and (carpeta / "modelo.lp").is_file() and (carpeta / "sol.txt").is_file()


@requiere_solver
def test_ruta_con_espacios_y_tildes(tmp_path):
    carpeta = tmp_path / "José Pérez" / "mis corridas"
    perfil, _, _ = normalizar_parametros(PERFILES_REFERENCIA["P2"])
    resultado = optimizar_plan(perfil, ConfigModelo(), ConfigSolver(dir_corridas=carpeta))
    assert resultado.ok


@requiere_solver
def test_infactible_con_diagnostico(config_solver):
    perfil, _, _ = normalizar_parametros(PERFILES_REFERENCIA["P1"])
    resultado = optimizar_plan(perfil, ConfigModelo(max_alimentos=6), config_solver)
    assert not resultado.ok and resultado.estado == "infactible"
    assert any(d["restriccion"] == "emin" for d in resultado.diagnostico)


@requiere_solver
def test_exclusiones_respetadas(config_solver):
    datos = dict(PERFILES_REFERENCIA["P2"], exclusiones=["vegano", "gluten"])
    perfil, _, _ = normalizar_parametros(datos)
    resultado = optimizar_plan(perfil, ConfigModelo(), config_solver)
    assert resultado.ok
    excluidos = set(resultado.requerimientos.excluidos)
    assert not excluidos & {f["id"] for f in resultado.porciones}


@requiere_solver
def test_fuera_de_alcance(config_solver):
    perfil, _, _ = normalizar_parametros(dict(PERFILES_REFERENCIA["P2"], patologias=["embarazo"]))
    resultado = optimizar_plan(perfil, ConfigModelo(), config_solver)
    assert not resultado.ok and resultado.estado == "fuera_de_alcance"
