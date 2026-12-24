"""Plan de riesgo de un gcode de Snapmaker Orca para la U1: qué capas mirar y cuándo (sin impresora).

Capas 1–6, la capa donde se prende el ventilador, capas con puentes > 30 mm y el primer uso de cada cabezal,
con el tiempo esperado de cada capa (de los M73 de Orca).

Uso: python risk_plan.py <archivo.gcode>
"""
import math
import re
import sys
from pathlib import Path


def plan(gcode):
    """Capas de riesgo y tiempos esperados por capa a partir del gcode de Orca."""
    capa, z, tipo, tool = 0, 0.0, None, None
    x = y = 0.0
    capas = {}            # n → {z, restante_min, puente_max, tools, fan}
    fan_on = None
    tools_vistos = []
    with open(gcode, encoding="utf-8", errors="ignore") as f:
        for l in f:
            if l.startswith(";LAYER_CHANGE"):
                capa += 1
                capas[capa] = {"z": None, "restante": None, "puente_max": 0.0, "tools": set(), "fan": 0}
                continue
            if l.startswith("; CONFIG_BLOCK_START") or l.startswith("; EXECUTABLE_BLOCK_END"):
                break
            c = capas.get(capa)
            if l.startswith(";Z:") and c is not None:
                c["z"] = float(l[3:])
            elif l.startswith(";TYPE:"):
                tipo = l[6:].strip()
            elif l.startswith("M73 ") and c is not None and c["restante"] is None:
                m = re.search(r"R(\d+)", l)
                if m:
                    c["restante"] = int(m.group(1))
            elif (m := re.match(r"^T(\d)\s*$", l)):
                tool = int(m.group(1))
                if c is not None:
                    c["tools"].add(tool)
                if tool not in tools_vistos:
                    tools_vistos.append(tool)
            elif l.startswith("M106") and c is not None:
                m = re.search(r"S(\d+)", l)
                if m and int(m.group(1)) > 0 and " P" not in l:
                    c["fan"] = max(c["fan"], int(m.group(1)))
                    if fan_on is None:
                        fan_on = capa
            elif l.startswith(("G1 ", "G0 ")):
                mx, my = re.search(r"X([-\d.]+)", l), re.search(r"Y([-\d.]+)", l)
                nx = float(mx.group(1)) if mx else x
                ny = float(my.group(1)) if my else y
                if c is not None and tipo and "Bridge" in tipo and re.search(r"E[\d.]", l):
                    c["puente_max"] = max(c["puente_max"], math.hypot(nx - x, ny - y))
                x, y = nx, ny
    n = capa
    # tiempo esperado por capa (min): diferencia de los "restante" de Orca
    rest = [capas[i]["restante"] for i in range(1, n + 1)]
    for i in range(1, n + 1):
        a, b = capas[i]["restante"], capas[i + 1]["restante"] if i + 1 <= n else 0
        capas[i]["esperado_min"] = max(0.2, (a - b)) if a is not None and b is not None else None
    riesgo = {}
    for i in range(1, min(n, 6) + 1):
        riesgo[i] = "primeras capas: adherencia, bollos, despegue"
    if fan_on:
        for i in (fan_on, fan_on + 1, fan_on + 3):
            if i <= n:
                riesgo.setdefault(i, f"se prende el ventilador (capa {fan_on}): bordes que se levantan")
    for i, c in capas.items():
        if c["puente_max"] > 30:
            riesgo[i] = f"puente de {c['puente_max']:.0f} mm a Z {c['z']}"
            if i + 1 <= n:
                riesgo.setdefault(i + 1, "capa sobre el puente")
    vistos = set()
    for i, c in capas.items():
        nuevos = c["tools"] - vistos
        if nuevos and i > 1 and len(vistos) > 0:
            riesgo.setdefault(i, f"primer uso de T{sorted(nuevos)} (cambio de cabezal)")
        vistos |= c["tools"]
    return {"capas": n, "riesgo": dict(sorted(riesgo.items())), "fan_on": fan_on,
            "esperado": {i: capas[i]["esperado_min"] for i in capas}, "z": {i: capas[i]["z"] for i in capas},
            "tools": tools_vistos, "estimado_total_min": rest[0] if rest and rest[0] is not None else None}


def cmd_plan(gcode):
    p = plan(gcode)
    print(f"{Path(gcode).name}: {p['capas']} capas, ~{p['estimado_total_min']} min, cabezales {p['tools']}, "
          f"ventilador desde la capa {p['fan_on']}")
    for c, motivo in p["riesgo"].items():
        esp = p["esperado"].get(c)
        print(f"  capa {c:4d}  Z {p['z'].get(c)}  ~{esp if esp is not None else '?'} min  {motivo}")
    return p


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    cmd_plan(sys.argv[1])
