"""Chequeo de la cola: audita cada gcode que puede llegar a imprimirse en la U1 y avisa por ntfy si hay un ERROR.

Cada INTERVALO s mira en Moonraker la cola de trabajos y los gcodes subidos o cambiados desde que arrancó; baja cada
archivo nuevo (o cambiado), corre `calidad.auditar_gcode` (los bugs del slicer en la U1: torre «No sparse layers»
que baja la boquilla sobre la pieza, viaje final a ras, cooldown bajo min_extrude_temp, ventilador a mitad de capa)
y, si hay algún ERROR, manda un aviso por archivo y versión. Solo lee: nunca mueve, pausa ni borra nada.

Variables: MOONRAKER_URL (http://u1.local:7125), NTFY_URL (https://ntfy.sh/<tema>), NTFY_TOKEN (opcional),
INTERVALO (120), ESTADO (queue_watch.json).
Uso: python queue_watch.py            servicio
     python queue_watch.py una-vez    una pasada y sale (imprime lo que encontró)
"""
import json
import os
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import calidad  # noqa: E402

MOON = os.environ.get("MOONRAKER_URL", "http://u1.local:7125").rstrip("/")
NTFY = os.environ.get("NTFY_URL", "")
NTFY_TOKEN = os.environ.get("NTFY_TOKEN", "")
INTERVALO = int(os.environ.get("INTERVALO", "120"))
ESTADO = Path(os.environ.get("ESTADO", "queue_watch.json"))


def _get(ruta):
    with urllib.request.urlopen(MOON + ruta, timeout=30) as r:
        return json.load(r)["result"]


def a_revisar(desde):
    """{nombre: modificado} de la cola y de los gcodes subidos después de `desde`."""
    archivos = {f["path"]: f["modified"] for f in _get("/server/files/list?root=gcodes")}
    nombres = {j["filename"] for j in _get("/server/job_queue/status").get("queued_jobs", [])}
    nombres |= {n for n, m in archivos.items() if m >= desde and n.lower().endswith(".gcode")}
    return {n: archivos[n] for n in nombres if n in archivos}


def auditar(nombre):
    with tempfile.TemporaryDirectory() as d:
        destino = Path(d) / "a.gcode"
        url = MOON + "/server/files/gcodes/" + urllib.parse.quote(nombre)
        with urllib.request.urlopen(url, timeout=300) as r, open(destino, "wb") as f:
            while bloque := r.read(1 << 20):
                f.write(bloque)
        return calidad.auditar_gcode(str(destino), avisar=lambda *_: None)


def avisar(titulo, mensaje):
    if not NTFY:
        return
    req = urllib.request.Request(NTFY, data=mensaje.encode(), method="POST",
                                 headers={"Title": titulo.encode("utf-8").decode("latin-1", "ignore"),
                                          "Priority": "4", "Tags": "warning,printer"})
    if NTFY_TOKEN:
        req.add_header("Authorization", f"Bearer {NTFY_TOKEN}")
    urllib.request.urlopen(req, timeout=15).close()


def pasada(estado):
    hallados = {}
    for nombre, mod in sorted(a_revisar(estado["desde"]).items()):
        clave = f"{nombre}|{mod}"
        if clave in estado["avisados"]:
            continue
        errores = [h for h in auditar(nombre) if h.nivel == "ERROR"]
        estado["avisados"][clave] = len(errores)
        if errores:
            hallados[nombre] = errores
            avisar(f"Gcode con {len(errores)} error(es): {nombre}",
                   "\n".join(f"- {h.clave}: {h.msg}" for h in errores)[:3500])
    return hallados


def main():
    estado = json.loads(ESTADO.read_text()) if ESTADO.exists() else {"desde": time.time() - 86400, "avisados": {}}
    while True:
        try:
            for n, errores in pasada(estado).items():
                print(n, [h.clave for h in errores], flush=True)
            ESTADO.write_text(json.dumps(estado))
        except OSError as e:   # impresora apagada o sin red: se reintenta
            print("sin Moonraker:", e, flush=True)
        if sys.argv[1:] == ["una-vez"]:
            return
        time.sleep(INTERVALO)


if __name__ == "__main__":
    main()
