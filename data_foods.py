"""
data_foods.py
=============

Canasta de referencia de 95 alimentos con precios locales de Ecuador
(supermercado Gran Akí, Ibarra) para el modelo MILP de dieta de mínimo costo.

Los valores nutricionales y precios de ``_DATOS_FUENTE`` reproducen *exactamente*
el archivo ``Datos Proyecto.csv`` del proyecto (95 filas, 31 columnas,
codificación Windows-1252). Sobre esa base se añade la información que el modelo
necesita y que el CSV no trae:

* ``grupo_mddw``: grupo de alimentos FAO MDD-W (1..10; 0 = no cuenta).
* ``azucares_libres``: azúcares libres estimados (g/100 g o g/100 ml), definición
  OMS 2015: azúcares añadidos + los de miel, jarabes y jugos. Los azúcares
  intrínsecos de frutas enteras y de la leche NO son azúcares libres.
* ``tipo_porcion``: clave de ``COTAS_PORCION`` (cotas lógicas de porción, g/día).
* ``densidad``: g/ml, para convertir los productos líquidos (base 100 ml) a gramos.
* ``rendimiento``: gramos del alimento tal como se describe (comestible o cocido)
  por gramo comprado. Corrige precios expresados sobre otra base (p. ej. peso
  vivo "en pie" o grano seco frente a valores nutricionales del grano cocido).
* ``etiquetas``: rasgos usados por las reglas de exclusión (vegetariano, gluten...).

Todas las cantidades que consume el MILP se exponen *por gramo* mediante las
propiedades ``costo_g``, ``kcal_g``, etc., de modo que la variable de decisión
x_i se expresa en gramos/día.

El módulo funciona sin archivos externos (dataset en memoria). Para trabajar con
una versión ampliada del CSV use ``cargar_csv(Path("Datos Proyecto.csv"))``.
"""

from __future__ import annotations

import csv
import re
import unicodedata
import warnings
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final, Iterable, Sequence

# ---------------------------------------------------------------------------
# Catálogos
# ---------------------------------------------------------------------------

#: Grupos de la Diversidad Dietética Mínima para Mujeres (FAO, 2021).
GRUPOS_MDDW: Final[dict[int, str]] = {
    0: "No cuenta para MDD-W",
    1: "Cereales, raíces y tubérculos blancos, plátanos",
    2: "Legumbres (fréjoles, arvejas, lentejas)",
    3: "Nueces y semillas",
    4: "Lácteos",
    5: "Carnes, aves y pescado",
    6: "Huevos",
    7: "Vegetales de hoja verde oscuro",
    8: "Otras frutas y verduras ricas en vitamina A",
    9: "Otras verduras",
    10: "Otras frutas",
}

#: Compuestos funcionales j ∈ J (columnas binarias a_ij del CSV), en orden.
COMPUESTOS: Final[tuple[str, ...]] = (
    "Hierro", "Fosforo", "Calcio", "Potasio", "Zinc", "Magnesio", "Fibra",
    "Colina", "Probioticos", "Omega-3", "Omega-9", "Yodo", "Glucosinolatos",
    "Pectina", "Nitratos", "Vit K", "Bromelina", "Citrulina", "Papaina",
    "Complejo B", "Antioxidantes",
)

#: Cotas lógicas de porción (g/día) aplicadas cuando el alimento se selecciona
#: (y_i = 1): lo_i * y_i <= x_i <= up_i * y_i.  Las tres primeras provienen del
#: paper (sal 1-5 g, aceites 5-30 g, básicos 70-100 g); el resto son porciones
#: caseras típicas y pueden ajustarse aquí sin tocar el resto del código.
COTAS_PORCION: Final[dict[str, tuple[float, float]]] = {
    "sal": (1.0, 5.0),
    "aceite": (5.0, 30.0),
    "basico": (70.0, 100.0),          # arroz y fideo (alimentos básicos del paper)
    "legumbre_seca": (70.0, 100.0),   # fréjol, lenteja, arveja, habas, garbanzo (básicos)
    "tuberculo": (80.0, 250.0),       # papa, yuca, melloco, plátanos
    "harina": (20.0, 80.0),           # harinas y maicena (coladas, masas)
    "cereal_desayuno": (30.0, 80.0),  # avena, granola, hojuelas, canguil
    "pan": (30.0, 100.0),
    "cocido": (80.0, 250.0),          # quinua cocida, menestra enlatada
    "preparado": (50.0, 150.0),       # chibil, empanadas, patacón
    "snack": (25.0, 75.0),            # galletas
    "carne": (50.0, 150.0),
    "pescado_conserva": (30.0, 120.0),
    "embutido": (20.0, 60.0),
    "huevo": (50.0, 150.0),           # 1 a 3 huevos medianos
    "lacteo_liquido": (100.0, 500.0),
    "yogur": (100.0, 250.0),
    "queso": (20.0, 80.0),
    "untable_lacteo": (10.0, 30.0),   # queso crema, crema de leche
    "grasa_untable": (5.0, 20.0),     # mantequilla, margarina
    "azucar": (5.0, 25.0),
    "dulce": (10.0, 30.0),            # mermelada, dulce de leche
    "verdura": (30.0, 150.0),
    "aromatica": (2.0, 15.0),         # ajo, ají
    "fruta": (50.0, 250.0),
    "fruta_grasa": (30.0, 150.0),     # aguacate
    "limon": (10.0, 60.0),
    "frutos_secos": (15.0, 40.0),
    "especia": (0.5, 3.0),
    "salsa": (5.0, 15.0),             # mostaza
    "infusion": (1.0, 5.0),           # té en hojas
}

#: Topes diarios por tipo de porción, sumando todos los alimentos del tipo (g/día).
#: Evitan que el optimizador "apile" sustitutos (p. ej. dos aceites de 30 g cada uno):
#: el paper fija aceites de cocina 5-30 g/día en total.
TOPES_CATEGORIA: Final[dict[str, float]] = {
    "sal": 5.0,
    "aceite": 30.0,
    "legumbre_seca": 150.0,  # palatabilidad: ≈ 2 porciones de menestra al día
    "harina": 100.0,
    "cereal_desayuno": 100.0,
    "azucar": 25.0,          # ≈ 5 % E en 2000 kcal (recomendación condicional OMS)
    "dulce": 30.0,
    "grasa_untable": 20.0,
    "untable_lacteo": 30.0,
}

# ---------------------------------------------------------------------------
# Datos fuente (copia fiel de "Datos Proyecto.csv")
# (nombre, categoría, precio, unidad_precio, base, kcal, proteína g, grasa g,
#  carbohidratos g, sodio mg, compuestos, otros micronutrientes)
# ---------------------------------------------------------------------------

_DATOS_FUENTE: Final[tuple[tuple, ...]] = (
    ("Aceite de Girasol (Girasoli)", "Aceites", 3.66, "L", "100 ml", 828, 0, 92, 0, 0,
     ("Antioxidantes",), "Vit E alta concentración"),
    ("Aceite de Oliva (Extra Virgen)", "Aceites", 12, "L", "100 ml", 884, 0, 100, 0, 0,
     ("Omega-9", "Antioxidantes"), "Omega 9 (Oleico), Polifenoles"),
    ("Acelga (Cocida sin sal)", "Verduras", 1.5, "kg", "100 g", 24.76, 1.88, 0.08, 4.13, 179,
     ("Potasio", "Antioxidantes"), "K: 549mg, Vit A: 306µg"),
    ("Aguacate (Variedad Fuerte)", "Verduras", 0.78, "kg", "100 g", 160, 2, 15, 9, 7,
     ("Potasio", "Antioxidantes"), "K: 485mg, Vit E"),
    ("Ají Rojo (Rocoto)", "Verduras", 0.71, "kg", "100 g", 46.68, 1.87, 0.44, 8.81, 5,
     ("Antioxidantes",), "Vit C: 143.70mg (Pico máximo)"),
    ("Ajo Fresco (Pelado)", "Verduras", 2.42, "kg", "100 g", 162.18, 6.36, 0.5, 33.06, 17,
     ("Potasio", "Antioxidantes"), "K: 401mg, Vit C: 31.20mg"),
    ("Arándanos", "Frutas", 8, "kg", "100 g", 57, 0.7, 0.3, 14.5, 1,
     ("Antioxidantes",), "Antocianinas y antioxidantes"),
    ("Arroz Blanco (Oso/Gustadina)", "Alacena - Arroz", 1.17, "kg", "100 g", 360, 7, 1, 79, 5,
     ("Hierro", "Fosforo"), "Fe: 0.8mg, P: moderado"),
    ("Arveja Blanca", "Alacena - Granos", 0.82, "kg", "100 g", 341, 24.5, 1.2, 60, 15,
     ("Hierro", "Potasio"), "Fe: 4.4mg, K: 981mg"),
    ("Atún en Aceite (Van Camp's)", "Conservas", 8.8, "kg", "100 g", 271, 21, 20, 0.5, 400,
     ("Hierro", "Omega-3"), "Fe: 1.5mg, Ácidos grasos Omega-3"),
    ("Avena (Quaker)", "Alacena - Coladas", 2.5, "kg", "100 g", 379, 13, 6.5, 67, 5,
     ("Hierro", "Zinc", "Fibra"), "Fe: 4.7mg, Zn: 3.9mg, Fibra dietaria"),
    ("Azúcar Blanca (San Carlos)", "Endulzantes", 1.31, "kg", "100 g", 387, 0, 0, 100, 0,
     (), "Calorías vacías absolutas"),
    ("Azúcar Morena", "Endulzantes", 1.4, "kg", "100 g", 377, 0.1, 0, 97, 28,
     ("Hierro", "Potasio"), "Fe: 0.7mg, K: 133mg"),
    ("Banana (Guineo)", "Frutas", 0.8, "kg", "100 g", 89, 1, 0.3, 23, 1,
     ("Potasio",), "K: 358mg (Alto valor muscular)"),
    ("Brócoli", "Verduras", 0.8, "kg", "100 g", 34, 2.8, 0.4, 6.6, 33,
     ("Calcio", "Potasio", "Antioxidantes"), "Vit C: 89mg, K: 316mg, Ca: 47mg"),
    ("Canguil (Maíz)", "Alacena - Granos", 2, "kg", "100 g", 387, 13, 5, 77, 8,
     ("Fibra",), "Fibra alta: 15g"),
    ("Carne Molida de Res", "Frescos - Carnes", 11.93, "kg", "100 g", 250, 26, 15, 0, 65,
     ("Hierro",), "Fe: 2.6mg (Hemo de alta absorción)"),
    ("Cebolla Paiteña", "Verduras", 0.31, "kg", "100 g", 40, 1.1, 0.1, 9.3, 4,
     ("Potasio", "Antioxidantes"), "Vit C: 7.4mg, K: 146mg, Quercetina"),
    ("Cebolla Perla", "Verduras", 0.4, "kg", "100 g", 40, 1.1, 0.1, 9.3, 4,
     ("Potasio", "Antioxidantes"), "Vit C: 7.4mg, K: 146mg"),
    ("Cerdo en Pie / Faenamiento", "Frescos - Carnes", 2.05, "kg", "100 g", 242, 26, 14, 0, 55,
     ("Hierro", "Zinc", "Complejo B"), "Tiamina B1, Zn: 2.3mg, Fe: 0.9mg"),
    ("Champiñones (Frescos)", "Hongos", 6, "kg", "100 g", 22, 3.1, 0.3, 3.3, 5,
     (), "Selenio celular, Ergosterol"),
    ("Chibil (Masa de maíz)", "Panadería", 3.5, "kg", "100 g", 261.2, 4.54, 17.64, 21.07, 461,
     ("Hierro", "Calcio", "Zinc"), "Ca: 52mg, Fe: 2.79mg, Zn: 0.92mg"),
    ("Chuleta de Cerdo", "Frescos - Carnes", 7.06, "kg", "100 g", 231, 24, 14, 0, 60,
     ("Zinc", "Complejo B"), "Tiamina B1 alta, Zn"),
    ("Col de Milán", "Verduras", 1.1, "kg", "100 g", 25, 1.3, 0.1, 5.8, 18,
     ("Potasio", "Antioxidantes"), "Vit C: 36mg, K: 170mg"),
    ("Coliflor", "Verduras", 0.5, "kg", "100 g", 25, 1.9, 0.3, 5, 30,
     ("Glucosinolatos", "Antioxidantes"), "Glucosinolatos protectores, Vit C"),
    ("Comino (Polvo)", "Condimentos", 15, "kg", "100 g", 375, 17.8, 22.2, 44.2, 168,
     ("Hierro",), "Fe: 66mg (Alto en laboratorio)"),
    ("Crema de Leche", "Lácteos - Grasas", 6, "L", "100 ml", 340, 2.8, 36, 2.7, 40,
     ("Antioxidantes",), "Grasas saturadas altas, Vit A"),
    ("Dulce de Leche / Manjar", "Untables", 6, "kg", "100 g", 370, 10, 10, 60, 130,
     ("Calcio",), "Ca: moderado derivado lácteo"),
    ("Empanadas de Viento", "Panadería", 4.5, "kg", "100 g", 357, 8.72, 12.15, 53.13, 940,
     ("Fosforo", "Calcio", "Zinc"), "P: 236mg, Ca: 16mg, Zn: 0.61mg"),
    ("Espárragos", "Verduras", 5.35, "kg", "100 g", 20, 2.2, 0.1, 3.8, 2,
     ("Vit K", "Complejo B"), "Vit K, Folato alto"),
    ("Espinaca", "Verduras", 1.5, "kg", "100 g", 23, 2.9, 0.4, 3.6, 79,
     ("Hierro", "Complejo B"), "Fe: 2.7mg (No hemo), Folatos altos"),
    ("Fideo Tallarín (Sumesa)", "Alacena - Pastas", 2.87, "kg", "100 g", 364.83, 13.04, 1.51, 74.77, 5,
     ("Fosforo", "Calcio", "Potasio"), "Ca: 18mg, K: 162mg, P: 150mg"),
    ("Fréjol Bola Roja", "Alacena - Granos", 1.04, "kg", "100 g", 337, 22.5, 1.1, 61, 12,
     ("Hierro", "Calcio", "Potasio"), "Fe: 5.0mg, K: 1393mg, Ca: 132mg"),
    ("Fréjol Canario", "Alacena - Granos", 2.51, "kg", "100 g", 347, 21.4, 1.2, 62, 15,
     ("Hierro", "Calcio", "Potasio"), "Fe: 5.1mg, K: 1406mg, Ca: 113mg"),
    ("Fresas", "Frutas", 3, "kg", "100 g", 32, 0.7, 0.3, 7.7, 1,
     ("Antioxidantes",), "Vit C altísima, Manganeso"),
    ("Frutos Secos (Nueces/Almendras)", "Snacks", 15, "kg", "100 g", 600, 15, 60, 20, 5,
     ("Magnesio",), "Mg: 270mg, Ácidos grasos saludables"),
    ("Galletas Club Social", "Snacks / Galletas", 5, "kg", "100 g", 458, 7, 18, 65, 584,
     ("Fibra",), "Grasas procesadas, Fibra baja"),
    ("Garbanzo", "Alacena - Granos", 2.8, "kg", "100 g", 364, 19, 6, 61, 24,
     ("Hierro", "Potasio", "Magnesio"), "Fe: 6.2mg, K: 875mg, Mg: 115mg"),
    ("Granola (Tradicional)", "Cereales Desayuno", 7.5, "kg", "100 g", 471, 10, 20, 64, 50,
     ("Magnesio", "Fibra"), "Fibra alta, Mg"),
    ("Habas (Secas)", "Alacena - Granos", 0.59, "kg", "100 g", 341, 26.1, 1.5, 58, 13,
     ("Hierro", "Fosforo", "Potasio"), "Fe: 6.7mg, K: 1062mg, P: 421mg"),
    ("Harina de Maíz", "Alacena - Harinas", 1.2, "kg", "100 g", 362, 8.1, 3.6, 76.8, 5,
     ("Fibra", "Antioxidantes"), "Vit A, Fibra"),
    ("Harina de Trigo (Al granel)", "Alacena - Harinas", 1.01, "kg", "100 g", 364, 10, 1, 76, 2,
     ("Hierro", "Calcio"), "Fe: enriquecido (est. 4mg), Ca: 15mg"),
    ("Hojuelas de Maíz (Cornflakes)", "Cereales Desayuno", 6, "kg", "100 g", 357, 8, 0.4, 84, 700,
     ("Hierro", "Complejo B"), "Enriquecido Vit B, Fe sintético"),
    ("Huevos Medianos", "Alimentos Frescos", 3, "kg", "100 g", 155, 13, 11, 1.1, 140,
     ("Hierro", "Colina", "Antioxidantes"), "Fe: 1.2mg, Vit A, Colina sistémica"),
    ("Leche de Soya", "Lácteos Vegetales", 2.5, "L", "100 ml", 54, 3.3, 1.8, 6, 50,
     ("Calcio", "Complejo B"), "Ca: 120mg (Añadido), Vit B12"),
    ("Leche Entera (La Lechera)", "Lácteos", 1.79, "L", "100 ml", 61, 3.2, 3.3, 4.7, 45,
     ("Calcio",), "Ca: 120mg (Biodisponible), Vit D"),
    ("Lechuga Iceberg", "Verduras", 0.25, "kg", "100 g", 14, 0.9, 0.1, 3, 10,
     ("Potasio",), "Matriz altamente acuosa, K: 141mg"),
    ("Lenteja Seca", "Alacena - Granos", 1.61, "kg", "100 g", 352, 24.6, 1, 63, 2,
     ("Hierro", "Potasio", "Complejo B"), "Fe: 6.5mg, K: 677mg, Ácido Fólico alto"),
    ("Limón Sutil (Manaba)", "Frutas", 0.33, "kg", "100 g", 30, 0.7, 0.2, 10.5, 2,
     ("Antioxidantes",), "Vit C: 29mg (Ácido ascórbico)"),
    ("Maicena (Royal)", "Alacena - Coladas", 5.22, "kg", "100 g", 381, 0.3, 0.1, 91, 9,
     (), "Micronutrientes residuales bajos"),
    ("Mantequilla (Con sal)", "Grasas", 6.5, "kg", "100 g", 717, 0.8, 81, 0.1, 600,
     ("Antioxidantes",), "Vit A, Grasas Saturadas altas"),
    ("Manzanas", "Frutas", 2.5, "kg", "100 g", 52, 0.2, 0.1, 14, 1,
     ("Pectina",), "Fibra soluble (Pectina)"),
    ("Maracuyá Amarilla", "Frutas", 1.2, "kg", "100 g", 70, 2.2, 3.52, 14, 28,
     ("Potasio", "Antioxidantes"), "Vit C sistémica alta, K: 284mg"),
    ("Margarina (Bonella)", "Grasas", 5.32, "kg", "100 g", 717, 0.2, 81, 0.4, 800,
     ("Antioxidantes",), "Vit A: añadida sintéticamente"),
    ("Melloco", "Tubérculos", 0.66, "kg", "100 g", 62, 1.5, 0.1, 14, 10,
     ("Potasio", "Antioxidantes"), "K: 250mg, Vit C: 15mg"),
    ("Melón", "Frutas", 0.8, "kg", "100 g", 34, 0.8, 0.2, 8, 16,
     ("Antioxidantes",), "Vit A (Betacaroteno asimilable)"),
    ("Menestra Enlatada", "Conservas", 4, "kg", "100 g", 100, 6, 0.5, 18, 400,
     ("Hierro", "Fibra"), "Fibra 5g, Fe: 2.1mg"),
    ("Mermelada de Fresa", "Untables", 4.5, "kg", "100 g", 278, 0.5, 0, 68, 12,
     ("Pectina",), "Azúcares añadidos altos, Pectina"),
    ("Mora de Castilla", "Frutas", 1.5, "kg", "100 g", 55, 1.3, 0.6, 12, 1,
     ("Potasio", "Antioxidantes"), "Vit C reactiva, K: 208mg"),
    ("Mostaza", "Condimentos", 3, "kg", "100 g", 60, 4, 3, 5, 1100,
     ("Glucosinolatos",), "Glucosinolatos, Alto perfil de sodio"),
    ("Multicereales (Mezcla)", "Alacena - Cereales", 4.5, "kg", "100 g", 360, 12, 3, 70, 200,
     ("Potasio", "Magnesio", "Fibra"), "K, Mg, Alta Fibra insoluble"),
    ("Naranjilla Común", "Frutas", 1.5, "kg", "100 g", 35, 0.8, 1.97, 6, 2,
     ("Potasio",), "K: 448mg (Alto impacto celular)"),
    ("Nuez Moscada", "Condimentos", 20, "kg", "100 g", 525, 5.8, 36.3, 49.3, 16,
     ("Calcio", "Magnesio"), "Ca: 184mg, Mg: 183mg"),
    ("Pan Blanco (Molde)", "Panadería", 3, "kg", "100 g", 266, 8.8, 3.3, 50, 450,
     ("Hierro", "Calcio"), "Ca, Fe añadidos artificialmente"),
    ("Pan de Yemas (Horneado)", "Panadería", 4.2, "kg", "100 g", 305, 9.2, 4, 58, 2600,
     ("Calcio", "Potasio"), "Ca: 9mg, K: 152mg"),
    ("Pan Integral (Molde)", "Panadería", 3.5, "kg", "100 g", 247, 10, 4, 41, 400,
     ("Fibra", "Complejo B"), "Fibra dietética: 7g, Complejo B"),
    ("Papa Chola", "Tubérculos", 0.42, "kg", "100 g", 77, 2, 0.1, 17, 6,
     ("Potasio", "Antioxidantes"), "K: 421mg muscular, Vit C"),
    ("Papaya", "Frutas", 1, "kg", "100 g", 43, 0.4, 0.2, 11, 8,
     ("Papaina", "Antioxidantes"), "Vit C: 60mg, Vit A, Papaína"),
    ("Patacón (Verde frito)", "Tradicionales", 3, "kg", "100 g", 263, 4.16, 56.32, 30, 530,
     ("Potasio", "Magnesio"), "K: 489mg, Mg: 37mg"),
    ("Pepinillo", "Verduras", 0.21, "kg", "100 g", 15, 0.6, 0.1, 3.6, 2,
     ("Potasio", "Magnesio"), "K: 147mg, Mg: 13mg"),
    ("Piña", "Frutas", 1, "kg", "100 g", 50, 0.5, 0.1, 13, 1,
     ("Bromelina", "Antioxidantes"), "Bromelina (enzima digestiva), Vit C"),
    ("Pitahaya (Amarilla/Roja)", "Frutas", 4, "kg", "100 g", 60, 1.2, 0, 13, 0,
     ("Antioxidantes",), "Prebióticos, Vit C promotora"),
    ("Plátano Maduro (Hervido)", "Frutas", 1, "kg", "100 g", 121, 1.2, 1.36, 31, 1,
     ("Potasio", "Magnesio"), "K: 26mg, Mg: 15mg"),
    ("Plátano Verde (Crudo)", "Frutas", 0.8, "kg", "100 g", 97, 1.3, 0.3, 25, 1,
     ("Potasio",), "Almidón resistente, K"),
    ("Pollo en Pie / Crudo", "Frescos - Carnes", 1.74, "kg", "100 g", 239, 27, 14, 0, 70,
     ("Hierro", "Zinc", "Complejo B"), "Zn: 1.3mg, Fe: 1.0mg, Niacina B3"),
    ("Queso Crema", "Lácteos - Untables", 8, "kg", "100 g", 342, 6, 34, 4, 300,
     (), "Grasas saturadas elevadas"),
    ("Queso Fresco", "Lácteos - Quesos", 5.5, "kg", "100 g", 299, 18, 24, 2, 500,
     ("Fosforo", "Calcio"), "Ca: 500mg, P"),
    ("Queso Mozzarella", "Lácteos - Quesos", 7, "kg", "100 g", 300, 22, 22, 2.2, 500,
     ("Calcio",), "Ca: 505mg"),
    ("Quinua (Cocida)", "Alacena - Granos", 4, "kg", "100 g", 120.08, 4.4, 1.92, 21.3, 7,
     ("Hierro", "Calcio", "Potasio", "Zinc"), "Ca: 17mg, Fe: 1.49mg, K: 172mg, Zn: 1.09mg"),
    ("Rábano", "Tubérculos", 0.8, "kg", "100 g", 16, 0.6, 0.1, 3.4, 39,
     ("Glucosinolatos", "Antioxidantes"), "Vit C, Glucosinolatos"),
    ("Remolacha", "Tubérculos", 0.66, "kg", "100 g", 43, 1.6, 0.1, 9.5, 78,
     ("Nitratos", "Complejo B"), "Folato, Manganeso, Nitratos bioactivos"),
    ("Rúcula", "Verduras", 4, "kg", "100 g", 25, 2.6, 0.7, 3.7, 27,
     ("Nitratos", "Vit K"), "Nitratos reductores de presión, Vit K"),
    ("Sal de Mesa (Crisal)", "Condimentos", 0.75, "kg", "100 g", 0, 0, 0, 0, 38758,
     ("Yodo",), "Yodo añadido por ley MSP"),
    ("Salchicha de Pollo/Cerdo", "Embutidos", 4.5, "kg", "100 g", 250, 12, 20, 4, 1000,
     (), "Conservantes artificiales"),
    ("Sandía", "Frutas", 0.6, "kg", "100 g", 30, 0.6, 0.2, 8, 1,
     ("Citrulina", "Antioxidantes"), "Licopeno protector, Citrulina"),
    ("Sardina (Tinapa Real)", "Conservas", 6.28, "kg", "100 g", 208, 24.6, 11.5, 0, 400,
     ("Hierro", "Calcio"), "Ca: 382mg (Alto valor espinal), Fe: 2.9mg"),
    ("Té (Negro/Verde en hojas)", "Infusiones", 25, "kg", "100 g", 1, 0, 0, 0.2, 3,
     ("Antioxidantes",), "Polifenoles, Antioxidantes"),
    ("Tocino (Bacon)", "Frescos - Carnes", 12, "kg", "100 g", 541, 37, 42, 1.4, 1700,
     (), "Altas grasas saturadas, Nitritos"),
    ("Tomate Cherry", "Verduras", 3, "kg", "100 g", 18, 0.9, 0.2, 3.9, 5,
     ("Antioxidantes",), "Vit C superior por volumen de cáscara"),
    ("Tomate de Árbol", "Frutas", 1.2, "kg", "100 g", 30, 1.5, 0.5, 8, 2,
     ("Hierro", "Antioxidantes"), "Vit A, Vit C, Fe: 0.6mg"),
    ("Tomate Riñón", "Verduras", 0.41, "kg", "100 g", 18, 0.9, 0.2, 3.9, 5,
     ("Antioxidantes",), "Vit C: 14mg, Licopeno bioactivo"),
    ("Uvas", "Frutas", 4.5, "kg", "100 g", 69, 0.7, 0.2, 18, 2,
     ("Potasio", "Antioxidantes"), "Resveratrol, K: 191mg"),
    ("Yogur Natural", "Lácteos - Derivados", 2.2, "L", "100 ml", 61, 3.5, 3.3, 4.7, 46,
     ("Calcio", "Probioticos"), "Probióticos bacterianos, Ca: 121mg"),
    ("Yuca (Funda)", "Tubérculos", 0.19, "kg", "100 g", 160, 1.4, 0.3, 38, 14,
     ("Fibra",), "Carbohidratos complejos fibrosos"),
    ("Zanahoria Amarilla", "Tubérculos", 0.24, "kg", "100 g", 41, 0.9, 0.2, 9.6, 69,
     ("Potasio", "Antioxidantes"), "Vit A: 835µg, K: 320mg"),
)

# ---------------------------------------------------------------------------
# Enriquecimiento: grupo MDD-W, azúcares libres (g/100), tipo de porción,
# etiquetas para exclusiones y nota de clasificación.
# Clasificación culinaria según FAO (2021); los casos discutibles se anotan.
# ---------------------------------------------------------------------------

_META: Final[dict[str, tuple[int, float, str, str, str]]] = {
    "Aceite de Girasol (Girasoli)": (0, 0, "aceite", "", ""),
    "Aceite de Oliva (Extra Virgen)": (0, 0, "aceite", "", ""),
    "Acelga (Cocida sin sal)": (7, 0, "verdura", "", ""),
    "Aguacate (Variedad Fuerte)": (10, 0, "fruta_grasa", "",
                                   "Clasificado como 'otras frutas'; algunas adaptaciones lo ubican en 'otras verduras'."),
    "Ají Rojo (Rocoto)": (9, 0, "aromatica", "picante", ""),
    "Ajo Fresco (Pelado)": (9, 0, "aromatica", "", ""),
    "Arándanos": (10, 0, "fruta", "", ""),
    "Arroz Blanco (Oso/Gustadina)": (1, 0, "basico", "", ""),
    "Arveja Blanca": (2, 0, "legumbre_seca", "legumbre", ""),
    "Atún en Aceite (Van Camp's)": (5, 0, "pescado_conserva", "pescado origen_animal", ""),
    "Avena (Quaker)": (1, 0, "cereal_desayuno", "gluten", "Avena: riesgo de contaminación cruzada con gluten."),
    "Azúcar Blanca (San Carlos)": (0, 100, "azucar", "azucar_anadida", ""),
    "Azúcar Morena": (0, 97, "azucar", "azucar_anadida", ""),
    "Banana (Guineo)": (10, 0, "fruta", "", ""),
    "Brócoli": (9, 0, "verdura", "",
                "No es hoja verde oscura (≈31 µg RAE/100 g): 'otras verduras'."),
    "Canguil (Maíz)": (1, 0, "cereal_desayuno", "", ""),
    "Carne Molida de Res": (5, 0, "carne", "carne_res origen_animal", ""),
    "Cebolla Paiteña": (9, 0, "verdura", "", ""),
    "Cebolla Perla": (9, 0, "verdura", "", ""),
    "Cerdo en Pie / Faenamiento": (5, 0, "carne", "cerdo origen_animal", ""),
    "Champiñones (Frescos)": (9, 0, "verdura", "", ""),
    "Chibil (Masa de maíz)": (1, 2, "preparado", "lacteo origen_animal",
                              "Preparación tradicional; puede contener queso o manteca (exclusión conservadora)."),
    "Chuleta de Cerdo": (5, 0, "carne", "cerdo origen_animal", ""),
    "Col de Milán": (9, 0, "verdura", "", ""),
    "Coliflor": (9, 0, "verdura", "", ""),
    "Comino (Polvo)": (0, 0, "especia", "", ""),
    "Crema de Leche": (0, 0, "untable_lacteo", "lacteo origen_animal alto_grasa_saturada",
                       "La crema se clasifica como grasa, no como lácteo (FAO)."),
    "Dulce de Leche / Manjar": (0, 40, "dulce", "lacteo origen_animal azucar_anadida",
                                "Dulce: no cuenta para MDD-W."),
    "Empanadas de Viento": (0, 8, "preparado", "gluten lacteo huevo frito ultraprocesado origen_animal",
                            "Masa frita con azúcar: no cuenta para MDD-W."),
    "Espárragos": (9, 0, "verdura", "", ""),
    "Espinaca": (7, 0, "verdura", "", ""),
    "Fideo Tallarín (Sumesa)": (1, 0, "basico", "gluten", ""),
    "Fréjol Bola Roja": (2, 0, "legumbre_seca", "legumbre", ""),
    "Fréjol Canario": (2, 0, "legumbre_seca", "legumbre", ""),
    "Fresas": (10, 0, "fruta", "", ""),
    "Frutos Secos (Nueces/Almendras)": (3, 0, "frutos_secos", "frutos_secos", ""),
    "Galletas Club Social": (0, 6, "snack", "gluten lacteo ultraprocesado",
                             "Snack salado empacado: no cuenta para MDD-W."),
    "Garbanzo": (2, 0, "legumbre_seca", "legumbre", ""),
    "Granola (Tradicional)": (1, 18, "cereal_desayuno", "gluten frutos_secos miel", ""),
    "Habas (Secas)": (2, 0, "legumbre_seca", "legumbre", ""),
    "Harina de Maíz": (1, 0, "harina", "", ""),
    "Harina de Trigo (Al granel)": (1, 0, "harina", "gluten", ""),
    "Hojuelas de Maíz (Cornflakes)": (1, 8, "cereal_desayuno", "gluten ultraprocesado",
                                      "Suele contener malta de cebada (gluten)."),
    "Huevos Medianos": (6, 0, "huevo", "huevo origen_animal", ""),
    "Leche de Soya": (2, 3, "lacteo_liquido", "soya", "Productos de soya se cuentan como legumbres."),
    "Leche Entera (La Lechera)": (4, 0, "lacteo_liquido", "lacteo origen_animal", ""),
    "Lechuga Iceberg": (9, 0, "verdura", "", ""),
    "Lenteja Seca": (2, 0, "legumbre_seca", "legumbre", ""),
    "Limón Sutil (Manaba)": (10, 0, "limon", "", ""),
    "Maicena (Royal)": (1, 0, "harina", "", ""),
    "Mantequilla (Con sal)": (0, 0, "grasa_untable", "lacteo origen_animal alto_grasa_saturada", ""),
    "Manzanas": (10, 0, "fruta", "", ""),
    "Maracuyá Amarilla": (10, 0, "fruta", "", ""),
    "Margarina (Bonella)": (0, 0, "grasa_untable", "alto_grasa_saturada ultraprocesado", ""),
    "Melloco": (1, 0, "tuberculo", "", ""),
    "Melón": (8, 0, "fruta", "", "Se asume melón de pulpa anaranjada (cantalupo), rico en vitamina A."),
    "Menestra Enlatada": (2, 1, "cocido", "legumbre ultraprocesado", ""),
    "Mermelada de Fresa": (0, 48.5, "dulce", "azucar_anadida", ""),
    "Mora de Castilla": (10, 0, "fruta", "", ""),
    "Mostaza": (0, 2, "salsa", "", ""),
    "Multicereales (Mezcla)": (1, 10, "cereal_desayuno", "gluten", ""),
    "Naranjilla Común": (10, 0, "fruta", "", ""),
    "Nuez Moscada": (0, 0, "especia", "", ""),
    "Pan Blanco (Molde)": (1, 5, "pan", "gluten ultraprocesado", ""),
    "Pan de Yemas (Horneado)": (0, 12, "pan", "gluten huevo lacteo origen_animal",
                                "Panadería dulce: no cuenta para MDD-W."),
    "Pan Integral (Molde)": (1, 4, "pan", "gluten", ""),
    "Papa Chola": (1, 0, "tuberculo", "", ""),
    "Papaya": (8, 0, "fruta", "", ""),
    "Patacón (Verde frito)": (1, 0, "preparado", "frito", ""),
    "Pepinillo": (9, 0, "verdura", "", ""),
    "Piña": (10, 0, "fruta", "", ""),
    "Pitahaya (Amarilla/Roja)": (10, 0, "fruta", "", ""),
    "Plátano Maduro (Hervido)": (1, 0, "tuberculo", "", ""),
    "Plátano Verde (Crudo)": (1, 0, "tuberculo", "", ""),
    "Pollo en Pie / Crudo": (5, 0, "carne", "pollo origen_animal", ""),
    "Queso Crema": (4, 0, "untable_lacteo", "lacteo origen_animal alto_grasa_saturada", ""),
    "Queso Fresco": (4, 0, "queso", "lacteo origen_animal", ""),
    "Queso Mozzarella": (4, 0, "queso", "lacteo origen_animal", ""),
    "Quinua (Cocida)": (1, 0, "cocido", "", ""),
    "Rábano": (9, 0, "verdura", "", ""),
    "Remolacha": (9, 0, "verdura", "", ""),
    "Rúcula": (7, 0, "verdura", "", ""),
    "Sal de Mesa (Crisal)": (0, 0, "sal", "", ""),
    "Salchicha de Pollo/Cerdo": (5, 2, "embutido",
                                 "cerdo pollo embutido ultraprocesado origen_animal alto_grasa_saturada", ""),
    "Sandía": (10, 0, "fruta", "", ""),
    "Sardina (Tinapa Real)": (5, 0, "pescado_conserva", "pescado origen_animal", ""),
    "Té (Negro/Verde en hojas)": (0, 0, "infusion", "", ""),
    "Tocino (Bacon)": (5, 1, "embutido", "cerdo embutido ultraprocesado origen_animal alto_grasa_saturada", ""),
    "Tomate Cherry": (9, 0, "verdura", "", ""),
    "Tomate de Árbol": (10, 0, "fruta", "", ""),
    "Tomate Riñón": (9, 0, "verdura", "", ""),
    "Uvas": (10, 0, "fruta", "", ""),
    "Yogur Natural": (4, 0, "yogur", "lacteo origen_animal", ""),
    "Yuca (Funda)": (1, 0, "tuberculo", "", ""),
    "Zanahoria Amarilla": (8, 0, "verdura", "", ""),
}

#: Densidades (g/ml) de los productos cuya base es 100 ml.
DENSIDADES: Final[dict[str, float]] = {
    "Aceite de Girasol (Girasoli)": 0.92,
    "Aceite de Oliva (Extra Virgen)": 0.91,
    "Crema de Leche": 1.00,
    "Leche de Soya": 1.03,
    "Leche Entera (La Lechera)": 1.03,
    "Yogur Natural": 1.04,
}

#: Correcciones de consistencia de datos (se aplican si aplicar_correcciones=True).
CORRECCIONES: Final[dict[str, tuple[dict[str, float], str]]] = {
    "Patacón (Verde frito)": (
        {"grasa": 14.04},
        "Grasa 56.32 g es incompatible con 263 kcal (Atwater = 644 kcal). "
        "Se usa 14.04 g, el valor que cierra el balance 4P + 9G + 4C = 263 kcal.",
    ),
}

#: Rendimiento (g comestibles o cocidos por g comprado) para precios en otra base.
RENDIMIENTOS: Final[dict[str, tuple[float, str]]] = {
    "Cerdo en Pie / Faenamiento": (
        0.56, "Precio por kg de peso vivo: rendimiento canal ≈75 % × carne comestible ≈75 % (FAO, 2007)."),
    "Pollo en Pie / Crudo": (
        0.50, "Precio por kg de peso vivo: rendimiento canal ≈72 % × porción comestible ≈70 % (FAO, 2007)."),
    "Quinua (Cocida)": (
        3.07, "Precio de grano seco y nutrientes de grano cocido: 368/120 kcal ≈ 3.07 g cocidos por g seco."),
}

#: Grupo MDD-W y tipo de porción por defecto para productos nuevos del CSV.
_DEFECTO_POR_CATEGORIA: Final[dict[str, tuple[int, str]]] = {
    "aceites": (0, "aceite"), "grasas": (0, "grasa_untable"), "verduras": (9, "verdura"),
    "frutas": (10, "fruta"), "tuberculos": (1, "tuberculo"), "alacena - arroz": (1, "basico"),
    "alacena - granos": (2, "legumbre_seca"), "alacena - pastas": (1, "basico"),
    "alacena - harinas": (1, "harina"), "alacena - coladas": (1, "harina"),
    "alacena - cereales": (1, "cereal_desayuno"), "cereales desayuno": (1, "cereal_desayuno"),
    "panaderia": (1, "pan"), "frescos - carnes": (5, "carne"), "conservas": (5, "pescado_conserva"),
    "embutidos": (5, "embutido"), "lacteos": (4, "lacteo_liquido"), "lacteos - quesos": (4, "queso"),
    "lacteos - derivados": (4, "yogur"), "endulzantes": (0, "azucar"), "untables": (0, "dulce"),
    "condimentos": (0, "especia"), "snacks": (0, "snack"), "hongos": (9, "verdura"),
    "infusiones": (0, "infusion"), "alimentos frescos": (6, "huevo"), "tradicionales": (1, "preparado"),
}


# ---------------------------------------------------------------------------
# Modelo de datos
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class Alimento:
    """Un producto de la canasta. Valores nutricionales por 100 g (o 100 ml)."""

    id: int
    nombre: str
    categoria: str
    precio: float                 # USD por kg o por L (según unidad_precio)
    unidad_precio: str            # "kg" | "L"
    base: str                     # "100 g" | "100 ml"
    kcal: float
    proteina: float
    grasa: float
    carbohidratos: float
    sodio: float                  # mg
    compuestos: frozenset[str]
    otros: str
    grupo_mddw: int
    azucares_libres: float        # g
    tipo_porcion: str
    densidad: float = 1.0         # g/ml (solo base 100 ml)
    rendimiento: float = 1.0      # g comestibles por g comprado
    etiquetas: frozenset[str] = frozenset()
    nota: str = ""

    # --- conversiones a "por gramo" (unidad de la variable x_i) ---------------
    @property
    def es_liquido(self) -> bool:
        return self.base.strip().lower().endswith("ml")

    @property
    def gramos_base(self) -> float:
        """Gramos que corresponden a la base nutricional (100 g o 100 ml)."""
        return 100.0 * (self.densidad if self.es_liquido else 1.0)

    @property
    def costo_g(self) -> float:
        """Costo en USD por gramo comestible."""
        gramos_por_unidad = 1000.0 * (self.densidad if self.unidad_precio.upper() == "L" else 1.0)
        return self.precio / gramos_por_unidad / self.rendimiento

    @property
    def kcal_g(self) -> float:
        return self.kcal / self.gramos_base

    @property
    def proteina_g(self) -> float:
        return self.proteina / self.gramos_base

    @property
    def grasa_g(self) -> float:
        return self.grasa / self.gramos_base

    @property
    def carbohidratos_g(self) -> float:
        return self.carbohidratos / self.gramos_base

    @property
    def azucares_libres_g(self) -> float:
        return self.azucares_libres / self.gramos_base

    @property
    def sodio_g(self) -> float:
        """mg de sodio por gramo."""
        return self.sodio / self.gramos_base

    @property
    def cotas_porcion(self) -> tuple[float, float]:
        return COTAS_PORCION[self.tipo_porcion]

    @property
    def grupo_nombre(self) -> str:
        return GRUPOS_MDDW.get(self.grupo_mddw, GRUPOS_MDDW[0])


# ---------------------------------------------------------------------------
# Utilidades de texto
# ---------------------------------------------------------------------------

def normalizar_texto(texto: str) -> str:
    """Minúsculas, sin tildes ni signos; útil para comparar nombres."""
    sin_tildes = unicodedata.normalize("NFKD", texto)
    sin_tildes = "".join(c for c in sin_tildes if not unicodedata.combining(c))
    sin_tildes = sin_tildes.lower().replace("ñ", "n")
    return re.sub(r"[^a-z0-9]+", " ", sin_tildes).strip()


def _variantes(palabra: str) -> set[str]:
    """Formas singular/plural posibles de una palabra en español (tomates→tomate, fréjoles→frejol)."""
    formas = {palabra}
    if len(palabra) > 3 and palabra.endswith("s"):
        formas.add(palabra[:-1])
    if len(palabra) > 4 and palabra.endswith("es"):
        formas.add(palabra[:-2])
    return formas


_SINONIMOS_NOMBRE: Final[dict[str, str]] = {
    "frijol": "frejol", "frijoles": "frejoles", "porotos": "frejoles", "poroto": "frejol",
    "banano": "banana", "guineo": "banana", "guineos": "banana", "palta": "aguacate",
    "jitomate": "tomate", "betabel": "remolacha", "betarraga": "remolacha", "arugula": "rucula",
    "tallarin": "fideo", "tallarines": "fideo", "pasta": "fideo", "fideos": "fideo",
    "palomitas": "canguil", "crispetas": "canguil",
}

_PALABRAS_VACIAS: Final[frozenset[str]] = frozenset(
    {"de", "del", "la", "el", "los", "las", "con", "en", "y", "a", "al", "un", "una"})


def _tokens(texto: str) -> list[str]:
    return [_SINONIMOS_NOMBRE.get(t, t) for t in normalizar_texto(texto).split()
            if t not in _PALABRAS_VACIAS]


def buscar_por_nombre(termino: str, alimentos: Sequence[Alimento]) -> list[Alimento]:
    """Alimentos cuyo nombre contiene todas las palabras del término (tolera plural y tildes)."""
    palabras = _tokens(termino)
    if not palabras:
        return []
    encontrados: list[Alimento] = []
    for alimento in alimentos:
        formas_nombre: set[str] = set()
        for token in _tokens(alimento.nombre):
            formas_nombre |= _variantes(token)
        if all(_variantes(p) & formas_nombre for p in palabras):
            encontrados.append(alimento)
    return encontrados


# ---------------------------------------------------------------------------
# Construcción del dataset
# ---------------------------------------------------------------------------

def _construir(fila: Sequence, id_: int, aplicar_correcciones: bool) -> Alimento:
    (nombre, categoria, precio, unidad, base, kcal, prot, grasa, carb, sodio, comp, otros) = fila
    meta = _META.get(nombre)
    if meta is None:
        grupo, tipo = _DEFECTO_POR_CATEGORIA.get(normalizar_texto(categoria), (0, "verdura"))
        meta = (grupo, 0.0, tipo, "", "Sin enriquecimiento: grupo y porción inferidos de la categoría.")
        warnings.warn(f"'{nombre}' no tiene metadatos; se infiere grupo {grupo} y porción '{tipo}'.",
                      stacklevel=3)
    grupo, azl, tipo, etiquetas, nota = meta
    alimento = Alimento(
        id=id_, nombre=nombre, categoria=categoria, precio=float(precio),
        unidad_precio=str(unidad), base=str(base), kcal=float(kcal), proteina=float(prot),
        grasa=float(grasa), carbohidratos=float(carb), sodio=float(sodio),
        compuestos=frozenset(c for c in comp if c in COMPUESTOS), otros=str(otros),
        grupo_mddw=int(grupo), azucares_libres=float(azl), tipo_porcion=tipo,
        densidad=DENSIDADES.get(nombre, 1.0), etiquetas=frozenset(etiquetas.split()), nota=nota,
    )
    if aplicar_correcciones:
        if nombre in CORRECCIONES:
            cambios, _motivo = CORRECCIONES[nombre]
            alimento = replace(alimento, **cambios)
        if nombre in RENDIMIENTOS:
            alimento = replace(alimento, rendimiento=RENDIMIENTOS[nombre][0])
    return alimento


def cargar_alimentos(aplicar_correcciones: bool = True) -> tuple[Alimento, ...]:
    """Dataset en memoria (95 alimentos). IDs 1..95 en el orden del CSV."""
    return tuple(_construir(fila, i, aplicar_correcciones) for i, fila in enumerate(_DATOS_FUENTE, start=1))


def _numero(texto: str) -> float:
    texto = (texto or "").strip().replace(",", ".")
    coincidencia = re.search(r"-?\d+(?:\.\d+)?", texto)
    return float(coincidencia.group()) if coincidencia else 0.0


def cargar_csv(ruta: Path, aplicar_correcciones: bool = True) -> tuple[Alimento, ...]:
    """Lee una versión (ampliada) de 'Datos Proyecto.csv'.

    Acepta UTF-8 (con o sin BOM) y Windows-1252, que es como Excel guarda el CSV
    en Windows en español. Las columnas se identifican por su nombre, así que
    pueden reordenarse; los productos nuevos reciben grupo y porción por categoría.
    """
    ruta = Path(ruta)
    crudo = ruta.read_bytes()
    for codificacion in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            texto = crudo.decode(codificacion)
            break
        except UnicodeDecodeError:
            continue
    else:  # pragma: no cover - latin-1 nunca falla
        raise ValueError(f"No se pudo decodificar {ruta}")

    filas = list(csv.reader(texto.splitlines()))
    if not filas:
        raise ValueError(f"{ruta} está vacío")
    encabezado = [normalizar_texto(re.sub(r"^\s*\d+\.\s*", "", h)) for h in filas[0]]

    def col(*claves: str) -> int:
        for clave in claves:
            for i, h in enumerate(encabezado):
                if h.startswith(clave):
                    return i
        raise ValueError(f"Columna no encontrada: {claves}")

    i_nom, i_cat, i_pre = col("nombre"), col("categoria"), col("precio")
    i_por, i_kcal, i_prot = col("tamano", "porcion"), col("calorias"), col("proteinas")
    i_gra, i_carb, i_na = col("grasas"), col("carbohidratos"), col("sodio")
    i_otros = col("otros")
    i_comp = {c: encabezado.index(normalizar_texto(c)) for c in COMPUESTOS
              if normalizar_texto(c) in encabezado}

    alimentos: list[Alimento] = []
    for fila in filas[1:]:
        if not fila or not fila[i_nom].strip():
            continue
        fila = fila + [""] * (len(encabezado) - len(fila))
        precio_txt = fila[i_pre]
        unidad = "L" if re.search(r"/\s*l\b", precio_txt, re.IGNORECASE) else "kg"
        base = "100 ml" if "ml" in fila[i_por].lower() else "100 g"
        compuestos = tuple(c for c, j in i_comp.items() if fila[j].strip() == "1")
        datos = (fila[i_nom].strip(), fila[i_cat].strip(), _numero(precio_txt), unidad, base,
                 _numero(fila[i_kcal]), _numero(fila[i_prot]), _numero(fila[i_gra]),
                 _numero(fila[i_carb]), _numero(fila[i_na]), compuestos, fila[i_otros].strip())
        alimentos.append(_construir(datos, len(alimentos) + 1, aplicar_correcciones))
    return tuple(alimentos)


def validar_datos(alimentos: Iterable[Alimento], tolerancia_atwater: float = 0.25) -> list[str]:
    """Revisión de calidad del dataset (no modifica nada; devuelve advertencias)."""
    avisos: list[str] = []
    for a in alimentos:
        if a.kcal > 0:
            atwater = 4 * a.proteina + 9 * a.grasa + 4 * a.carbohidratos
            desvio = (atwater - a.kcal) / a.kcal
            if abs(desvio) > tolerancia_atwater:
                avisos.append(f"[Atwater] {a.nombre}: declara {a.kcal:g} kcal, macros suman "
                              f"{atwater:.0f} kcal ({desvio:+.0%}).")
        if a.sodio > 2000 and a.tipo_porcion != "sal":
            avisos.append(f"[Sodio] {a.nombre}: {a.sodio:g} mg/100 g, valor atípico; verificar etiqueta.")
        if a.tipo_porcion not in COTAS_PORCION:
            avisos.append(f"[Porción] {a.nombre}: tipo '{a.tipo_porcion}' no definido en COTAS_PORCION.")
        if a.precio <= 0:
            avisos.append(f"[Precio] {a.nombre}: precio no válido ({a.precio}).")
        if a.nombre in CORRECCIONES:
            cambios, motivo = CORRECCIONES[a.nombre]
            if all(getattr(a, campo) == valor for campo, valor in cambios.items()):
                avisos.append(f"[Corrección aplicada] {a.nombre}: {motivo}")
        if a.rendimiento != 1.0 and a.nombre in RENDIMIENTOS:
            avisos.append(f"[Precio ajustado ÷{a.rendimiento:g}] {a.nombre}: {RENDIMIENTOS[a.nombre][1]}")
    return avisos


def indice_por_id(alimentos: Iterable[Alimento]) -> dict[int, Alimento]:
    return {a.id: a for a in alimentos}


#: Dataset por defecto, con correcciones aplicadas.
ALIMENTOS: Final[tuple[Alimento, ...]] = cargar_alimentos()


if __name__ == "__main__":  # Resumen rápido: python data_foods.py
    print(f"{len(ALIMENTOS)} alimentos cargados.")
    for grupo, nombre in GRUPOS_MDDW.items():
        miembros = [a.nombre for a in ALIMENTOS if a.grupo_mddw == grupo]
        print(f"  G{grupo:<2} {nombre} ({len(miembros)})")
    print("\nRevisión de calidad:")
    for aviso in validar_datos(ALIMENTOS):
        print("  -", aviso)
