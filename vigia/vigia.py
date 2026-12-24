"""Vigía de la U1: mira la cámara mientras imprime, detecta fallas con el modelo de Obico y pausa + avisa.

Sin IA generativa: el que decide es el modelo de detección de Obico (ml_api, entrenado con fotos de impresiones
fallidas), que devuelve cajas con confianza. Cada INTERVALO s (10, como Obico):
  1. si la U1 imprime, despierta la cámara, baja monitor.jpg a /data/fotos/<job>/ y se la pasa a ml_api por URL
     (http://u1-vigia:8080/f/...: el modelo puntúa exactamente la foto que se guarda);
  2. p = suma de confianzas → predicción con el algoritmo de Obico (backend/lib/prediction.py y
     failure_detection.py de obico-server, AGPL-3.0; reimplementado acá con sus mismos hiperparámetros):
     EWM, media móvil corta y larga, 30 fotos iniciales seguras, nivel "aviso" y nivel "falla" (×1,75);
  3. en "falla": MODO=observar → solo aviso por ntfy con la foto; MODO=pausar → SET_IDLE_TIMEOUT 3600 +
     PAUSE + aviso urgente. Si después de su pausa alguien reanuda, lo anota como falsa alarma y no vuelve a
     pausar ese trabajo por 15 min.
Además (2026-10-18), lo que el modelo no ve:
  4. telemetría de Klipper: sin extruir > SIN_EXTRUIR_S con la capa quieta, cabezal a ±TEMP_DESVIO °C o capa trabada
     (> CAPA_TRABADA_S en la misma capa con el cabezal quieto) → pausa (MODO=pausar) o aviso. También avisa de pausas
     ajenas, errores de Klipper y huecos de vigilancia (> HUECO_S sin mirar), y guarda telemetria.csv;
  5. primeras capas (1–PRIMERAS_CAPAS): cambio en la zona de la cama contra la foto de hace ~1 min, dos veces
     seguidas > UMBRAL_CAMBIO → aviso con foto (MODO_PRIMERAS=pausar para pausar). Ve desastres grandes (pieza
     arrastrada: 0,24); no ve bollos chicos (base del 3/10: 0,04). Fotos de capas 1–2 y con p > 0,15 se guardan todas.
Por trabajo guarda puntajes.csv, resumen.json y las fotos (1 por minuto + todas las de aviso/falla); conserva
los últimos 30. Los sirve por HTTP (/salud, /trabajos, /trabajos/<job>, /f/<job>/<foto>): Publicarlos solo en la red local
(detrás de un proxy con autenticación si se exponen).

Uso: python vigia.py                     servicio
     python vigia.py calibrar <carpeta>  puntúa referencias/{falla,ok}/*.jpg (dentro del contenedor)
     python vigia.py simular <carpeta>   pasa una secuencia de fotos por la predicción (sin impresora ni avisos)
     python vigia.py ensayo              fotos sanas y después la falla real por el modelo y la predicción; avisa
                                         por ntfy al reconocerla (sin tocar la impresora)
Prueba en vivo de la pausa: FOTO_PRUEBA=/app/referencias/falla/<foto>.jpg + MODO=pausar con una impresión corta.
"""
import base64
import csv
import json
import math
import os
import shutil
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MOON = os.environ.get("MOONRAKER_URL", "http://u1.local:7125").rstrip("/")
ML = os.environ.get("ML_API_URL", "http://u1-vigia-ml-api:3333").rstrip("/")
ML_TOKEN = os.environ.get("ML_API_TOKEN", "")
NTFY = os.environ.get("NTFY_URL", "")
NTFY_TOKEN = os.environ.get("NTFY_TOKEN", "")
MODO = os.environ.get("MODO", "observar")            # observar | pausar
SENSIBILIDAD = float(os.environ.get("SENSIBILIDAD", "1.0"))
INTERVALO = int(os.environ.get("INTERVALO", "10"))
PROPIA = os.environ.get("URL_PROPIA", "http://u1-vigia:8080")          # cómo la ve ml_api
PUBLICA = os.environ.get("URL_PUBLICA", "http://localhost:8080")
# Prueba de punta a punta con una impresión real: desde la capa 2 se analiza esta foto (una falla real de la U1)
# en vez de la de la cámara. Ejercita modelo + predicción + acción. Dejar vacío en uso normal.
FOTO_PRUEBA = os.environ.get("FOTO_PRUEBA", "")
DATA = Path(os.environ.get("DATA", "/data"))
FOTOS = DATA / "fotos"
REFS = Path(os.environ.get("REFERENCIAS", "/app/referencias"))
ESTADO = DATA / "estado.json"
CONSERVAR = 30
FLUIDD = os.environ.get("FLUIDD_URL", "")   # a dónde lleva tocar un aviso

# Primeras capas y telemetría (2026-10-18): el modelo de Obico da ≈0 en las capas 1–4 y no vio dos fallas
# reales (targhetta 10/10, yerbero 18/10). Señales que no dependen del modelo:
#   - cambio brusco en la zona de la cama entre fotos seguidas en las capas 1–PRIMERAS_CAPAS (dos seguidas >
#     UMBRAL_CAMBIO): rulos, bollos arrastrados, pieza despegada. Umbral calibrado con fotos de la U1: normales
#     0,03–0,07, yerbero despegado 0,24. MODO_PRIMERAS=avisar (default) o pausar cuando se valide en vivo.
#   - telemetría: sin extruir > SIN_EXTRUIR_S con la capa quieta (atasco, bollo en el pico) y temperatura del
#     cabezal activo ±TEMP_DESVIO °C por > 60 s. Con MODO=pausar, pausan.
PRIMERAS_CAPAS = int(os.environ.get("PRIMERAS_CAPAS", "8"))
UMBRAL_CAMBIO = float(os.environ.get("UMBRAL_CAMBIO", "0.12"))
MODO_PRIMERAS = os.environ.get("MODO_PRIMERAS", "avisar")   # avisar | pausar
SIN_EXTRUIR_S = int(os.environ.get("SIN_EXTRUIR_S", "180"))
TEMP_DESVIO = float(os.environ.get("TEMP_DESVIO", "10"))
CAPA_TRABADA_S = int(os.environ.get("CAPA_TRABADA_S", "600"))
HUECO_S = int(os.environ.get("HUECO_S", "300"))
TELEMETRIA_CADA_S = 30
GUARDAR_DESDE_P = 0.15   # fotos con p mayor se guardan siempre (evidencia de fallas que el modelo casi ve)
_PREVIAS = []            # [(job, hora, bytes)] de las fotos del último minuto y medio (detector de primeras capas)
SEPARACION_S = 60        # se compara contra la foto de hace ~1 min: una falla crece en minutos, no en 10 s

# Obico, FD_1ST_GEN_PARAMS (backend/config/settings.py): ajustados para una foto cada 10 s
P = dict(EWM_SPAN=12, ROLLING_WIN_SHORT=310, ROLLING_WIN_LONG=7200, THRESHOLD_LOW=0.38, THRESHOLD_HIGH=0.78,
         INIT_SAFE_FRAME_NUM=30, ROLLING_MEAN_SHORT_MULTIPLE=3.8, ESCALATING_FACTOR=1.75)


# --- predicción (Obico) ------------------------------------------------------------------------------------------

def nueva_prediccion():
    return dict(current_p=0.0, current_frame_num=0, lifetime_frame_num=0, ewm_mean=0.0,
                rolling_mean_short=0.0, rolling_mean_long=0.0)


def actualizar(pred, p):
    alfa = 2 / (P["EWM_SPAN"] + 1)
    pred["current_p"] = p
    pred["current_frame_num"] += 1
    pred["lifetime_frame_num"] += 1
    pred["ewm_mean"] = p * alfa + pred["ewm_mean"] * (1 - alfa)
    for clave, n, win in (("rolling_mean_short", pred["current_frame_num"], P["ROLLING_WIN_SHORT"]),
                          ("rolling_mean_long", pred["lifetime_frame_num"], P["ROLLING_WIN_LONG"])):
        pred[clave] += (p - pred[clave]) / float(win if win <= n else n + 1)


def falla(pred, escalar=1.0):
    if pred["current_frame_num"] < P["INIT_SAFE_FRAME_NUM"]:
        return False
    adj = (pred["ewm_mean"] - pred["rolling_mean_long"]) * SENSIBILIDAD / escalar
    if adj < P["THRESHOLD_LOW"]:
        return False
    if adj > P["THRESHOLD_HIGH"]:
        return True
    return adj > (pred["rolling_mean_short"] - pred["rolling_mean_long"]) * P["ROLLING_MEAN_SHORT_MULTIPLE"]


def nivel(pred):
    if falla(pred, P["ESCALATING_FACTOR"]):
        return "falla"
    return "aviso" if falla(pred) else "ok"


# --- red ---------------------------------------------------------------------------------------------------------

def http(method, url, body=None, headers=None, timeout=10, crudo=False):
    data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
    h = {"Content-Type": "application/json"} if isinstance(body, (dict, list)) else {}
    req = urllib.request.Request(url, data=data, method=method, headers={**h, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        return raw if crudo else (json.loads(raw) if raw else None)


def moon(path, **params):
    return http("GET", MOON + path + ("?" + urllib.parse.urlencode(params) if params else ""))["result"]


def gcode(script):
    http("POST", MOON + "/printer/gcode/script", {"script": script}, timeout=30)


def puntuar(url_foto):
    """Suma de confianzas de las detecciones de ml_api para la foto en url_foto."""
    h = {"Authorization": f"Bearer {ML_TOKEN}"} if ML_TOKEN else {}
    r = http("GET", ML + "/p/?" + urllib.parse.urlencode({"img": url_foto}), headers=h, timeout=60)
    dets = (r or {}).get("detections") or []
    return sum(d[1] for d in dets), dets


def encabezado(texto):
    """RFC 2047: ntfy acepta así títulos y mensajes con acentos en los headers."""
    return "=?UTF-8?B?" + base64.b64encode(texto.encode()).decode() + "?="


def avisar(titulo, mensaje, prioridad=3, tags=("printer",), foto=None, click=FLUIDD):
    print(f"[aviso] {titulo}: {mensaje}", flush=True)
    if not (NTFY and NTFY_TOKEN):
        return
    h = {"Authorization": f"Bearer {NTFY_TOKEN}", "Title": encabezado(titulo), "Priority": str(prioridad),
         "Tags": ",".join(tags), "Click": click}
    try:
        if foto:
            h.update({"Filename": foto.name, "Message": encabezado(mensaje)})
            http("PUT", NTFY, foto.read_bytes(), headers=h, timeout=30)
        else:
            http("POST", NTFY, mensaje.encode(), headers=h)
    except Exception as e:
        print(f"ntfy falló: {e}", flush=True)


def despertar_camara():
    """camera.start_monitor solo existe por websocket."""
    u = urllib.parse.urlsplit(MOON)
    with socket.create_connection((u.hostname, u.port or 80), timeout=5) as s:
        key = base64.b64encode(os.urandom(16)).decode()
        s.sendall((f"GET /websocket HTTP/1.1\r\nHost: {u.netloc}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        if b" 101 " not in s.recv(1024).split(b"\r\n", 1)[0]:
            raise RuntimeError("websocket de Moonraker rechazado")
        datos = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "camera.start_monitor",
                            "params": {"domain": "lan", "interval": 0}}).encode()
        mascara = os.urandom(4)
        largo = bytes([0x80 | len(datos)]) if len(datos) < 126 else bytes([0x80 | 126]) + len(datos).to_bytes(2, "big")
        s.sendall(bytes([0x81]) + largo + mascara + bytes(b ^ mascara[i % 4] for i, b in enumerate(datos)))
        s.recv(1024)


# --- servidor de archivos (para ml_api y para la LAN) ---------------------------------------------------------------

class Archivos(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def responder_json(self, obj, code=200):
        raw = json.dumps(obj, ensure_ascii=False, indent=1).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        ruta = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        if ruta == "/salud":
            return self.responder_json({"ok": True, "modo": MODO, "estado": leer_estado()})
        if ruta == "/trabajos":
            return self.responder_json(sorted((d.name for d in FOTOS.iterdir() if d.is_dir()), reverse=True)
                                       if FOTOS.exists() else [])
        partes = [p for p in ruta.split("/") if p]
        if len(partes) == 2 and partes[0] == "trabajos":
            f = FOTOS / partes[1] / "resumen.json"
            return self.responder_json(json.loads(f.read_text()) if f.exists() else {"error": "no existe"},
                                       200 if f.exists() else 404)
        raiz = {"f": FOTOS, "r": REFS}.get(partes[0]) if partes else None
        if raiz is None or ".." in partes:
            return self.send_error(404)
        archivo = raiz.joinpath(*partes[1:])
        if not archivo.is_file():
            return self.send_error(404)
        raw = archivo.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg" if archivo.suffix == ".jpg" else
                         "text/csv; charset=utf-8" if archivo.suffix == ".csv" else "application/octet-stream")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def servir(puerto=8080):
    ThreadingHTTPServer(("0.0.0.0", puerto), Archivos).serve_forever()


# --- estado y registro ---------------------------------------------------------------------------------------------

def leer_estado():
    try:
        return json.loads(ESTADO.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def guardar(estado):
    ESTADO.write_text(json.dumps(estado))


def registrar(job, fila):
    f = FOTOS / job / "puntajes.csv"
    nuevo = not f.exists()
    with open(f, "a", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        if nuevo:
            w.writerow(["hora", "capa", "p", "ewm", "media_corta", "media_larga", "nivel", "accion", "foto"])
        w.writerow(fila)


def resumir(estado):
    job = estado.get("job_id")
    if not job:
        return
    r = {k: estado.get(k) for k in ("job_id", "archivo", "inicio", "fin", "max_p", "avisos", "fallas", "pausas",
                                    "falsas_alarmas", "fotos_falla", "modo", "problemas_telemetria", "huecos",
                                    "final")}
    r["fotos"] = estado.get("pred", {}).get("lifetime_frame_num", 0)
    (FOTOS / job / "resumen.json").write_text(json.dumps(r, ensure_ascii=False, indent=1))


def foto_final(estado):
    """Así quedó la pieza (2026-11-29): el último cuadro mirado mientras imprimía. Al terminar, la U1 baja la cama y
    la cámara queda mirando la pared del fondo: la foto útil es la de las últimas capas. Se manda por ntfy."""
    job = estado["job_id"]
    ultimas = [x for x in _PREVIAS if x[0] == job]
    if not ultimas:
        return
    final = FOTOS / job / "final.jpg"
    final.write_bytes(ultimas[-1][2])
    estado["final"] = final.name
    avisar(f"📸 Terminó: {Path(estado['archivo'] or '').stem}",
           "Última foto antes de terminar.", 3,
           ("camera", "printer"), foto=final, click=os.environ.get("CLICK_FIN_URL", FLUIDD))


def podar():
    dirs = sorted((d for d in FOTOS.iterdir() if d.is_dir()), key=lambda d: d.stat().st_mtime, reverse=True)
    for d in dirs[CONSERVAR:]:
        shutil.rmtree(d, ignore_errors=True)


# --- primeras capas y telemetría -------------------------------------------------------------------------------

def cambio_cama(a, b):
    """0..1: cuánto cambió la zona de la cama (mitad de abajo de la foto) entre dos fotos. None sin Pillow."""
    try:
        from PIL import Image, ImageChops, ImageStat
    except ImportError:
        return None
    try:
        A = Image.open(a).convert("L").resize((320, 180))
        B = Image.open(b).convert("L").resize((320, 180))
        caja = (0, 70, 320, 180)
        return ImageStat.Stat(ImageChops.difference(A.crop(caja), B.crop(caja))).mean[0] / 255
    except Exception:
        return None


def reiniciar_tiempos(estado, ahora):
    """Tras una pausa o un hueco de vigilancia: ese tramo no cuenta como atasco ni como capa trabada."""
    estado.update(t_capa=ahora, t_fil=ahora, t_mov=ahora, t_temp=0)


def registrar_telemetria(estado, st):
    ahora = time.time()
    if ahora - estado.get("t_tel", 0) < TELEMETRIA_CADA_S:
        return
    estado["t_tel"] = ahora
    ps = st["print_stats"]
    cab = (st.get("toolhead") or {}).get("extruder") or "extruder"
    e = st.get(cab) or {}
    f = FOTOS / estado["job_id"] / "telemetria.csv"
    nuevo = not f.exists()
    with open(f, "a", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        if nuevo:
            w.writerow(["hora", "estado", "capa", "progreso", "cabezal", "temp", "objetivo", "cama", "filamento_mm"])
        w.writerow([time.strftime("%H:%M:%S"), ps["state"], (ps.get("info") or {}).get("current_layer") or 0,
                    f"{(st.get('virtual_sdcard') or {}).get('progress', 0) * 100:.1f}", cab, f"{e.get('temperature', 0):.0f}",
                    f"{e.get('target', 0):.0f}", f"{(st.get('heater_bed') or {}).get('temperature', 0):.0f}",
                    f"{ps.get('filament_used') or 0:.0f}"])


def telemetria(estado, st):
    """Lista de problemas críticos según Klipper (no según la imagen)."""
    ps, ahora, problemas = st["print_stats"], time.time(), []
    capa = (ps.get("info") or {}).get("current_layer") or 0
    fil = ps.get("filament_used") or 0.0
    cab = (st.get("toolhead") or {}).get("extruder") or "extruder"
    e = st.get(cab) or {}
    temp, objetivo = e.get("temperature", 0.0), e.get("target", 0.0)
    if capa != estado.get("t_capa_n"):
        estado["t_capa_n"], estado["t_fil"], estado["fil_ant"], estado["t_capa"] = capa, ahora, fil, ahora
    if fil > estado.get("fil_ant", 0) + 1 or capa < 1:
        # capa 0 = preparación (calentar, calibrar flujo, malla): no extruye por minutos y es normal (falso positivo
        # que pausó la probeta 00002A el 2026-10-18)
        estado["fil_ant"], estado["t_fil"] = fil, ahora
    elif objetivo > 0 and ahora - estado.get("t_fil", ahora) > SIN_EXTRUIR_S:
        problemas.append(f"no extruye hace {(ahora - estado['t_fil']) / 60:.0f} min en la capa {capa} (¿atasco o bollo en el pico?)")
    if capa >= 1 and objetivo > 0 and abs(temp - objetivo) > TEMP_DESVIO:
        estado["t_temp"] = estado.get("t_temp") or ahora
        if ahora - estado["t_temp"] > 60:
            problemas.append(f"{cab} a {temp:.0f} °C con objetivo {objetivo:.0f} hace más de 1 min")
    else:
        estado["t_temp"] = 0
    # capa trabada: mucho tiempo en la capa Y el cabezal quieto; el planchado tarda pero anda (falsa alarma del 21/10)
    pos = ((st.get("toolhead") or {}).get("position") or [])[:2]
    if len(pos) < 2 or not estado.get("pos_ant") or math.dist(pos, estado["pos_ant"]) > 0.5:
        estado["pos_ant"], estado["t_mov"] = pos, ahora
    if (capa >= 1 and ahora - estado.get("t_capa", ahora) > CAPA_TRABADA_S
            and ahora - estado.get("t_mov", ahora) > SIN_EXTRUIR_S):
        problemas.append(f"la capa {capa} lleva {(ahora - estado['t_capa']) / 60:.0f} min con el cabezal quieto (¿trabada?)")
    return problemas


def actuar(estado, titulo, mensaje, foto=None, pausar=False):
    """Pausa (si corresponde y no está en silencio por una falsa alarma) o avisa, con límite de 1 aviso cada 15 min."""
    if pausar and MODO == "pausar" and time.time() >= estado["silencio_hasta"]:
        gcode("SET_IDLE_TIMEOUT TIMEOUT=3600")
        http("POST", MOON + "/printer/print/pause", timeout=30)
        estado["pausado_por_vigia"] = True
        estado["pausas"] += 1
        avisar(f"⛔ Pausada por el vigía: {titulo}", mensaje + " Revisá y reanudá o cancelá desde Fluidd (1 h antes de que "
               "se apaguen los motores). Si hubo choque, G28 X Y antes de reanudar.", 5, ("rotating_light", "printer"), foto=foto)
        return "pausa"
    if time.time() - estado.get("ultimo_aviso_extra", 0) >= 900:
        estado["ultimo_aviso_extra"] = time.time()
        avisar(f"⚠ {titulo}", mensaje, 4, ("warning", "printer"), foto=foto)
        return "aviso"
    return ""


# --- ciclo -------------------------------------------------------------------------------------------------------

def nuevo_trabajo(ps):
    job = (moon("/server/history/list", limit=1, order="desc")["jobs"] or [{}])[0]
    estado = dict(job_id=job.get("job_id") or time.strftime("%Y%m%d%H%M%S"), archivo=ps.get("filename"),
                  inicio=time.strftime("%Y-%m-%d %H:%M"), pred=nueva_prediccion(), max_p=0.0, avisos=0, fallas=0,
                  pausas=0, falsas_alarmas=0, fotos_falla=[], modo=MODO, ultimo_aviso=0, ultima_foto_min="",
                  pausado_por_vigia=False, silencio_hasta=0)
    (FOTOS / estado["job_id"]).mkdir(parents=True, exist_ok=True)
    print(f"[trabajo] {estado['job_id']} {estado['archivo']}", flush=True)
    return estado


def paso(estado):
    todo = moon("/printer/objects/query", print_stats="", toolhead="", virtual_sdcard="", heater_bed="", extruder="",
                extruder1="", extruder2="", extruder3="")["status"]
    ps = todo["print_stats"]
    st = ps["state"]
    if st not in ("printing", "paused"):
        if estado.get("job_id"):
            if st == "error":
                avisar(f"⛔ Error en {Path(estado['archivo'] or '').stem}", f"Klipper: {ps.get('message') or 'sin detalle'}",
                       5, ("rotating_light", "printer"))
            estado["fin"] = time.strftime("%Y-%m-%d %H:%M")
            if st == "complete":
                foto_final(estado)
            resumir(estado)
            print(f"[fin] {estado['job_id']}: max p {estado['max_p']:.2f}, avisos {estado['avisos']}, "
                  f"fallas {estado['fallas']}, pausas {estado['pausas']}", flush=True)
            podar()
            estado.clear()
            guardar(estado)
        return
    actual = (moon("/server/history/list", limit=1, order="desc")["jobs"] or [{}])[0].get("job_id")
    if not estado.get("job_id") or (actual and actual != estado["job_id"]):
        if estado.get("job_id"):
            resumir(estado)
        estado.clear()
        estado.update(nuevo_trabajo(ps))
    ahora = time.time()
    if estado.get("t_paso") and ahora - estado["t_paso"] > HUECO_S:   # vigía caído, reiniciado o sin red con la U1
        estado["huecos"] = estado.get("huecos", 0) + 1
        reiniciar_tiempos(estado, ahora)
        avisar(f"⚠ Vigilancia ciega: {Path(estado['archivo'] or '').stem}",
               f"El vigía no miró la impresión durante {(ahora - estado['t_paso']) / 60:.0f} min.", 4, ("warning", "printer"))
    estado["t_paso"] = ahora
    registrar_telemetria(estado, todo)
    try:
        despertar_camara()
    except Exception as e:
        print(f"cámara: {e}", flush=True)
    if st == "paused":  # por nosotros o por el usuario: no se puntúa
        reiniciar_tiempos(estado, ahora)
        if not estado.get("pausado_por_vigia") and not estado.get("pausa_avisada"):
            estado["pausa_avisada"] = True
            avisar(f"⏸ En pausa: {Path(estado['archivo'] or '').stem}", "No la pausó el vigía: ¿fin de filamento, detección "
                   "de la U1 o pausa manual? Si hubo choque, G28 X Y antes de reanudar.", 4, ("pause_button", "printer"))
        return
    estado["pausa_avisada"] = False
    if estado.get("pausado_por_vigia"):  # estaba pausada por el vigía y alguien la reanudó → falsa alarma
        estado["pausado_por_vigia"] = False
        estado["falsas_alarmas"] += 1
        estado["silencio_hasta"] = time.time() + 900
        avisar("Vigía: reanudada", "La anoté como falsa alarma; no vuelvo a pausar este trabajo por 15 min.",
               2, ("eyes", "printer"))

    job = estado["job_id"]
    capa = (ps.get("info") or {}).get("current_layer") or 0
    hora = time.strftime("%H%M%S")
    nombre_trabajo = Path(estado["archivo"] or "").stem
    # telemetría de Klipper: no depende de la cámara
    accion = ""
    problemas = telemetria(estado, todo)
    if problemas:
        estado["problemas_telemetria"] = estado.get("problemas_telemetria", 0) + 1
        accion = actuar(estado, f"{nombre_trabajo}: problema en la impresora", "Capa %d. %s." % (capa, "; ".join(problemas)),
                        pausar=True)
        if accion:
            print(f"[telemetría] {accion}: {problemas}", flush=True)
            if accion == "pausa":
                return
    foto = FOTOS / job / f"{hora}_c{capa}.jpg"
    if FOTO_PRUEBA and capa >= 2:  # prueba: con la pieza ya imprimiéndose, no durante el arranque
        foto.write_bytes(Path(FOTO_PRUEBA).read_bytes())
    else:
        foto.write_bytes(http("GET", MOON + "/server/files/camera/monitor.jpg", timeout=10, crudo=True))
    # primeras capas: cambio brusco en la cama entre fotos seguidas (el modelo no ve ahí)
    import io
    global _PREVIAS
    cambio = None
    actual = foto.read_bytes()
    ahora = time.time()
    # en memoria: la foto puede borrarse por la retención. Se compara con la de hace ~SEPARACION_S segundos.
    _PREVIAS = [x for x in _PREVIAS if x[0] == job and ahora - x[1] <= SEPARACION_S * 1.5]
    viejas = [x for x in _PREVIAS if ahora - x[1] >= SEPARACION_S]
    previa = (job, viejas[-1][2]) if viejas else None
    if 1 <= capa <= PRIMERAS_CAPAS and previa:
        cambio = cambio_cama(io.BytesIO(previa[1]), io.BytesIO(actual))
        if cambio is not None and cambio > UMBRAL_CAMBIO:
            estado["racha_cambio"] = estado.get("racha_cambio", 0) + 1
            estado["max_cambio"] = max(estado.get("max_cambio", 0.0), cambio)
            if estado["racha_cambio"] >= 2:
                enlace = f"{PUBLICA}/f/{job}/{urllib.parse.quote(foto.name)}"
                accion = actuar(estado, f"{nombre_trabajo}: algo cambió en la cama (capa {capa})",
                                f"Cambio {cambio:.2f} (umbral {UMBRAL_CAMBIO}) dos fotos seguidas en las primeras capas: "
                                f"¿pieza despegada, rulos, bollo arrastrado? Foto: {enlace}", foto=foto,
                                pausar=MODO_PRIMERAS == "pausar") or accion
                estado["racha_cambio"] = 0
                if accion == "pausa":
                    return
        else:
            estado["racha_cambio"] = 0
    _PREVIAS.append((job, ahora, actual))
    p, dets = puntuar(f"{PROPIA}/f/{job}/{foto.name}")
    pred = estado["pred"]
    actualizar(pred, p)
    nv = nivel(pred)
    estado["max_p"] = max(estado["max_p"], p)
    if nv == "aviso":
        estado["avisos"] += 1
    if nv == "falla":
        estado["fallas"] += 1
        estado["fotos_falla"] = (estado["fotos_falla"] + [foto.name])[-20:]
        enlace = f"{PUBLICA}/f/{job}/{urllib.parse.quote(foto.name)}"
        if MODO == "pausar" and time.time() >= estado["silencio_hasta"]:
            gcode("SET_IDLE_TIMEOUT TIMEOUT=3600")
            http("POST", MOON + "/printer/print/pause", timeout=30)
            estado["pausado_por_vigia"] = True
            estado["pausas"] += 1
            accion = "pausa"
            avisar(f"⛔ Pausada por el vigía: {Path(estado['archivo'] or '').stem}",
                   f"Capa {capa}. p={p:.2f} (media {pred['ewm_mean']:.2f}). Revisá y reanudá o cancelá desde "
                   f"Fluidd: tenés 1 h antes de que se apaguen los motores. Foto: {enlace}",
                   5, ("rotating_light", "printer"), foto=foto)
        elif time.time() - estado["ultimo_aviso"] >= 900:
            estado["ultimo_aviso"] = time.time()
            accion = "aviso"
            avisar(f"⚠ Posible falla: {Path(estado['archivo'] or '').stem}",
                   f"Capa {capa}. p={p:.2f} (media {pred['ewm_mean']:.2f}). "
                   + ("Modo observación: no pausé. " if MODO != "pausar" else "En silencio tras una falsa alarma. ")
                   + f"Foto: {enlace}", 4, ("warning", "printer"), foto=foto)
    # fotos: una por minuto, todas las que no son "ok", las de p > GUARDAR_DESDE_P y las de cambio brusco
    minuto = hora[:4]
    importante = p > GUARDAR_DESDE_P or (cambio is not None and cambio > UMBRAL_CAMBIO) or capa <= 2
    if nv == "ok" and not importante and minuto == estado["ultima_foto_min"]:
        foto.unlink(missing_ok=True)
        nombre = ""
    else:
        estado["ultima_foto_min"] = minuto
        nombre = foto.name
    registrar(job, [time.strftime("%Y-%m-%d %H:%M:%S"), capa, f"{p:.3f}", f"{pred['ewm_mean']:.3f}",
                    f"{pred['rolling_mean_short']:.3f}", f"{pred['rolling_mean_long']:.3f}", nv, accion, nombre])
    if pred["lifetime_frame_num"] % 30 == 0:
        resumir(estado)


def servicio():
    FOTOS.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=servir, daemon=True).start()
    estado = leer_estado()
    print(f"vigía: Moonraker {MOON}, ml_api {ML}, modo {MODO}, sensibilidad {SENSIBILIDAD}, "
          f"ntfy {'sí' if NTFY_TOKEN else 'NO'}{', FOTO_PRUEBA=' + FOTO_PRUEBA if FOTO_PRUEBA else ''}", flush=True)
    ultimo_error = None
    while True:
        t0 = time.time()
        try:
            paso(estado)
            guardar(estado)
            ultimo_error = None
        except Exception as e:  # impresora apagada, ml_api reiniciando, red: reintentar sin llenar el log
            if str(e) != ultimo_error:
                print(f"error: {e}", flush=True)
                ultimo_error = str(e)
        time.sleep(max(1, INTERVALO - (time.time() - t0)))


# --- herramientas ------------------------------------------------------------------------------------------------

def fotos_de(carpeta):
    return sorted(p for p in Path(carpeta).rglob("*") if p.suffix.lower() in (".jpg", ".jpeg", ".png"))


def url_ref(p):
    return f"{PROPIA}/r/{urllib.parse.quote(str(Path(p).resolve().relative_to(REFS.resolve())).replace(os.sep, '/'))}"


def calibrar(carpeta):
    """Puntúa cada referencia y compara las de falla con las ok (el umbral de Obico por foto ronda 0,4–0,8)."""
    grupos = {}
    for f in fotos_de(carpeta):
        p, dets = puntuar(url_ref(f))
        grupo = f.parent.name
        grupos.setdefault(grupo, []).append(p)
        print(f"{grupo:6} p={p:5.2f}  detecciones={len(dets):2d}  máx={max((d[1] for d in dets), default=0):.2f}  {f.name}")
    for g, ps in grupos.items():
        print(f"== {g}: n={len(ps)}  mín {min(ps):.2f}  media {sum(ps) / len(ps):.2f}  máx {max(ps):.2f}")
    if "falla" in grupos and "ok" in grupos:
        sep = min(grupos["falla"]) - max(grupos["ok"])
        print(f"separación (mín falla − máx ok): {sep:+.2f} → {'separa' if sep > 0 else 'NO separa'}")


def ensayo(ok=40, malas=12):
    """Sin impresora: ok fotos sanas (rotando referencias/ok) y después la falla real repetida, por el modelo real y
    la predicción. Al llegar a "falla" manda el aviso real de modo observación con la foto. No toca la U1."""
    sanas, fallas = fotos_de(REFS / "ok"), fotos_de(REFS / "falla")
    seq = [sanas[i % len(sanas)] for i in range(ok)] + [fallas[i % len(fallas)] for i in range(malas)]
    pred, avisado = nueva_prediccion(), False
    for i, f in enumerate(seq):
        p, dets = puntuar(url_ref(f))
        actualizar(pred, p)
        nv = nivel(pred)
        if i >= ok - 2 or nv != "ok":
            print(f"{i + 1:3d} {f.parent.name:5} p={p:4.2f} ewm={pred['ewm_mean']:4.2f} → {nv}", flush=True)
        if nv == "falla" and not avisado:
            avisado = True
            seg = (i + 1 - ok) * INTERVALO
            avisar("🧪 Ensayo del vigía: falla reconocida",
                   f"La foto real de la base mala (3/10) llegó a FALLA a los {seg} s de empezar (foto {i + 1 - ok}), "
                   f"tras {ok} fotos sanas. p={p:.2f}, media {pred['ewm_mean']:.2f}. En MODO=pausar acá se pausaba.",
                   3, ("test_tube", "printer"), foto=f)
    print("RESULTADO:", "reconoció la falla y avisó" if avisado else "NO llegó a falla", flush=True)


def simular(carpeta):
    pred = nueva_prediccion()
    for f in fotos_de(carpeta):
        p, _ = puntuar(url_ref(f))
        actualizar(pred, p)
        print(f"{pred['current_frame_num']:4d} p={p:5.2f} ewm={pred['ewm_mean']:5.2f} → {nivel(pred):5}  {f.name}")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("calibrar", "simular", "ensayo"):
        PROPIA = PROPIA.rsplit(":", 1)[0] + ":8081"  # el servicio ya usa el 8080 en este contenedor
        threading.Thread(target=servir, args=(8081,), daemon=True).start()
        time.sleep(0.5)
        if sys.argv[1] == "ensayo":
            ensayo()
        else:
            (calibrar if sys.argv[1] == "calibrar" else simular)(sys.argv[2])
    else:
        servicio()
