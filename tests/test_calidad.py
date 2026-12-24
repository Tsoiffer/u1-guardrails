"""Tests de la auditoría de gcode con gcodes sintéticos: python -m unittest discover -s tests"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gcode_audit"))


class VentiladorAdelantado(unittest.TestCase):
    """u1-klipper#18: el firmware adelanta ~4 s el ventilador de capa. Solo importa a mitad de capa con impresión después."""

    def _gcode(self, cuerpo):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".gcode", delete=False, encoding="utf-8") as f:
            f.write(cuerpo)
        return f.name

    def test_puente_con_otro_ventilador_avisa(self):
        import calidad
        p = self._gcode("M106 S64\n;LAYER_CHANGE\nG1 X1 Y1 E1\nG1 X2 Y1 E1\n;TYPE:Bridge\nM106 S255\nG1 X9 Y1 E1\n"
                        "M106 S64\nG1 X9 Y5 E1\n")
        cambios = calidad.ventilador_a_mitad_de_capa(p)
        self.assertEqual(cambios, [(1, 64, 255), (1, 255, 64)])
        self.assertEqual(len(calidad.reglas_ventilador(cambios)), 1)

    def test_cambios_al_cierre_de_capa_tras_herramienta_o_auxiliar_no_avisan(self):
        import calidad
        p = self._gcode("M106 S0\n;LAYER_CHANGE\nG1 X1 Y1 E1\nM106 S255\n;LAYER_CHANGE\nT1\nM106 S100\nG1 X1 Y1 E1\n"
                        "M106 P2 S0\nG1 X3 Y1 E1\nM107\n")
        self.assertEqual(calidad.ventilador_a_mitad_de_capa(p), [])


class ViajeFinalTorre(unittest.TestCase):
    BASE = (";LAYER_CHANGE\n;Z:12\nG1 Z12 F600\nG1 X132.5 Y137.7 E0.5\n; CP TOOLCHANGE UNLOAD\n"
            "%s;TYPE:Prime tower\nG1 E1.5\n")

    def _gcode(self, cuerpo):
        import tempfile
        f = tempfile.NamedTemporaryFile("w", suffix=".gcode", delete=False)
        f.write(self.BASE % cuerpo)
        f.close()
        return f.name

    def test_viaje_a_ras_avisa(self):
        import calidad
        p = self._gcode("G1 X18 Y140 F42000\nG1 E-1.5\n")
        self.assertEqual(len(calidad.reglas_viaje_final(p)), 1)

    def test_viaje_con_levante_no_avisa(self):
        import calidad
        p = self._gcode("G1 X130 Y137 Z12.4 F42000\nG1 X18 Y140 Z12.4 F42000\nG1 Z12\n")
        self.assertEqual(calidad.reglas_viaje_final(p), [])


class TorreSinCapasEsparcidas(unittest.TestCase):
    def test_no_sparse_layers_es_error(self):
        import calidad
        h = [x for x in calidad.reglas({"wipe_tower_no_sparse_layers": "1", "printer_settings_id": "U1"})
             if x.clave == "wipe_tower_no_sparse_layers"]
        self.assertEqual(len(h), 1)
        self.assertEqual(h[0].nivel, "ERROR")

    def test_desactivado_no_avisa(self):
        import calidad
        h = calidad.reglas({"wipe_tower_no_sparse_layers": "0", "printer_settings_id": "U1"})
        self.assertFalse(any(x.clave == "wipe_tower_no_sparse_layers" for x in h))


class TorreBajoPieza(unittest.TestCase):
    def _gcode(self, cuerpo):
        import tempfile
        f = tempfile.NamedTemporaryFile("w", suffix=".gcode", delete=False)
        f.write(cuerpo)
        f.close()
        return f.name

    def test_cabeza_baja_a_la_torre_avisa(self):
        import calidad
        p = self._gcode(";LAYER_CHANGE\n;Z:37.85\nG1 Z37.85\n; CP TOOLCHANGE UNLOAD\nG1 Z.2 F600\nG1 X20 Y20\n")
        h = calidad.reglas_torre_bajo_pieza(p)
        self.assertEqual(len(h), 1)
        self.assertEqual(h[0].nivel, "ERROR")

    def test_capas_y_levantes_normales_no_avisan(self):
        import calidad
        p = self._gcode(";LAYER_CHANGE\n;Z:10\nG1 Z10.4\nG1 Z10\n;LAYER_CHANGE\n;Z:10.2\nG1 Z10.6\nG1 Z10.2\n")
        self.assertEqual(calidad.reglas_torre_bajo_pieza(p), [])

    def test_auditar_gcode_devuelve_hallazgos_sin_duplicar(self):
        import calidad   # lo usa queue_watch.py sobre la cola: un ERROR por la torre (no dos) y el cooldown real
        p = self._gcode(";LAYER_CHANGE\n;Z:37.85\nG1 Z37.85\nM104 S70 T0 ;cooldown\n; CP TOOLCHANGE UNLOAD\nG1 Z.2 F600\n"
                        "G1 X20 Y20\n; CONFIG_BLOCK_START\n; wipe_tower_no_sparse_layers = 1\n; enable_prime_tower = 1\n"
                        "; CONFIG_BLOCK_END\n")
        claves = [x.clave for x in calidad.auditar_gcode(p, avisar=lambda *_: None) if x.nivel == "ERROR"]
        self.assertIn("cooldown", claves)
        self.assertIn("enable_prime_tower/no_sparse_layers", claves)
        self.assertNotIn("wipe_tower_no_sparse_layers", claves)

    def test_levante_relativo_del_cambio_de_cabezal_no_avisa(self):
        import calidad   # así sube la U1 al cambiar de cabezal (vaquita AC, capa 32): no es bajar a Z1.5
        p = self._gcode(";LAYER_CHANGE\n;Z:6.6\nG1 Z6.6\n; Change Tool1 -> Tool2\nG91\nG1 Z1.5 F1800\nG90\nG1 X20 Y20\n")
        self.assertEqual(calidad.reglas_torre_bajo_pieza(p), [])


class Vigilancia(unittest.TestCase):
    def test_plan_desde_gcode(self):
        import tempfile
        import risk_plan
        g = "\n".join([";LAYER_CHANGE", ";Z:0.2", "M73 P0 R30", "T0", ";TYPE:Outer wall", "G1 X10 Y10 E1",
                       ";LAYER_CHANGE", ";Z:0.4", "M73 P10 R25", "M106 S100", ";TYPE:Bridge", "G1 X10 Y10", "G1 X60 Y10 E2",
                       ";LAYER_CHANGE", ";Z:0.6", "M73 P20 R20", "T1", "G1 X70 Y10 E1", ""])
        with tempfile.NamedTemporaryFile("w", suffix=".gcode", delete=False, encoding="utf-8") as f:
            f.write(g)
        p = risk_plan.plan(f.name)
        self.assertEqual(p["capas"], 3)
        self.assertEqual(p["fan_on"], 2)
        self.assertIn("puente de 50 mm", p["riesgo"][2])
        self.assertEqual(p["esperado"][1], 5)


if __name__ == "__main__":
    unittest.main()
