"""Pruebas de la telemetría del vigía, sin impresora ni red: python -m unittest test_vigia"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import vigia


def st(capa=5, fil=100.0, pos=(10, 10), temp=220, estado="printing"):
    return {"print_stats": {"state": estado, "filament_used": fil, "info": {"current_layer": capa}},
            "toolhead": {"extruder": "extruder", "position": [*pos, 1, 0]}, "extruder": {"temperature": temp, "target": 220},
            "virtual_sdcard": {"progress": 0.5}, "heater_bed": {"temperature": 65}}


class Telemetria(unittest.TestCase):
    def correr(self, pasos, dt=30):
        estado, problemas, t = {}, [], 1000.0
        for s in pasos:
            with mock.patch.object(vigia.time, "time", lambda: t):
                problemas = vigia.telemetria(estado, s)
            t += dt
        return problemas

    def test_capa_trabada_con_cabezal_quieto(self):
        p = self.correr([st(fil=100 + 2 * i) for i in range(30)])
        self.assertTrue(any("trabada" in x for x in p))

    def test_planchado_largo_no_es_capa_trabada(self):
        p = self.correr([st(fil=100 + 2 * i, pos=(10 + i % 7 * 5, 20)) for i in range(40)])
        self.assertEqual(p, [])

    def test_atasco_sin_extruir(self):
        p = self.correr([st(pos=(10 + i % 7 * 5, 20)) for i in range(10)])
        self.assertTrue(any("no extruye" in x for x in p))

    def test_temperatura(self):
        p = self.correr([st(temp=195, fil=100 + 2 * i, pos=(10 + i % 7 * 5, 20)) for i in range(4)])
        self.assertTrue(any("objetivo" in x for x in p))


class Paso(unittest.TestCase):
    """paso() con Moonraker simulado: pausas ajenas, huecos y errores."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.avisos = []
        for parche in (mock.patch.object(vigia, "FOTOS", Path(self.tmp.name)),
                       mock.patch.object(vigia, "ESTADO", Path(self.tmp.name) / "estado.json"),
                       mock.patch.object(vigia, "despertar_camara", lambda: None),
                       mock.patch.object(vigia, "podar", lambda: None),
                       mock.patch.object(vigia, "avisar", lambda t, m, *a, **k: self.avisos.append(t + " " + m))):
            parche.start()
            self.addCleanup(parche.stop)
        self.addCleanup(self.tmp.cleanup)

    def estado(self):
        (Path(self.tmp.name) / "J").mkdir()
        return {"job_id": "J", "archivo": "cola/a.gcode", "pausado_por_vigia": False, "max_p": 0.0, "avisos": 0,
                "fallas": 0, "pausas": 0}

    def paso(self, estado, s, t):
        def moon(path, **_):
            return {"status": s} if "objects" in path else {"jobs": [{"job_id": "J"}]}
        with mock.patch.object(vigia, "moon", moon), mock.patch.object(vigia.time, "time", lambda: t):
            vigia.paso(estado)

    def test_pausa_ajena_avisa_una_vez_y_no_deja_atasco(self):
        e = self.estado()
        s = st(estado="paused")
        self.paso(e, s, 1000)
        self.paso(e, s, 1010)
        self.assertEqual(sum("En pausa" in a for a in self.avisos), 1)
        self.assertEqual(e["t_fil"], 1010)

    def test_hueco_avisa_y_reinicia(self):
        e = self.estado()
        e.update(t_paso=1000, t_fil=1000, t_capa=1000)
        self.paso(e, st(estado="paused"), 5000)
        self.assertTrue(any("ciega" in a and "67 min" in a for a in self.avisos))
        self.assertEqual((e["huecos"], e["t_capa"]), (1, 5000))

    def test_error_de_klipper_avisa(self):
        e = self.estado()
        s = st(estado="error")
        s["print_stats"]["message"] = "MCU shutdown"
        self.paso(e, s, 1000)
        self.assertTrue(any("MCU shutdown" in a for a in self.avisos))

    def test_al_terminar_guarda_la_foto_final(self):
        e = self.estado()
        with mock.patch.object(vigia, "_PREVIAS", [("J", 990, b"vieja"), ("OTRO", 995, b"x"), ("J", 999, b"ultima")]):
            self.paso(e, st(estado="complete"), 1000)
        carpeta = Path(self.tmp.name) / "J"
        self.assertEqual((carpeta / "final.jpg").read_bytes(), b"ultima")
        self.assertIn('"final": "final.jpg"', (carpeta / "resumen.json").read_text(encoding="utf-8"))
        self.assertTrue(any("Terminó" in a for a in self.avisos))

    def test_cancelada_no_guarda_foto_final(self):
        e = self.estado()
        with mock.patch.object(vigia, "_PREVIAS", [("J", 999, b"ultima")]):
            self.paso(e, st(estado="cancelled"), 1000)
        self.assertFalse((Path(self.tmp.name) / "J" / "final.jpg").exists())

    def test_guarda_telemetria(self):
        e = self.estado()
        self.paso(e, st(estado="paused"), 1000)
        self.assertIn("220", (Path(self.tmp.name) / "J" / "telemetria.csv").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
