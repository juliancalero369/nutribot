# Guía de Usuario — Miku, la asistente de Mikuy (Windows 10/11)

Miku es una asistente de consola que conversa contigo en español, recoge tus datos
básicos y calcula **el plan de alimentación diario más barato** posible con 95 alimentos y
precios locales de Ecuador, respetando límites de salud pública:

- energía ajustada a tu cuerpo y objetivo (fórmula de Mifflin-St Jeor, ±5 %);
- límites de la **OMS**: sodio < 2000 mg/día (1500 mg si tienes hipertensión), azúcares
  libres ≤ 10 % de la energía, grasa total ≤ 30 % de la energía;
- proteína mínima según tu objetivo y diversidad dietética **MDD-W de la FAO** (al menos
  5 de 10 grupos de alimentos);
- porciones realistas (sal 1-5 g, aceites 5-30 g, arroz y granos 70-100 g...).

La conversación la lleva un modelo de lenguaje al que se accede por internet (Gemini, de Google, por
defecto; también puede ser Claude, de Anthropic). Los
números **no** los inventa el modelo: los calcula un optimizador matemático (ZIMPL + SCIP) y
se imprimen tal cual en una tabla.

> El plan es orientativo y no reemplaza a un profesional de nutrición o medicina. El sistema
> no genera planes para menores de 18 años, embarazo, lactancia, enfermedad renal, trastornos
> de la conducta alimentaria ni cáncer en tratamiento.

---

## 1. Iniciar el asistente

Si el equipo ya fue preparado con la *Guía del Desarrollador*:

```powershell
cd C:\Users\TuUsuario\asistente_nutricional
.\venv\Scripts\Activate.ps1
python bot_agent.py
```

En **CMD** la activación es `venv\Scripts\activate.bat`.

Verás:

```text
============================================================================================
 Miku · Asistente nutricional de Mikuy (MILP, OMS/FAO) · modelo: gemini-flash-latest
============================================================================================
Comandos: 'salir' termina · 'reiniciar' nueva conversación · 'perfil' datos usados
          'guardar' exporta el último plan (TXT y JSON) · 'ayuda' muestra esta ayuda

Asistente: ¡Hola! Soy Miku, la asistente de Mikuy. Te ayudo a armar un plan de alimentación
diario económico y saludable con alimentos y precios de Ecuador. Para empezar, ¿cuál es tu
peso en kg y tu altura en cm?
```

### 1.1 Desde el celular u otra computadora

Miku también se usa desde el navegador. Quien administra la PC inicia el servidor con
`python servidor_web.py --tunel` y te comparte la dirección que aparece (por ejemplo
`https://palabras-al-azar.trycloudflare.com`) y la contraseña.

1. Abre la dirección en el navegador (Chrome, Safari, Edge…).
2. Escribe la contraseña y pulsa **Entrar**.
3. Conversa igual que en la consola. El plan aparece como tabla, con el costo total y las
   salvaguardas (✓ OK / ✗ No cumple).
4. **Descargar plan** guarda el reporte en un archivo de texto. **Nueva conversación** empieza de
   cero y **Salir** cierra tu sesión.

La conversación es solo tuya: cada navegador tiene la suya y se borra tras 2 horas sin uso. La
página solo funciona mientras la PC que la sirve esté encendida, y la dirección cambia cada vez
que se reinicia el servidor.

## 2. Qué datos te pedirá

| Dato | Ejemplo de respuesta | Para qué sirve |
|---|---|---|
| Peso (kg) | "68 kilos" | Gasto energético y proteína |
| Altura (cm) | "1,60 m" o "160 cm" | Gasto energético e IMC |
| Edad | "45" o "cuarenta y cinco" | Gasto energético (solo adultos) |
| Sexo | "mujer" / "hombre" | Constante de la fórmula (+5 / −161) |
| Actividad | sedentario, ligero (1-3 días/sem), moderado (3-5), activo (6-7) | Factor PAL 1.2 / 1.375 / 1.55 / 1.725 |
| Objetivo | bajar de peso, mantener, ganar músculo | Ajuste Δ: −300 a −500, 0, +300 a +500 kcal |
| Patologías | "hipertensión", "diabetes", "colesterol alto", "celíaca", "ninguna" | Endurece límites (p. ej. sodio ≤ 1500 mg) |
| Exclusiones | "vegetariana", "sin lácteos", "no como cerdo", "alergia a mariscos" | Elimina alimentos del plan |

Responde con naturalidad; puedes dar varios datos en un mismo mensaje. Si el modelo intenta
usar un valor que tú no escribiste (por ejemplo, un peso inventado), el sistema lo bloquea y te
lo vuelve a preguntar.

## 3. Ejemplo de conversación paso a paso (PowerShell)

Las frases del asistente varían según el modelo; **la tabla del plan es determinista** (siempre
la misma para los mismos datos y precios).

```text
Tú: Hola, peso 68 kilos y mido 1,60

Asistente: ¡Gracias! ¿Qué edad tienes y cuál es tu sexo (masculino o femenino)?

Tú: tengo 45 años, soy mujer

Asistente: Perfecto. ¿Cuánta actividad física haces a la semana (sedentaria, ligera,
moderada o activa) y cuál es tu objetivo: bajar de peso, mantenerte o ganar músculo?

Tú: camino 2 veces por semana y quiero bajar de peso

Asistente: Entendido, actividad ligera y objetivo de pérdida de peso. Por último, ¿tienes
alguna condición de salud (hipertensión, diabetes, colesterol alto...) o alimentos que no
comas o te den alergia?

Tú: tengo presión alta y no como cerdo ni mariscos
```

En ese momento el modelo llama a la herramienta `optimizar_dieta`, el optimizador resuelve el
modelo (menos de un segundo) y se imprime:

```text
============================================================================================
 PLAN ALIMENTARIO DE MÍNIMO COSTO (1 día)
============================================================================================
 Perfil   : femenino, 45 años, 68 kg, 160 cm | IMC 26.6 (sobrepeso)
 Actividad: ligero (PAL 1.375) | Objetivo: pérdida de peso (Δ = -400 kcal)
 Energía  : BMR 1294 kcal → GET 1779 kcal → meta E = 1379 kcal (rango 1310–1448)
--------------------------------------------------------------------------------------------
 Alimento                                     Cantidad     Costo   Grupo MDD-W
--------------------------------------------------------------------------------------------
 Harina de Trigo (Al granel)                      80 g    $0.081   G1 Cereales/raíces/plátanos
 Yuca (Funda)                                     80 g    $0.015   G1 Cereales/raíces/plátanos
 Habas (Secas)                                    80 g    $0.047   G2 Legumbres
 Arveja Blanca                                    70 g    $0.057   G2 Legumbres
 Yogur Natural                           100 g (96 ml)    $0.211   G4 Lácteos
 Pollo en Pie / Crudo                             82 g    $0.287   G5 Carnes/aves/pescado
 Huevos Medianos                                  50 g    $0.150   G6 Huevos
 Rúcula                                           30 g    $0.120   G7 Hojas verde oscuro
 Papaya                                           50 g    $0.050   G8 Frutas/verduras vit. A
 Coliflor                                         30 g    $0.015   G9 Otras verduras
 Pepinillo                                        30 g    $0.006   G9 Otras verduras
 Piña                                             50 g    $0.050   G10 Otras frutas
 Sandía                                           50 g    $0.030   G10 Otras frutas
 Mermelada de Fresa                               10 g    $0.045   — (no cuenta)
 Aceite de Oliva (Extra Virgen)           5.0 g (5 ml)    $0.066   — (no cuenta)
 Sal de Mesa (Crisal)                            1.0 g    $0.001   — (no cuenta)
--------------------------------------------------------------------------------------------
 COSTO DIARIO TOTAL: $1.23  (7.7 % del SBU diario de $16.07) | 16 alimentos | 0.08 s
--------------------------------------------------------------------------------------------
 DESGLOSE NUTRICIONAL Y SALVAGUARDAS
   Criterio                             Valor   Límite                    Estado
   Energía                          1421 kcal   1310-1448 kcal            [OK]
   Proteína                            81.6 g   ≥ 81.6 g                  [OK]
   Grasa total (mín.)                18.6 % E   ≥ 15% E                   [OK]
   Grasa total (OMS)                 18.6 % E   ≤ 30% E                   [OK]
   Azúcares libres (OMS)              1.4 % E   ≤ 10% E                   [OK]
   Sodio (OMS)                         617 mg   ≤ 1500 mg                 [OK]
   Diversidad MDD-W                  9 grupos   ≥ 5 de 10 grupos          [OK]
   Exclusiones respetadas         0 alimentos   0 alimentos excluidos     [OK]
   Porciones dentro de cotas      0 alimentos   0 fuera de rango          [OK]
   Macros: proteína 82 g (23 % E) · grasa 29 g (19 % E) · carbohidratos 211 g (59 % E)
 Diversidad MDD-W: 9/10 grupos → Cereales/raíces/plátanos, Legumbres, Lácteos,
   Carnes/aves/pescado, Huevos, Hojas verde oscuro, Frutas/verduras vit. A, Otras verduras,
   Otras frutas
 Compuestos funcionales: 20/21 cubiertos (sin cubrir: Omega-3)
 Excluidos (6): Atún en Aceite (Van Camp's), Cerdo en Pie / Faenamiento, Chuleta de Cerdo,
   Salchicha de Pollo/Cerdo, Sardina (Tinapa Real), Tocino (Bacon)
 Reglas aplicadas:
   • E = PAL·BMR + Δ = 1.375×1294 -400 → 1379 kcal (±5%)
   • Hipertensión: sodio ≤ 1500 mg/día
   • OMS: sodio ≤ 1500 mg, azúcares libres ≤ 10% E, grasa total ≤ 30% E
   • Proteína ≥ 81.6 g (1.2 g/kg), grasa ≥ 15% E
 Modelo ZIMPL: C:\Users\TuUsuario\asistente_nutricional\corridas\20261017_191452_257584\modelo.zpl
============================================================================================
 Plan orientativo: no reemplaza la consulta con un profesional de nutrición o medicina.

Asistente: Tu plan cuesta $1.23 al día (7.7 % del salario básico diario) y aporta 1421 kcal,
dentro de tu meta para bajar de peso. La proteína viene sobre todo de habas, arveja, pollo y
huevo, y el sodio queda en 617 mg, muy por debajo de tu límite de 1500 mg por la presión alta.
Consejo: cocina las menestras sin cubitos ni sal extra; el gramo de sal del plan es para todo
el día.

Tú: ¿y si además fuera sin lácteos?
```

El asistente vuelve a llamar a la herramienta con todos tus datos más la nueva exclusión y te
muestra un plan nuevo. También puedes pedir que incluya algo ("quiero que aparezcan huevos").

## 4. Cómo interpretar el reporte

**Encabezado**

- **BMR** (metabolismo basal): energía que gasta tu cuerpo en reposo,
  `BMR = 10·peso + 6.25·altura − 5·edad + s` (s = +5 hombres, −161 mujeres).
- **GET** (gasto energético total) = PAL × BMR.
- **Meta E** = GET + Δ. El plan debe quedar dentro del **rango ±5 %**. Como el optimizador busca
  el menor costo, la energía suele quedar cerca del límite inferior del rango.
- Por seguridad, la meta nunca baja de 1200 kcal (mujeres) o 1500 kcal (hombres), y si tu IMC
  indica bajo peso no se aplica déficit.

**Tabla de alimentos**

- *Cantidad*: gramos por día (en líquidos se muestra también el equivalente en ml). Son
  cantidades del producto como se compra, salvo los indicados como cocidos (p. ej. quinua
  cocida, acelga cocida).
- *Costo*: lo que cuesta esa cantidad con el precio local.
- *Grupo MDD-W*: grupo de la FAO al que cuenta el alimento. "No cuenta" son aceites, azúcares,
  condimentos, dulces y snacks, que no suman diversidad.

**Costo diario total**: suma de la columna de costos; entre paréntesis, qué porcentaje es del
Salario Básico Unificado diario (SBU 2026 = $482/mes → $16.07/día).

**Desglose nutricional y salvaguardas**: cada fila se recalcula a partir de las cantidades del
plan (es una verificación independiente del optimizador).

| Criterio | Qué significa |
|---|---|
| Energía | kcal del plan frente al rango de tu meta |
| Proteína | gramos de proteína frente al mínimo (0.83 g/kg mantener, 1.2 bajar, 1.6 ganar; ≥ 1.0 g/kg desde los 65 años) |
| Grasa total (mín./OMS) | % de la energía que viene de grasas: entre 15 % y 30 % |
| Azúcares libres (OMS) | azúcar de mesa, mermeladas, dulces, panes y cereales azucarados; ≤ 10 % (≤ 5 % con diabetes). El azúcar natural de la fruta entera y de la leche no cuenta |
| Sodio (OMS) | mg de sodio de todo el día, incluida la sal; < 2000 mg (1500 mg con hipertensión) |
| Diversidad MDD-W | grupos con al menos 15 g en el día; se exigen 5 de 10 |
| Exclusiones / porciones | confirma que no aparece nada excluido y que cada porción está en su rango |

`[OK]` significa que se cumple; `[NO CUMPLE]` no debería aparecer en un plan óptimo (si aparece,
avisa al responsable técnico).

**Compuestos funcionales**: el modelo intenta incluir al menos un alimento fuente de cada uno de
21 compuestos de tu base (hierro, calcio, potasio, yodo, omega-3, fibra...). Si uno no se puede
cubrir (p. ej. omega-3 sin pescado), aparece en "sin cubrir". Es una marca de presencia, no una
cantidad: no garantiza cubrir el requerimiento diario de ese nutriente.

**Reglas aplicadas y avisos (!)**: explican qué límites se usaron y cualquier ajuste automático
(conversión de unidades, piso calórico, patología no reconocida, exclusión sin coincidencias).

## 5. Si no hay plan posible

Con muchas exclusiones puede no existir una dieta que cumpla todo. El reporte lo indica y nombra
las restricciones en conflicto, por ejemplo: *"diversidad MDD-W (faltan 1 grupos)"* o *"proteína
mínima (faltan 12 g)"*. Flexibiliza alguna exclusión y vuelve a intentarlo.

## 6. Comandos del chat

| Comando | Acción |
|---|---|
| `perfil` | muestra los datos que se usaron en el último plan |
| `guardar` | guarda el último plan en `planes\plan_FECHA.txt` y `.json` |
| `reiniciar` | borra la conversación y empieza de nuevo |
| `ayuda` | muestra los comandos |
| `salir` | termina el programa |

## 7. Preguntas frecuentes

**¿Por qué aparecen tantas legumbres y harinas?** Son las fuentes de energía y proteína más
baratas de la canasta. El sistema limita las legumbres secas a 150 g/día y las harinas a
100 g/día para que el plan sea razonable.

**¿Por qué hay mermelada o pepinillo en cantidades pequeñas?** Son la forma más barata de cubrir
un compuesto funcional (pectina, magnesio). Puedes excluirlos y el modelo buscará otra fuente.

**¿El plan cambia si cambian los precios?** Sí: es un plan de mínimo costo con los precios de la
base de datos. Con precios nuevos se obtiene el plan óptimo actualizado.

**¿Por qué dice "Pollo en Pie"?** Es el nombre del producto en la base. Su precio por kg vivo se
corrige automáticamente por el rendimiento comestible para que el costo sea realista.
