"""
experimentos.py
===============

Reproduce las cuatro fases experimentales del paper con el mismo motor del chatbot
y guarda los resultados en CSV (carpeta ``resultados``):

  E1  Ablación: de la línea base tipo Stigler (solo energía) al modelo completo.
  E2  Perfiles contrastantes P1-P4 (ver nutrition_math.PERFILES_REFERENCIA).
  E3  Tamaño de canasta limitado: K = 10..21 alimentos.
  E4  Monte Carlo: N compras simuladas por perfil con variación de precios (±15 %),
      desabastecimiento (10 %) y errores de porción (±15 %).

Ejemplos (PowerShell o CMD):
  python experimentos.py --todos
  python experimentos.py --e1 --e2 --perfiles P1,P4
  python experimentos.py --e4 --n 300 --semilla 2026
  python experimentos.py --todos --excel-es      # CSV con ';' y coma decimal (Excel en español)
"""

from __future__ import annotations

import argparse
import csv
import random
import statistics
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterable, Sequence

from data_foods import ALIMENTOS, COMPUESTOS
from nutrition_math import (
    PERFILES_REFERENCIA,
    ConfigModelo,
    PerfilUsuario,
    analizar_dieta,
    calcular_requerimientos,
    costo_relativo_sbu,
    normalizar_parametros,
)
from solver_service import ConfigSolver, ResultadoPlan, optimizar_plan

PASOS_ABLACION: list[tuple[str, dict[str, bool]]] = [
    ("B0 Línea base (solo energía)", dict(usar_oms=False, usar_macros=False, usar_porciones=False,
                                          usar_diversidad=False, usar_compuestos=False)),
    ("B1 + Salvaguardas OMS", dict(usar_macros=False, usar_porciones=False, usar_diversidad=False,
                                   usar_compuestos=False)),
    ("B2 + Macronutrientes", dict(usar_porciones=False, usar_diversidad=False, usar_compuestos=False)),
    ("B3 + Porciones lógicas", dict(usar_diversidad=False, usar_compuestos=False)),
    ("B4 + Diversidad MDD-W", dict(usar_compuestos=False)),
    ("B5 Modelo completo (+ compuestos)", dict()),
]


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def _perfil(clave: str) -> PerfilUsuario:
    perfil, errores, _ = normalizar_parametros(PERFILES_REFERENCIA[clave])
    if perfil is None:
        raise ValueError(f"Perfil {clave} inválido: {errores}")
    return perfil


def _escribir_csv(ruta: Path, filas: Sequence[dict[str, Any]], excel_es: bool) -> None:
    if not filas:
        return
    ruta.parent.mkdir(parents=True, exist_ok=True)
    columnas = list(dict.fromkeys(k for fila in filas for k in fila))

    def formato(valor: Any) -> Any:
        if excel_es and isinstance(valor, float):
            return f"{valor:.6g}".replace(".", ",")
        return valor

    with ruta.open("w", newline="", encoding="utf-8-sig") as archivo:   # BOM: Excel detecta UTF-8
        escritor = csv.DictWriter(archivo, fieldnames=columnas, delimiter=";" if excel_es else ",")
        escritor.writeheader()
        for fila in filas:
            escritor.writerow({k: formato(v) for k, v in fila.items()})
    print(f"  → {ruta}")


def _fila_resultado(resultado: ResultadoPlan) -> dict[str, Any]:
    a = resultado.analisis
    if not resultado.ok or a is None:
        return {"estado": resultado.estado}
    return {
        "estado": resultado.estado,
        "costo_usd": round(resultado.costo_total_usd or 0, 4),
        "pct_sbu_diario": round(costo_relativo_sbu(resultado.costo_total_usd or 0), 2),
        "energia_kcal": round(a.energia_kcal, 1),
        "proteina_g": round(a.proteina_g, 1),
        "grasa_pct_E": round(a.pct_grasa, 2),
        "azucares_libres_pct_E": round(a.pct_azucares_libres, 2),
        "sodio_mg": round(a.sodio_mg, 1),
        "n_alimentos": a.n_alimentos,
        "grupos_mddw": len(a.grupos_mddw),
        "compuestos_cubiertos": len(a.compuestos_cubiertos),
        "tiempo_s": round(resultado.tiempo_s, 3),
    }


# ---------------------------------------------------------------------------
# E1 - Ablación (RQ2)
# ---------------------------------------------------------------------------

def experimento_e1(perfiles: Iterable[str], solver: ConfigSolver, salida: Path, excel_es: bool,
                   base: ConfigModelo) -> None:
    print("\n[E1] Ablación: línea base → modelo completo")
    completo = base
    filas = []
    for clave in perfiles:
        perfil = _perfil(clave)
        req_completo = calcular_requerimientos(perfil, completo)
        for nombre, banderas in PASOS_ABLACION:
            config = replace(completo, **banderas)
            resultado = optimizar_plan(perfil, config, solver, diagnosticar=False)
            fila = {"perfil": clave, "paso": nombre, **_fila_resultado(resultado)}
            if resultado.ok:
                evaluacion = analizar_dieta(resultado.gramos, req_completo, completo)   # se juzga con TODAS las salvaguardas
                fallas = [c.criterio for c in evaluacion.chequeos if not c.cumple]
                fila |= {"incumplimientos_vs_completo": len(fallas), "detalle_incumplimientos": " | ".join(fallas),
                         "alimento_principal": max(resultado.porciones, key=lambda f: f["kcal"])["alimento"]}
            filas.append(fila)
            print(f"  {clave} {nombre:<36} {fila.get('estado'):<9} costo=${fila.get('costo_usd', float('nan')):.3f}"
                  f"  incumplimientos={fila.get('incumplimientos_vs_completo', '-')}")
    _escribir_csv(salida / "E1_ablacion.csv", filas, excel_es)


# ---------------------------------------------------------------------------
# E2 - Perfiles (RQ3)
# ---------------------------------------------------------------------------

def experimento_e2(perfiles: Iterable[str], solver: ConfigSolver, salida: Path, excel_es: bool,
                   base: ConfigModelo) -> dict[str, ResultadoPlan]:
    print("\n[E2] Perfiles contrastantes")
    resumen, detalle, resultados = [], [], {}
    for clave in perfiles:
        perfil = _perfil(clave)
        resultado = optimizar_plan(perfil, base, solver)
        resultados[clave] = resultado
        req = resultado.requerimientos
        fila = {"perfil": clave, "descripcion": PERFILES_REFERENCIA[clave]["descripcion"],
                "bmr_kcal": round(req.bmr, 1), "get_kcal": round(req.get, 1),
                "meta_kcal": round(req.energia_objetivo, 1), "proteina_min_g": round(req.proteina_min_g, 1),
                "sodio_max_mg": req.sodio_max_mg, **_fila_resultado(resultado),
                "compuestos_no_cubiertos": ", ".join(resultado.compuestos_no_cubiertos)}
        resumen.append(fila)
        for f in resultado.porciones:
            detalle.append({"perfil": clave, "alimento": f["alimento"], "gramos": f["gramos"],
                            "costo_usd": f["costo_usd"], "kcal": f["kcal"], "grupo_mddw": f["grupo_mddw"]})
        print(f"  {clave} {fila['descripcion']:<32} ${fila.get('costo_usd', float('nan')):.2f} "
              f"({fila.get('pct_sbu_diario', float('nan')):.1f} % SBU)  {fila.get('n_alimentos')} alimentos")
    _escribir_csv(salida / "E2_perfiles.csv", resumen, excel_es)
    _escribir_csv(salida / "E2_perfiles_alimentos.csv", detalle, excel_es)
    return resultados


# ---------------------------------------------------------------------------
# E3 - Tamaño de canasta (factibilidad y compromisos)
# ---------------------------------------------------------------------------

def experimento_e3(perfiles: Iterable[str], solver: ConfigSolver, salida: Path, excel_es: bool,
                   base: ConfigModelo, k_min: int = 10, k_max: int = 21) -> None:
    print(f"\n[E3] Canasta limitada K = {k_min}..{k_max}")
    filas = []
    for clave in perfiles:
        perfil = _perfil(clave)
        for k in range(k_min, k_max + 1):
            resultado = optimizar_plan(perfil, replace(base, max_alimentos=k), solver, diagnosticar=True)
            fila = {"perfil": clave, "K": k, **_fila_resultado(resultado),
                    "compuestos_no_cubiertos": len(resultado.compuestos_no_cubiertos) if resultado.ok else None,
                    # objetivo del MILP = costo + Λ·(compuestos sin cubrir): decrece con K aunque el costo no
                    "objetivo_milp": round((resultado.costo_total_usd or 0) + base.lambda_compuestos
                                           * len(resultado.compuestos_no_cubiertos), 4) if resultado.ok else None,
                    "restricciones_en_conflicto": " | ".join(d["descripcion"] for d in resultado.diagnostico)}
            filas.append(fila)
        factibles = [f["K"] for f in filas if f["perfil"] == clave and f["estado"] == "optimo"]
        print(f"  {clave}: factible desde K = {min(factibles) if factibles else '—'}")
    _escribir_csv(salida / "E3_canasta.csv", filas, excel_es)


# ---------------------------------------------------------------------------
# E4 - Monte Carlo (RQ4)
# ---------------------------------------------------------------------------

def experimento_e4(perfiles: Iterable[str], solver: ConfigSolver, salida: Path, excel_es: bool,
                   base: ConfigModelo, n: int, semilla: int, variacion_precio: float, desabasto: float,
                   error_porcion: float) -> None:
    print(f"\n[E4] Monte Carlo: {n} compras/perfil (precio ±{variacion_precio:.0%}, "
          f"desabasto {desabasto:.0%}, porción ±{error_porcion:.0%}, semilla {semilla})")
    generador = random.Random(semilla)
    ids = [a.id for a in ALIMENTOS]
    viajes, resumen = [], []
    for clave in perfiles:
        perfil = _perfil(clave)
        nominal = optimizar_plan(perfil, base, solver, diagnosticar=False)
        costo_nominal = nominal.costo_total_usd or float("nan")
        costos, tiempos, cumple_total = [], [], 0
        cumple_por_criterio: dict[str, int] = {}
        factibles = 0
        inicio = time.perf_counter()
        for t in range(1, n + 1):
            multiplicador = {i: 1 + generador.uniform(-variacion_precio, variacion_precio) for i in ids}
            agotados = frozenset(i for i in ids if generador.random() < desabasto)
            config = replace(base, multiplicador_precio=multiplicador, no_disponibles=agotados)
            resultado = optimizar_plan(perfil, config, solver, diagnosticar=False)
            fila = {"perfil": clave, "viaje": t, "agotados": len(agotados), "estado": resultado.estado}
            if resultado.ok and resultado.requerimientos is not None:
                factibles += 1
                costos.append(resultado.costo_total_usd or 0)
                tiempos.append(resultado.tiempo_s)
                consumido = {i: g * (1 + generador.uniform(-error_porcion, error_porcion))
                             for i, g in sorted(resultado.gramos.items())}
                real = analizar_dieta(consumido, resultado.requerimientos, config)
                criterios = [c for c in real.chequeos if c.criterio not in {"Porciones dentro de cotas",
                                                                             "Exclusiones respetadas"}]
                for c in criterios:
                    cumple_por_criterio[c.criterio] = cumple_por_criterio.get(c.criterio, 0) + int(c.cumple)
                cumple = all(c.cumple for c in criterios)
                cumple_total += int(cumple)
                fila |= {"costo_usd": round(resultado.costo_total_usd or 0, 4),
                         "variacion_vs_nominal_pct": round(100 * ((resultado.costo_total_usd or 0) / costo_nominal - 1), 2),
                         "energia_consumida_kcal": round(real.energia_kcal, 1),
                         "sodio_consumido_mg": round(real.sodio_mg, 1),
                         "cumple_tras_error_porcion": cumple, "tiempo_s": round(resultado.tiempo_s, 3)}
            viajes.append(fila)
            if t % 50 == 0 or t == n:
                print(f"  {clave}: {t}/{n} viajes ({time.perf_counter() - inicio:.0f} s)")
        media = statistics.fmean(costos) if costos else float("nan")
        desv = statistics.stdev(costos) if len(costos) > 1 else float("nan")
        cuantiles = statistics.quantiles(costos, n=20) if len(costos) >= 20 else [float("nan")] * 19
        fila_resumen = {
            "perfil": clave, "viajes": n, "factibles_pct": round(100 * factibles / n, 1),
            "costo_nominal_usd": round(costo_nominal, 4), "costo_medio_usd": round(media, 4),
            "costo_desv_usd": round(desv, 4), "cv_costo_pct": round(100 * desv / media, 2) if costos else None,
            "costo_p5_usd": round(cuantiles[0], 4), "costo_p50_usd": round(statistics.median(costos), 4)
            if costos else None, "costo_p95_usd": round(cuantiles[-1], 4),
            "variacion_media_abs_pct": round(statistics.fmean(abs(c / costo_nominal - 1) for c in costos) * 100, 2)
            if costos else None,
            "cumple_todo_tras_error_pct": round(100 * cumple_total / factibles, 1) if factibles else None,
            "tiempo_mediano_s": round(statistics.median(tiempos), 3) if tiempos else None,
        }
        for criterio, cuenta in cumple_por_criterio.items():
            fila_resumen[f"cumple_{criterio}_pct"] = round(100 * cuenta / factibles, 1)
        resumen.append(fila_resumen)
        print(f"  {clave}: factibles {fila_resumen['factibles_pct']} %, costo ${media:.3f} ± {desv:.3f} "
              f"(CV {fila_resumen['cv_costo_pct']} %), cumplimiento tras error de porción "
              f"{fila_resumen['cumple_todo_tras_error_pct']} %")
    _escribir_csv(salida / "E4_montecarlo_viajes.csv", viajes, excel_es)
    _escribir_csv(salida / "E4_montecarlo_resumen.csv", resumen, excel_es)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Sequence[str] | None = None) -> int:
    for flujo in (sys.stdout, sys.stderr):
        try:
            flujo.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(description="Experimentos E1-E4 del paper (MILP nutricional).")
    parser.add_argument("--todos", action="store_true")
    parser.add_argument("--e1", action="store_true")
    parser.add_argument("--e2", action="store_true")
    parser.add_argument("--e3", action="store_true")
    parser.add_argument("--e4", action="store_true")
    parser.add_argument("--perfiles", default=",".join(PERFILES_REFERENCIA), help="p. ej. P1,P3")
    parser.add_argument("--n", type=int, default=300, help="Viajes de compra por perfil (E4)")
    parser.add_argument("--semilla", type=int, default=2026)
    parser.add_argument("--variacion-precio", type=float, default=0.15)
    parser.add_argument("--desabasto", type=float, default=0.10)
    parser.add_argument("--error-porcion", type=float, default=0.15)
    parser.add_argument("--salida", type=Path, default=Path("resultados"))
    parser.add_argument("--excel-es", action="store_true", help="CSV con ';' y coma decimal")
    parser.add_argument("--margen-robusto", type=float, default=0.0,
                        help="Endurece las cotas en el MILP (p. ej. 0.05); se evalúa con las nominales")
    parser.add_argument("--lambda", dest="lambda_", type=float, default=10.0, help="Penalización Λ (USD)")
    args = parser.parse_args(argv)

    perfiles = [p.strip().upper() for p in args.perfiles.split(",") if p.strip()]
    desconocidos = [p for p in perfiles if p not in PERFILES_REFERENCIA]
    if desconocidos:
        parser.error(f"Perfiles desconocidos: {desconocidos}. Disponibles: {list(PERFILES_REFERENCIA)}")
    if not any((args.todos, args.e1, args.e2, args.e3, args.e4)):
        parser.error("Indique --todos o alguno de --e1 --e2 --e3 --e4")

    solver = ConfigSolver(conservar_archivos=False)
    base = ConfigModelo(margen_robusto=args.margen_robusto, lambda_compuestos=args.lambda_)
    inicio = time.perf_counter()
    print(f"Compuestos funcionales: {len(COMPUESTOS)} | alimentos: {len(ALIMENTOS)} | perfiles: {perfiles}")
    if args.todos or args.e1:
        experimento_e1(perfiles, solver, args.salida, args.excel_es, base)
    if args.todos or args.e2:
        experimento_e2(perfiles, solver, args.salida, args.excel_es, base)
    if args.todos or args.e3:
        experimento_e3(perfiles, solver, args.salida, args.excel_es, base)
    if args.todos or args.e4:
        experimento_e4(perfiles, solver, args.salida, args.excel_es, base, args.n, args.semilla,
                       args.variacion_precio, args.desabasto, args.error_porcion)
    print(f"\nListo en {time.perf_counter() - inicio:.1f} s. Resultados en: {args.salida.resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
