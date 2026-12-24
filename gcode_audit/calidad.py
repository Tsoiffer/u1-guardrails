"""Auditoría y corrección de configuración para la Snapmaker U1 (lo aprendido en impresiones reales).

Uso: python tools/calidad.py <comando> <archivo> [opciones]
  auditar <proyecto.3mf | archivo.gcode>      lista problemas (impresora, cooldown, soporte, superficies,
                                              costura, retracción, levantamiento de piezas grandes,
                                              ajustes por objeto). No modifica nada.
  corregir <proyecto.3mf> [-o salida.3mf]     genera "<nombre> (U1 calidad).3mf" con las correcciones
           [--paredes] [--ironing] [--silk 0,1]   seguras aplicadas (proyecto y ajustes por objeto).
                                              --paredes: 3 paredes · --ironing: planchado de caras superiores
                                              --silk: índices de filamento (0-based) que son silk → retracción 0.8

Nunca pisa el original. Después: `python tools/tresmf.py validar <salida> --orca`, abrir en Orca, revisar,
slicear y `python tools/calidad.py auditar <gcode>` antes de mandar a imprimir.
"""
import argparse
import json
import math
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

SETTINGS = "Metadata/model_settings.config"
PROJECT = "Metadata/project_settings.config"
DECORATIVOS = {"hilbertcurve", "archimedeanchords", "octagramspiral"}
MIN_EXTRUDE = 170
ESPERA_OBJETIVO = 180  # °C del cabezal en espera (prevención de goteo)
PIEZA_GRANDE = 100  # Ø equivalente (mm) del área APOYADA en la cama: desde ≈79 cm² el borde contrae y se levanta
#                     (base del Piston Cup, Ø145). Se mide el apoyo real, no la planta: la biella acostada ocupa
#                     100 cm² en planta pero apoya 3,5 cm².
CAMA = {"Textured PEI Plate": "textured_plate_temp", "High Temp Plate": "hot_plate_temp",
        "Cool Plate": "cool_plate_temp", "Engineering Plate": "eng_plate_temp", "Cool Steel Plate": "cool_plate_temp"}


def num(v, default=0.0):
    try:
        return float(str(v).rstrip("%"))
    except (TypeError, ValueError):
        return default


def lista(v):
    return v if isinstance(v, list) else [v]


class Hallazgo:
    def __init__(self, nivel, clave, msg, arreglo=None):
        self.nivel, self.clave, self.msg, self.arreglo = nivel, clave, msg, arreglo  # arreglo: (clave, valor)

    def __str__(self):
        icono = {"ERROR": "✖", "AVISO": "⚠", "INFO": "·"}[self.nivel]
        fix = f"  → {self.arreglo[0]} = {self.arreglo[1]}" if self.arreglo else ""
        return f"{icono} {self.nivel:5} {self.clave}: {self.msg}{fix}"


def reglas_warping(cfg, grandes):
    """Piezas grandes apoyadas en la cama (grandes = {índice de filamento 0-based: Ø equivalente del apoyo en mm}): se levantan si se
    enfrían rápido. Caso: base del Piston Cup Ø145, cancelada en la capa 4 (2026-10-02)."""
    h = []
    k_cama = CAMA.get(str(cfg.get("curr_bed_type", "")).strip('"'), "textured_plate_temp")
    for i, lado in sorted(grandes.items()):
        def v(k, d):
            l = lista(cfg.get(k, [d]))
            return l[i] if i < len(l) and l[i] not in ("nil", "") else d
        pre = f"filamento {i + 1} (pieza grande o larga, {lado:.0f} mm)"
        if num(v("close_fan_the_first_x_layers", "1")) < 4:
            h.append(Hallazgo("AVISO", f"close_fan_the_first_x_layers[{i}]", f"{pre}: ventilador desde la capa "
                              f"{num(v('close_fan_the_first_x_layers', '1')) + 1:.0f}: el borde se enfría y se levanta",
                              (f"close_fan_the_first_x_layers[{i}]", "4")))
        if num(v("full_fan_speed_layer", "0")) < 8:   # 0 → 100 % de golpe en la capa 4–5 (targhetta, 2026-10-11)
            h.append(Hallazgo("AVISO", f"full_fan_speed_layer[{i}]", f"{pre}: el ventilador salta de 0 al máximo sin rampa",
                              (f"full_fan_speed_layer[{i}]", "12")))
        for k, tope in (("fan_min_speed", 40), ("fan_max_speed", 60)):
            if num(v(k, "100")) > tope:
                h.append(Hallazgo("AVISO", f"{k}[{i}]", f"{pre}: ventilador de capa al {v(k, '100')} %",
                                  (f"{k}[{i}]", str(tope))))
        if num(v("additional_cooling_fan_speed", "0")) > 0:
            h.append(Hallazgo("AVISO", f"additional_cooling_fan_speed[{i}]",
                              f"{pre}: ventilador auxiliar al {v('additional_cooling_fan_speed', '0')} % sopla toda la cama",
                              (f"additional_cooling_fan_speed[{i}]", "0")))
        ini, resto = num(v(k_cama + "_initial_layer", "65")), num(v(k_cama, "65"))
        if resto < ini:
            h.append(Hallazgo("AVISO", f"{k_cama}[{i}]", f"{pre}: la cama baja de {ini:.0f} a {resto:.0f} °C después "
                              "de la primera capa", (f"{k_cama}[{i}]", f"{ini:.0f}")))
    lh = num(cfg.get("layer_height"), 0.2)
    if grandes and lh < 0.12:
        h.append(Hallazgo("AVISO", "layer_height",
                          f"capas de {lh:g} mm con una pieza que apoya ≈Ø{max(grandes.values()):.0f} mm: las primeras capas son relleno "
                          "macizo finísimo y el pico raspa y arrastra (la base del Piston Cup falló dos veces en la capa 4, "
                          "más con silk). Imprimir la pieza grande sola a 0,16–0,20 o con altura de capa variable",
                          ("layer_height", "0.16")))
    if grandes:
        bt, bw = str(cfg.get("brim_type", "auto_brim")), num(cfg.get("brim_width"), 5)
        if bt in ("auto_brim", "no_brim", "brim_ears") or bw < 8:
            h.append(Hallazgo("AVISO", "brim_type", f"brim {bt} de {bw:g} mm en una pieza grande: anillo completo de 8–10 mm",
                              ("brim_type", "outer_only")))
            if bw < 8:
                h.append(Hallazgo("AVISO", "brim_width", f"brim de {bw:g} mm", ("brim_width", "8")))
    return h


def reglas(cfg, silk=(), paredes=False, ironing=False, grandes=None):
    """cfg: dict de ajustes (de project_settings.config o del pie del gcode). Devuelve hallazgos.
    grandes: {filamento 0-based: Ø equivalente del apoyo en mm} de las piezas grandes (activa las reglas de levantamiento)."""
    h = reglas_warping(cfg, grandes or {})
    # balsa: es una lámina fina de toda la huella; si el ventilador salta de 0 a casi 100 % se levanta por los bordes
    # (targhetta FIDEL, 2026-10-10: balsa pegada en la capa 1, levantada atrás en la 4–6 al prender el ventilador al 100 %)
    if num(cfg.get("raft_layers"), 0) > 0:
        for i, (fmin, rampa) in enumerate(zip(lista(cfg.get("fan_min_speed", ["100"])),
                                              lista(cfg.get("full_fan_speed_layer", ["0"])))):
            if fmin not in ("nil", "") and num(fmin) >= 80 and num(rampa, 0) == 0:
                h.append(Hallazgo("AVISO", f"full_fan_speed_layer[{i}]",
                                  f"balsa de {num(cfg.get('raft_layers')):.0f} capas con el ventilador pasando de 0 a "
                                  f"{fmin} % de golpe: la balsa se levanta por los bordes. Rampa hasta la capa 12 "
                                  "(y 40–60 %)", (f"full_fan_speed_layer[{i}]", "12")))
    lh = num(cfg.get("layer_height"), 0.2)
    # impresora
    imp = str(cfg.get("printer_settings_id", "")) + " " + str(cfg.get("printer_model", ""))
    if "U1" not in imp:
        h.append(Hallazgo("ERROR", "printer_settings_id",
                          f"el perfil es para otra impresora ({imp.strip() or '?'}). En Orca: cambiar la impresora a "
                          "'Snapmaker U1 (0.4 nozzle)' y reasignar filamentos/proceso (no se corrige solo: cambia "
                          "el gcode de arranque, la cama y las velocidades)"))
    noz = lista(cfg.get("nozzle_diameter", ["0.4"]))
    if noz and any(num(n) != 0.4 for n in noz if n not in ("nil", "")):
        h.append(Hallazgo("AVISO", "nozzle_diameter", f"boquillas {noz}: la U1 tiene 0.4 en los 4 cabezales"))
    # trampa del cooldown
    temps = [num(t) for t in lista(cfg.get("nozzle_temperature", ["220"])) if t not in ("nil", "")]
    delta = num(cfg.get("standby_temperature_delta"), 0)
    if str(cfg.get("ooze_prevention", "0")) == "1" and temps and min(temps) + delta < MIN_EXTRUDE + 5:
        nuevo = int(ESPERA_OBJETIVO - min(temps))
        h.append(Hallazgo("ERROR", "standby_temperature_delta",
                          f"el cabezal en espera baja a {min(temps) + delta:.0f} °C (< {MIN_EXTRUDE}): riesgo de "
                          "'extruderN below minimum temp' y cancelación (Proceso → Multimaterial → Ooze prevention)",
                          ("standby_temperature_delta", str(nuevo))))
    # "No sparse layers": la torre solo crece en las capas con cambio de cabezal y el nuevo cabezal baja a la altura de la
    # torre, no de la pieza (foro U1 44225, 2026-11-12: cabezal pegado a la cama junto a la pieza, choque; reproducido en
    # el gcode con Snapmaker Orca 2.4.1: torre en Z0.2 con la pieza ya en Z37.85). Marcada beta/muy experimental.
    if str(cfg.get("wipe_tower_no_sparse_layers", "0")) == "1" and str(cfg.get("enable_prime_tower", "1")) == "1":
        h.append(Hallazgo("ERROR", "wipe_tower_no_sparse_layers",
                          "'No sparse layers' de la torre activado (beta): la torre queda muy por debajo de la pieza y el "
                          "cabezal nuevo baja a la altura de la torre (choque). Desactivarlo",
                          ("wipe_tower_no_sparse_layers", "0")))
    # soporte
    con_soporte = str(cfg.get("enable_support", "1")) == "1"  # sin soporte en ningún lado, sus reglas no aplican
    for k in ("support_top_z_distance", "support_bottom_z_distance") if con_soporte else ():
        v = num(cfg.get(k), 0.2)
        objetivo = max(0.16, round(2 * lh, 2))
        if v < objetivo - 1e-6:
            h.append(Hallazgo("AVISO", k, f"{v} mm (≈{v / lh:.0f} capa/s de {lh}): el soporte se suelda y deja la "
                                          "cara áspera con fibras", (k, f"{objetivo:g}")))
    if str(cfg.get("enable_support", "0")) == "1" and str(cfg.get("support_on_build_plate_only", "0")) == "0":
        h.append(Hallazgo("INFO", "support_on_build_plate_only",
                          "el soporte puede apoyarse sobre la pieza y marcarla: en piezas a la vista, solo desde la cama"))
    if con_soporte and num(cfg.get("support_interface_top_layers"), 3) < 3:
        h.append(Hallazgo("AVISO", "support_interface_top_layers", "menos de 3 capas de interfaz",
                          ("support_interface_top_layers", "3")))
    if str(cfg.get("support_interface_filament", "0")) in ("0", "") and str(cfg.get("enable_support", "0")) == "1":
        h.append(Hallazgo("INFO", "support_interface_filament",
                          "interfaz con el mismo material. En la U1 conviene PETG sobre PLA desde un cabezal libre "
                          "(Soporte → Filamento de interfaz)"))
    # superficies
    tsp = str(cfg.get("top_surface_pattern", ""))
    if tsp in DECORATIVOS:
        h.append(Hallazgo("AVISO", "top_surface_pattern", f"{tsp}: superficie superior granulada/mate, peor en silk",
                          ("top_surface_pattern", "monotonicline")))
    if str(cfg.get("only_one_wall_top", "0")) == "1":
        h.append(Hallazgo("AVISO", "only_one_wall_top", "una sola pared en capas superiores: crestas rugosas",
                          ("only_one_wall_top", "0")))
    if num(cfg.get("wall_loops"), 3) < 3:
        h.append(Hallazgo("AVISO" if paredes else "INFO", "wall_loops", f"{cfg.get('wall_loops')} paredes (sugerido 3)",
                          ("wall_loops", "3") if paredes else None))
    if str(cfg.get("ironing_type", "no ironing")) == "no ironing":
        h.append(Hallazgo("AVISO" if ironing else "INFO", "ironing_type",
                          "sin planchado: considerar 'top' para caras planas a la vista (suma tiempo)",
                          ("ironing_type", "top") if ironing else None))
    # detalle fino (lección 2026-10-10, chapas v3): classic llena letras y trazos con gap infill suelto
    if str(cfg.get("wall_generator", "classic")) == "classic":
        h.append(Hallazgo("AVISO", "wall_generator", "classic: texto, números y trazos finos salen con gap infill "
                          "(trocitos que no pegan, bordes ásperos). Arachne los hace paredes continuas",
                          ("wall_generator", "arachne")))
    if num(cfg.get("initial_layer_line_width"), 0.5) > 0.45:
        h.append(Hallazgo("AVISO", "initial_layer_line_width", f"{cfg.get('initial_layer_line_width')} mm en la 1ª capa: "
                          "empasta el texto incrustado en la cara de abajo", ("initial_layer_line_width", "0.42")))
    # costura
    if str(cfg.get("seam_slope_type", "none")) == "none":
        h.append(Hallazgo("AVISO", "seam_slope_type", f"sin scarf seam (costura {cfg.get('seam_position')}): línea o "
                                                      "ranura visible en superficies curvas/inclinadas",
                          ("seam_slope_type", "external")))
    if num(cfg.get("seam_gap"), 0) > 5:
        h.append(Hallazgo("AVISO", "seam_gap", f"{cfg.get('seam_gap')}: deja un corte en cada cierre", ("seam_gap", "5%")))
    # scarf en todos los perímetros: en paredes estriadas o con rosca (tapa vertedor, yerbero de la matera, 2026-10-22)
    # cruza cada estría a la misma altura y deja una columna de puntitos. Condicional = scarf solo en perímetros lisos;
    # en los que tienen rincones la costura va al rincón (con seam_position nearest, al fondo de la estría)
    if str(cfg.get("seam_slope_type", "none")) != "none" and str(cfg.get("seam_slope_conditional", "0")) == "0":
        h.append(Hallazgo("AVISO", "seam_slope_conditional", "scarf seam en todos los perímetros: en paredes estriadas "
                          "o roscas la costura cruza cada estría (columna de puntitos visible)",
                          ("seam_slope_conditional", "1")))
    # colores mezclados (Full Spectrum): con capas gruesas se ven las franjas (guía §6, tools/mezclas.py)
    if str(cfg.get("mixed_filament_definitions", "")).strip('"') and num(cfg.get("layer_height"), 0.2) > 0.12:
        h.append(Hallazgo("AVISO", "layer_height", f"mezclas de color con capa de {cfg.get('layer_height')} mm: "
                          "la pila de colores supera 0,2 mm y se ven franjas a 60 cm", ("layer_height", "0.08")))
    # retracción / silk
    ret_fil = lista(cfg.get("filament_retraction_length", []))
    ret_imp = lista(cfg.get("retraction_length", ["0.8"]))
    nombres = [str(n).strip('"') for n in lista(cfg.get("filament_settings_id", []))]
    for i, nombre in enumerate(nombres):
        r = ret_fil[i] if i < len(ret_fil) and ret_fil[i] not in ("nil", "") else (ret_imp[i] if i < len(ret_imp) else ret_imp[0])
        es_silk = i in silk or "silk" in str(nombre).lower()
        if num(r) < 0.8 and es_silk:
            h.append(Hallazgo("AVISO", f"filament_retraction_length[{i}]",
                              f"{nombre}: retracción {r} mm en silk → hilos y pelitos", (f"filament_retraction_length[{i}]", "0.8")))
        elif num(r) < 0.6:
            h.append(Hallazgo("INFO", f"filament_retraction_length[{i}]",
                              f"{nombre}: retracción {r} mm (si es silk, subir a 0.8 con --silk {i})"))
    return h


def ajustes_por_objeto(texto_settings):
    """[(oid, nombre, {clave: valor})] de las <metadata> de cada objeto y parte (pisan al proyecto)."""
    res = []
    for oid, cuerpo in re.findall(r'<object id="(\d+)">(.*?)</object>', texto_settings, re.S):
        meta = dict(re.findall(r'<metadata key="([^"]+)" value="([^"]*)"', cuerpo))
        nombre = re.search(r'key="name" value="([^"]*)"', cuerpo)
        meta = {k: v for k, v in meta.items() if k not in ("name", "extruder", "source_file", "source_object_id",
                                                            "source_volume_id", "source_offset_x", "source_offset_y",
                                                            "source_offset_z", "matrix", "mesh_stat", "subtype")}
        if meta:
            res.append((oid, nombre.group(1) if nombre else "?", meta))
    return res


def diametro(area):
    return 2 * math.sqrt(max(area, 0) / math.pi)


def grandes_3mf(pr, cfg=None):
    """{filamento 0-based: Ø equivalente en mm} de los objetos cuya cara APOYADA en la cama (triángulos en Z mínima
    mirando hacia abajo) equivale a un disco ≥ PIEZA_GRANDE. Con cfg, además toma el brim y la altura de capa de esas
    piezas de sus ajustes propios (si todas lo definen, pisan al global)."""
    import numpy as np
    ext = {oid: int(f) for oid, f in re.findall(r'<object id="(\d+)">\s*(?:<metadata[^>]*>\s*)*?<metadata key="extruder" '
                                                r'value="(\d+)"', pr.texto(SETTINGS))}
    res, oids = {}, []
    for oid in pr.items():
        try:
            partes = pr.malla_cama(oid)
        except Exception:
            continue
        zmin = min(float(v[:, 2].min()) for v, _, _ in partes)
        apoyo = 0.0
        for v, t, _ in partes:
            a, b, c = v[t[:, 0]], v[t[:, 1]], v[t[:, 2]]
            n = np.cross(b - a, c - a)
            area = np.linalg.norm(n, axis=1) / 2
            abajo = (n[:, 2] < -0.99 * np.maximum(np.linalg.norm(n, axis=1), 1e-12)) &                     (np.maximum(np.maximum(a[:, 2], b[:, 2]), c[:, 2]) < zmin + 0.05)
            apoyo += float(area[abajo].sum())
        d = diametro(apoyo)
        if d >= PIEZA_GRANDE:
            i = ext.get(oid, 1) - 1
            res[i] = max(res.get(i, 0), d)
            oids.append(oid)
    if cfg is not None and oids:
        meta = {oid: m for oid, _, m in ajustes_por_objeto(pr.texto(SETTINGS))}
        for k in ("brim_type", "brim_width", "layer_height"):
            vals = [meta.get(o, {}).get(k) for o in oids]
            if all(vals):
                cfg[k] = (min(vals, key=lambda x: num(x, 0)) if k == "brim_width"
                          else max(vals, key=lambda x: num(x, 0)) if k == "layer_height" else vals[0])
    return res


def silk_de(cfg):
    """Filamentos (1-based) cuyo perfil es silk."""
    ids = [x.strip('"') for v in lista(cfg.get("filament_settings_id", [])) for x in str(v).split(";")]
    return [i + 1 for i, n in enumerate(ids) if "silk" in n.lower()]


def largas(objs):
    """{filamento 0-based: largo} de piezas con poca área pero huella larga (aros, marcos): levantan puntas igual
    (aro de la tapa de la matera, 213 × 116 mm con 3000 mm² de apoyo, 2026-10-17)."""
    import geometria as geo
    res = {}
    for o in objs.values():
        if o["largo"] >= geo.PIEZA_LARGA and o["apoyo_d"] < geo.PIEZA_GRANDE and o["cabezales_cama"]:
            i = o["cabezales_cama"][0] - 1
            res[i] = max(res.get(i, 0), o["largo"])
    return res


FUNCIONAL = ("vite", "tornillo", "perno", "bulon", "bulón", "pin", "eje", "clavija", "espiga", "tarugo", "bisagra",
             "screw", "bolt", "shaft", "dowel", "hinge")


def reglas_funcionales(cfg, objs):
    """Pieza funcional esbelta (tornillo, perno, eje, clavija) parada: las capas quedan perpendiculares al eje y la
    unión entre capas es lo más débil (CNC Kitchen: parada aguanta ~50 % de lo que aguanta acostada, 31 vs 63 MPa en PLA;
    a 45° recupera +27 %). Caso: tornillos del Piston Cup quebrados, 2026-10-18."""
    h = []
    paredes = int(num(cfg.get("wall_loops"), 2))
    relleno = num(str(cfg.get("sparse_infill_density", "15%")).rstrip("%"), 15)
    silk = set(silk_de(cfg))
    for nombre, o in objs.items():
        if o["esbeltez"] < 2.5 or not any(k in nombre.lower() for k in FUNCIONAL):
            continue
        causas = []
        if paredes <= 3:
            causas.append(f"{paredes} paredes")
        if relleno < 40:
            causas.append(f"relleno {relleno:g} %")
        if silk & {c for c in o["cabezales"]}:
            causas.append("silk (peor adhesión entre capas)")
        if causas:
            h.append(Hallazgo("AVISO", f"geometría [{nombre}]",
                              f"pieza funcional esbelta (×{o['esbeltez']:.1f}) parada con {', '.join(causas)}: se quiebra entre capas. "
                              "Acostarla (o a 45°), 4–6 paredes, relleno ≥ 40 %, PLA+ o PETG, no silk"))
    return h


def reglas_geometria(cfg, objs):
    """Lo que sale de la forma de cada objeto (tools/geometria.py): capas contra capas sólidas (la CLI no slicea),
    planchado inútil en placas finas boca abajo, puentes largos, piezas que se voltean y brims que se juntan."""
    import geometria as geo
    h = []
    if not objs:
        return h
    lh = num(cfg.get("layer_height"), 0.2)
    top, bot = int(num(cfg.get("top_shell_layers"), 5)), int(num(cfg.get("bottom_shell_layers"), 3))
    brim = 0 if str(cfg.get("brim_type")) == "no_brim" else num(cfg.get("brim_width"), 5)
    soporte = str(cfg.get("enable_support", "0")) == "1"
    for nivel, quien, msg in geo.hallazgos(objs, lh, brim, (top, bot), soporte, silk_de(cfg)):
        if "capas sólidas" in msg or "puede levantar puntas" in msg or "placa fina" in msg:
            continue   # estas tres van abajo con su arreglo (o por las reglas de levantamiento)
        h.append(Hallazgo(nivel, f"geometría [{quien}]", msg))
    capas = min(o["capas"] for o in objs.values())
    if capas < top + bot:   # la lámina CASLA (3 capas) cortó la CLI dos veces: capas sólidas y de penetración de color
        t = 1 if capas <= 4 else max(1, capas // 2 - 1)
        b = max(1, min(bot, capas - t))
        msg = f"la pieza más baja tiene {capas} capas y el proceso pide {top} + {bot} sólidas: la CLI de Orca no slicea"
        for k, v in (("top_shell_layers", t), ("bottom_shell_layers", b),
                     ("top_color_penetration_layers", t), ("bottom_color_penetration_layers", b)):
            if num(cfg.get(k), 99) > v:
                h.append(Hallazgo("ERROR", k, msg, (k, str(v))))
    # torre de purga encima de una pieza (la plantilla trae la posición de otro proyecto; Orca no siempre avisa)
    usados = {f for o in objs.values() for f in o["cabezales"]}
    if len(usados) > 1 and str(cfg.get("enable_prime_tower", "1")) == "1":
        tx = num(lista(cfg.get("wipe_tower_x", ["0"]))[0])
        ty = num(lista(cfg.get("wipe_tower_y", ["0"]))[0])
        tw = num(cfg.get("prime_tower_width"), 30) + 2 * num(cfg.get("prime_tower_brim_width"), 5)
        td = 60.0   # profundidad de la torre con su brim: depende de la purga; 60 cubre lo que vimos en la U1
        margen = brim + 2
        pisadas = [n for n, o in objs.items()
                   if not (tx + tw + margen <= o["hx0"] or tx >= o["hx1"] + margen or ty + td + margen <= o["hy0"] or ty >= o["hy1"] + margen)]
        if pisadas:
            import boceto
            caja = (min(o["hx0"] for o in objs.values()), min(o["hy0"] for o in objs.values()),
                    max(o["hx1"] for o in objs.values()), max(o["hy1"] for o in objs.values()))
            try:
                nx, ny = boceto._lugar_torre(caja)
            except SystemExit:
                h.append(Hallazgo("ERROR", "wipe_tower_x", f"la torre de purga pisa {', '.join(pisadas)} y no hay esquina libre: "
                                  "separar las piezas en dos placas"))
            else:
                msg = f"la torre de purga (x {tx:.0f}, y {ty:.0f}) pisa {', '.join(pisadas)}: se mueve a una esquina libre"
                h.append(Hallazgo("ERROR", "wipe_tower_x[0]", msg, ("wipe_tower_x[0]", f"{nx:g}")))
                h.append(Hallazgo("ERROR", "wipe_tower_y[0]", msg, ("wipe_tower_y[0]", f"{ny:g}")))
    h += reglas_funcionales(cfg, objs)
    # apoyo chico o angosto con brim automático: Orca decide no poner brim y la pieza se despega y se arrastra (pernos acostados
    # de la vaquita: 25–35 mm² de apoyo, 1,5–1,8 mm de ancho, auto_brim sin brim → fideos; 2026-11-13)
    chicas = [n for n, o in objs.items() if (o["apoyo"] < 80 or o["ancho_apoyo"] < 3) and o["alto"] > 2]
    if chicas and str(cfg.get("brim_type", "auto_brim")) in ("auto_brim", "no_brim"):
        h.append(Hallazgo("ERROR", "brim_type", f"{', '.join(chicas)}: apoyo chico o angosto y brim {cfg.get('brim_type', 'auto_brim')} "
                          "(Orca no le pone brim): se despega y se arrastra. Brim de 5 mm en todas", ("brim_type", "outer_only")))
    finas = [n for n, o in objs.items() if o["alto"] <= 1.2 and len(o["cabezales_cama"]) > 1]
    if finas and str(cfg.get("ironing_type", "no ironing")) != "no ironing":
        if len(finas) == len(objs):
            h.append(Hallazgo("AVISO", "ironing_type", f"{', '.join(finas)}: placa fina multicolor boca abajo; el planchado "
                              "va en la cara de atrás, que no se ve (en la lámina sumaba 1 h)", ("ironing_type", "no ironing")))
        else:
            h.append(Hallazgo("INFO", "ironing_type", f"{', '.join(finas)}: placa fina boca abajo, el planchado no le sirve "
                              "(sacarlo por objeto)"))
    multi = [n for n, o in objs.items() if n not in finas and len(o["cabezales_cama"]) > 1]
    if multi and str(cfg.get("ironing_type", "no ironing")) != "no ironing":
        h.append(Hallazgo("AVISO", "ironing_type", f"{', '.join(multi)}: pieza multicolor con planchado. Si la cara de arriba tiene "
                          "varios colores, el pico cruza los bordes y borronea letras y cantos (posavasos 2026-11-01); sacarlo",
                          ("ironing_type", "no ironing")))
    return h


def reaplicar(path):
    """Vuelve a aplicar en el lugar los arreglos seguros (reglas + geometría + levantamiento) sobre un proyecto propio.
    Lo llama presets.py después de poner el preset del material, que pisaba el ventilador de las piezas grandes
    (matera, 2026-10-17: el preset silk dejó el ventilador al 100 % sin rampa)."""
    import geometria as geo
    from tresmf import Proyecto
    pr = Proyecto(path)
    cfg = json.loads(pr.texto(PROJECT))
    objs = geo.objetos_3mf(path, num(cfg.get("layer_height"), 0.2))
    grandes = grandes_3mf(pr)
    for i, l in largas(objs).items():
        grandes[i] = max(grandes.get(i, 0), l)
    cambios = []
    for x in reglas(cfg, grandes=grandes) + reglas_geometria(cfg, objs):
        if x.arreglo:
            aplicar(cfg, *x.arreglo)
            cambios.append(f"{x.arreglo[0]} = {x.arreglo[1]}")
    if cambios:
        import os
        pr.poner(PROJECT, json.dumps(cfg, indent=4, ensure_ascii=False))
        tmp = pr.guardar(Path(path).with_name(Path(path).stem + " (reaplicar).3mf"))
        os.replace(tmp, path)   # proyecto propio, recién salido de presets.py (los del usuario no pasan por acá)
    return cambios


def apoyo_gcode(path):
    """{objeto: (herramienta, área apoyada mm²)} desde la capa 1: E de paredes y base de cada objeto (sin soporte,
    brim, falda ni torre) × sección del filamento / alto de la primera capa."""
    seccion = math.pi * 1.75 ** 2 / 4
    alto, capa, tipo, tool, obj = 0.2, 0, None, 0, None
    e, tool_obj = {}, {}
    with open(path, encoding="utf-8", errors="ignore") as f:
        for l in f:
            if l.startswith("; first_layer_height") or l.startswith("; initial_layer_print_height"):
                alto = num(l.split("=")[1], 0.2)
            elif l.startswith(";LAYER_CHANGE"):
                capa += 1
                if capa > 1:
                    break
            elif l.startswith(";TYPE:"):
                tipo = l[6:].strip()
            elif (m := re.match(r"^T(\d)\s*$", l)):
                tool = int(m.group(1))
            elif l.startswith("EXCLUDE_OBJECT_START"):
                obj = re.search(r"NAME=(\S+)", l).group(1)
                tool_obj.setdefault(obj, tool)
            elif l.startswith("EXCLUDE_OBJECT_END"):
                obj = None
            elif capa == 1 and obj and l.startswith(("G1 ", "G2 ", "G3 ")) and tipo                     and not any(x in tipo for x in ("upport", "Brim", "Skirt", "Prime")):
                if (me := re.search(r"E([\d.]+)", l)):
                    e[obj] = e.get(obj, 0) + float(me.group(1))
    return {o: (tool_obj.get(o, 0), v * seccion / alto) for o, v in e.items()}


def herramientas_capa1(path):
    """Herramientas que imprimen pieza (no brim, torre ni soporte) en la capa 1, en el orden en que entran."""
    capa, tipo, tool, orden = 0, None, 0, []
    with open(path, encoding="utf-8", errors="ignore") as f:
        for l in f:
            if l.startswith(";LAYER_CHANGE"):
                capa += 1
                if capa > 1:
                    break
            elif l.startswith(";TYPE:"):
                tipo = l[6:].strip()
            elif (m := re.match(r"^T(\d)\s*$", l)):
                tool = int(m.group(1))
            elif capa == 1 and tipo and l.startswith("G1 ") and " E" in l and tool not in orden \
                    and not any(x in tipo for x in ("upport", "Brim", "Skirt", "Prime")):
                orden.append(tool)
    return orden


def reglas_silk_capa1(cfg, orden):
    """Silk dibujando detalles en la cara de la cama de un multicolor (lámina CASLA, 2026-10-17): el negro silk salió
    brillante, con huecos, rayado y con un surco blanco alrededor de cada cuervo, mientras rojo, azul y blanco
    (PLA+ HS mate) salieron nítidos. Entró último en la capa 1, a rellenar huecos que el blanco ya había dejado."""
    if len(orden) < 2:
        return []
    ids = [x.strip('"') for v in lista(cfg.get("filament_settings_id", [])) for x in str(v).split(";")]  # el gcode los separa con ;
    silk = [t for t in orden if t < len(ids) and "silk" in str(ids[t]).lower()]
    return [Hallazgo("AVISO", f"filament_settings_id[{t}]",
                     f"T{t} es silk y dibuja detalles en la 1ª capa de un multicolor (entra {orden.index(t) + 1}º de {len(orden)}): "
                     "sale brillante, con huecos y surcos alrededor; usar un PLA mate para la cara de la cama") for t in silk]


VENTILADOR_ADELANTO_S = 4.3   # u1-klipper#18, medido en el código del firmware 2.0.0 y 2.1.0 (foro 43655 y 44036)


def ventilador_a_mitad_de_capa(path, minimo=64):
    """Cambios del ventilador de capa a mitad de una capa: [(capa, de, a)] con |a − de| ≥ minimo (0–255).
    El firmware de la U1 (2.0.0 y 2.1.0) agenda M106/M107 ~4 s antes de que la herramienta llegue al comando: un
    ventilador de puente o de voladizo distinto del general se prende y se apaga antes de tiempo, y el final del
    puente queda sin el aire que pidió el slicer. Los cambios al inicio de una capa o justo después de un cambio de
    herramienta no cuentan (el adelanto cae en el viaje o en la purga)."""
    capa, actual, extruyo, res, pendiente = 0, 0, False, [], None
    with open(path, encoding="utf-8", errors="ignore") as f:
        for l in f:
            if l.startswith("; CONFIG_BLOCK_START"):
                break
            if l.startswith(";LAYER_CHANGE"):
                capa, extruyo, pendiente = capa + 1, False, None    # el cambio al cierre de la capa no cuenta
            elif re.match(r"^T\d\s*$", l):
                extruyo, pendiente = False, None
            elif l.startswith(("M106", "M107")) and " P" not in l:    # P2 es el auxiliar, no el de capa
                m = re.search(r"S([\d.]+)", l)
                v = 0 if l.startswith("M107") else int(float(m.group(1))) if m else 255
                if capa and extruyo and abs(v - actual) >= minimo:
                    pendiente = (capa, actual, v)
                actual = v
            elif l.startswith("G1 ") and " E" in l and re.search(r"[XY]", l):
                if pendiente:                                       # cuenta solo si se sigue imprimiendo en la capa
                    res.append(pendiente)
                    pendiente = None
                extruyo = True
    return res


def reglas_ventilador(cambios):
    if not cambios:
        return []
    capas = sorted({c for c, _, _ in cambios})
    ej = ", ".join(f"capa {c}: {round(d / 2.55)}→{round(a / 2.55)} %" for c, d, a in cambios[:3])
    return [Hallazgo("AVISO", "ventilador a mitad de capa",
                     f"{len(cambios)} cambio(s) del ventilador de capa a mitad de capa en {len(capas)} capa(s) ({ej}). El firmware "
                     f"de la U1 los adelanta ~{VENTILADOR_ADELANTO_S:g} s (u1-klipper#18, sigue en la 2.1.0): el puente o el "
                     "voladizo termina sin el aire pedido. En PLA, subir el ventilador general al de puentes y voladizos "
                     "(sin cambios a mitad de capa no hay adelanto); si el material no lo aguanta (PETG), probar la luz del "
                     "puente en una probeta antes de confiar")]


def viaje_final_torre(path, minimo=20.0, hop=0.2):
    """Snapmaker Orca 2.4.1 (foro U1 43865, 2026-10-29/11-05): en el último cambio de cabezal viaja hacia la torre
    sin levantar Z, a ras de lo recién impreso (la 2.4.0 subía 0,4 mm) y la boquilla raya la cara superior.
    Devuelve [(línea, largo mm, Z)] del viaje largo sin extruir en el último bloque `CP TOOLCHANGE UNLOAD` si queda a
    menos de `hop` mm de la última capa."""
    ult = capa = -1                     # dos pasadas línea por línea: corre en contenedores con 640 MB y hay gcodes de 166 MB
    with open(path, encoding="utf-8", errors="ignore") as f:
        for i, l in enumerate(f):
            if l.startswith("; CP TOOLCHANGE UNLOAD"):
                ult = i
            elif l.startswith(";LAYER_CHANGE"):
                capa = i
    if ult < 0 or capa < 0 or ult < capa:
        return []
    z, x, y = 0.0, None, None
    with open(path, encoding="utf-8", errors="ignore") as f:
        for i, l in enumerate(f):
            if i < ult:
                if l.startswith(("G1 ", "G0 ")):
                    for c, v in re.findall(r"([XYZ])(-?[\d.]+)", l):
                        if c == "Z":
                            z = float(v)
                        elif c == "X":
                            x = float(v)
                        else:
                            y = float(v)
                continue
            if i == ult:
                zcapa = z
                continue
            if l.startswith(";TYPE:Prime") or l.startswith("; CP TOOLCHANGE END"):
                break
            if not l.startswith(("G1 ", "G0 ")):
                continue
            d = dict(re.findall(r"([XYZE])(-?[\d.]+)", l))
            if "Z" in d:
                z = float(d["Z"])
            if "X" in d or "Y" in d:
                nx, ny = float(d.get("X", x if x is not None else 0)), float(d.get("Y", y if y is not None else 0))
                largo = math.hypot(nx - x, ny - y) if x is not None and y is not None else 0
                x, y = nx, ny
                if "E" not in d and largo >= minimo:
                    return [(i + 1, largo, z)] if z - zcapa < hop else []
    return []


def reglas_viaje_final(path):
    return [Hallazgo("AVISO", "toolchange_final",
                     f"línea {n}: el último viaje hacia la torre ({largo:.0f} mm) va a Z{z:g}, a ras de lo recién impreso: "
                     "la boquilla puede rayar la cara superior (regresión de Snapmaker Orca 2.4.1; la 2.4.0 subía 0,4 mm; la 2.4.2 lo arregla: "
                     "\"el pico viajaba a la torre sin levantarse\", notas de la release del 27/11). "
                     "Corregir el gcode subiendo Z unos 0,4 mm antes de ese viaje (gcode.py corregir) o sacar la torre en la última capa")
            for n, largo, z in viaje_final_torre(path)]


def torre_bajo_pieza(path, minimo=5.0):
    """Snapmaker Orca 2.4.1 y 2.4.2-alpha con «No sparse layers» (foro U1 44225/44297, 2026-11-12/17; issue
    Snapmaker/OrcaSlicer#966, arreglo prometido para diciembre): la torre solo crece en las capas con cambio, así que
    cuando entra el 2º color baja la cabeza a la altura de la torre (G1 Z.2) al lado de la pieza ya alta.
    Devuelve [(línea, Z al que baja, Z de la pieza)] de cada bajada de Z > `minimo` mm por debajo de la capa actual."""
    capa, res, relativo = 0.0, [], False
    with open(path, encoding="utf-8", errors="ignore") as f:   # línea por línea: gcodes de 166 MB con 640 MB de memoria
        for i, l in enumerate(f, 1):
            if l.startswith(";Z:"):
                try:
                    capa = float(l[3:])
                except ValueError:
                    pass
            elif l.startswith(("G90", "G91")):    # el cambio de cabezal de la U1 sube con G91 + «G1 Z1.5»: es relativo
                relativo = l.startswith("G91")
            elif capa and not relativo and l.startswith(("G1 ", "G0 ")):
                m = re.search(r"\bZ(-?[\d.]+)", l)
                if m and capa - float(m.group(1)) > minimo:
                    res.append((i, float(m.group(1)), capa))
    return res


def reglas_torre_bajo_pieza(path):
    return [Hallazgo("ERROR", "enable_prime_tower/no_sparse_layers",
                     f"línea {n}: la cabeza baja a Z{z:g} con la pieza ya en Z{capa:g}: la torre quedó {capa - z:.0f} mm "
                     "más abajo (bug de «No sparse layers» en Snapmaker Orca 2.4.1/2.4.2-alpha). Choca contra la pieza: "
                     "desactivar «No sparse layers» y reslicear")
            for n, z, capa in torre_bajo_pieza(path)[:1]]


def grandes_gcode(path):
    """Lo mismo desde el gcode: área de la capa 1 de cada objeto y la herramienta con la que se imprime."""
    res = {}
    for _, (t, area) in apoyo_gcode(path).items():
        d = diametro(area)
        if d >= PIEZA_GRANDE:
            res[t] = max(res.get(t, 0), d)
    return res


def capa_real(path, n=40):
    """Altura de capa más frecuente entre los primeros ;Z: del gcode (sin la primera capa)."""
    from collections import Counter
    zs = []
    with open(path, encoding="utf-8", errors="ignore") as f:
        for l in f:
            if l.startswith(";Z:"):
                zs.append(float(l[3:]))
                if len(zs) > n:
                    break
            elif l.startswith("; CONFIG_BLOCK_START"):
                break
    d = Counter(round(b - a, 3) for a, b in zip(zs[1:], zs[2:]) if b > a)
    return d.most_common(1)[0][0] if d else None


def usa_soporte(path):
    with open(path, encoding="utf-8", errors="ignore") as f:
        for l in f:
            if l.startswith(";TYPE:Support"):
                return True
            if l.startswith("; CONFIG_BLOCK_START"):
                return False
    return False


def cfg_de_gcode(path):
    cfg, dentro = {}, False
    with open(path, encoding="utf-8", errors="ignore") as f:
        for l in f:
            if l.startswith("; CONFIG_BLOCK_START"):
                dentro = True
            elif l.startswith("; CONFIG_BLOCK_END"):
                break
            elif dentro and " = " in l:
                k, v = l[2:].rstrip("\n").split(" = ", 1)
                cfg[k] = v.split(",") if "," in v and not v.startswith('"') else v.split('";"') if v.startswith('"') else v
    return cfg


def reglas_cooldown(path, minimo=MIN_EXTRUDE):
    """El cooldown real escrito en el gcode (M104 S<baja> T<n> ;cooldown antes de cada cambio de cabezal): si baja de
    min_extrude_temp, la macro del cambio mueve el cabezal frío y Klipper cancela («extruderN below minimum temp»)."""
    cool = re.compile(r"^M104 S(\d+) T(\d).*cooldown")
    n, bajos, ej = 0, 0, None
    with open(path, encoding="utf-8", errors="ignore") as f:
        for i, l in enumerate(f, 1):
            m = cool.match(l)
            if m:
                n += 1
                if int(m.group(1)) < minimo:
                    bajos += 1
                    ej = ej or (i, l.strip())
    if not bajos:
        return []
    return [Hallazgo("ERROR", "cooldown", f"{bajos}/{n} cambios de cabezal enfrían el saliente por debajo de {minimo} °C "
                     f"(línea {ej[0]}: {ej[1]}): riesgo de cancelación. gcode.py corregir --cooldown 185, o prevención "
                     "de goteo −40 y reslicear")]


def auditar_gcode(p, avisar=print):
    """Todas las reglas sobre un gcode ya sliceado (lo que llegó a la impresora, regla 11) → [Hallazgo].
    La usan `auditar` y `queue_watch.py` (chequeo de la cola). `avisar` recibe las notas sobre cómo se leyó."""
    p = Path(p)
    cfg = cfg_de_gcode(p)
    if usa_soporte(p):  # el soporte por objeto no figura en la config del gcode: se mira lo que imprime
        cfg["enable_support"] = "1"
    real = capa_real(p)  # la altura de capa por objeto tampoco: se mide en los ;Z:
    if real and abs(real - num(cfg.get("layer_height"), real)) > 1e-3:
        avisar(f"   (altura de capa real {real:g} mm; la config dice {cfg.get('layer_height')}: vale la real)")
        cfg["layer_height"] = f"{real:g}"
    hs = reglas(cfg, grandes=grandes_gcode(p)) + reglas_silk_capa1(cfg, herramientas_capa1(p)) \
        + reglas_ventilador(ventilador_a_mitad_de_capa(p)) + reglas_viaje_final(p)
    torre = reglas_torre_bajo_pieza(p)
    if torre:   # el movimiento real manda: el aviso del ajuste «No sparse layers» diría lo mismo dos veces
        hs = [x for x in hs if x.clave != "wipe_tower_no_sparse_layers"] + torre
    return hs + reglas_cooldown(p)


def cmd_auditar(a):
    p = Path(a.archivo)
    if p.suffix.lower() == ".gcode":
        print(f"== {p.name} (gcode: config del proceso; los ajustes por objeto NO figuran acá, auditar también el .3mf)")
        hs = auditar_gcode(p)
    else:
        from tresmf import Proyecto
        pr = Proyecto(p)
        cfg = json.loads(pr.texto(PROJECT))
        print(f"== {p.name}")
        objs = ajustes_por_objeto(pr.texto(SETTINGS))
        soporte_obj = any(m.get("enable_support") == "1" for _, _, m in objs)
        cfg_w = dict(cfg)
        g = grandes_3mf(pr, cfg_w)
        import geometria as geo
        geo_objs = geo.objetos_3mf(p, num(cfg.get("layer_height"), 0.2))
        for i, l in largas(geo_objs).items():
            g[i] = max(g.get(i, 0), l)
        cfg_s = {**cfg_w, "enable_support": "1"} if soporte_obj else cfg_w
        hs = reglas(cfg_s, grandes=g) + reglas_geometria(cfg_s, geo_objs)
        grupos = {}
        for oid, nombre, meta in objs:  # agrupar objetos con los mismos ajustes propios
            grupos.setdefault(tuple(sorted(meta.items())), []).append(f"{oid} '{nombre}'")
        for clave_meta, nombres in grupos.items():
            meta = dict(clave_meta)
            propios = [x for x in reglas({**cfg, **meta}) if x.clave in meta]
            print(f"  {len(nombres)} objeto(s) con ajustes propios ({', '.join(nombres[:6])}{' …' if len(nombres) > 6 else ''}):")
            print(f"    pisan: {', '.join(f'{k}={v}' for k, v in meta.items())}")
            for x in propios:
                print(f"    {x}")
    for x in hs:
        print(x)
    err = sum(1 for x in hs if x.nivel == "ERROR")
    print(f"-- {err} error(es), {sum(1 for x in hs if x.nivel == 'AVISO')} aviso(s)")
    return err


def aplicar(cfg, clave, valor):
    m = re.match(r"(\w+)\[(\d+)\]$", clave)
    if m:
        k, i = m.group(1), int(m.group(2))
        v = list(lista(cfg.get(k, [])))
        while len(v) <= i:
            v.append("nil")
        v[i] = valor
        cfg[k] = v
    else:
        cfg[clave] = valor


def cmd_corregir(a):
    from tresmf import Proyecto
    p = Path(a.archivo)
    pr = Proyecto(p)
    silk = tuple(int(x) for x in a.silk.split(",")) if a.silk else ()
    cfg = json.loads(pr.texto(PROJECT))
    cambios = []
    import geometria as geo
    objs = geo.objetos_3mf(p, num(cfg.get("layer_height"), 0.2))
    grandes = grandes_3mf(pr)
    for i, l in largas(objs).items():
        grandes[i] = max(grandes.get(i, 0), l)
    for x in reglas(cfg, silk, a.paredes, a.ironing, grandes=grandes) + reglas_geometria(cfg, objs):
        if x.arreglo:
            aplicar(cfg, *x.arreglo)
            cambios.append(f"proyecto: {x.arreglo[0]} = {x.arreglo[1]}  ({x.msg.split(':')[0]})")
        elif x.nivel == "ERROR":
            cambios.append(f"SIN CORREGIR (a mano en Orca): {x}")
    pr.poner(PROJECT, json.dumps(cfg, indent=4, ensure_ascii=False))
    # ajustes por objeto: corregir los que tengan una regla con arreglo (pisan al proyecto)
    st = pr.texto(SETTINGS)
    for oid, nombre, meta in ajustes_por_objeto(st):
        for x in reglas({**cfg, **meta}, silk, a.paredes, a.ironing):
            if x.arreglo and x.arreglo[0] in meta:
                k, v = x.arreglo
                st = re.sub(rf'(<object id="{oid}">.*?</object>)',
                            lambda m: m.group(1).replace(f'key="{k}" value="{meta[k]}"', f'key="{k}" value="{v}"'),
                            st, count=1, flags=re.S)
                cambios.append(f"objeto {oid} '{nombre}': {k} {meta[k]} → {v}")
    pr.poner(SETTINGS, st)
    salida = Path(a.o) if a.o else p.with_name(f"{p.stem} (U1 calidad).3mf")
    pr.guardar(salida)
    print(f"{salida}")
    for c in cambios:
        print(f"  {c}")
    print("Siguiente: python tools/tresmf.py validar \"%s\" --orca, abrir en Orca, revisar y slicear." % salida)


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("auditar"); s.add_argument("archivo")
    s = sp.add_parser("corregir"); s.add_argument("archivo"); s.add_argument("-o")
    s.add_argument("--paredes", action="store_true"); s.add_argument("--ironing", action="store_true")
    s.add_argument("--silk", help="índices de filamento silk, ej. 0,2")
    a = ap.parse_args(argv)
    if a.cmd == "auditar":
        sys.exit(1 if cmd_auditar(a) else 0)
    cmd_corregir(a)


if __name__ == "__main__":
    main(sys.argv[1:])
