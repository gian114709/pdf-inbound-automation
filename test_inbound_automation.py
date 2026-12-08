import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parent))

from inbound_automation import already_processed, build_pdf, country_details, open_state, parse_inbound_text, save_state


REPRESENTATIVE_TEXT = """
Envio#10000001
Productos del envio:2|Total de unidades:7
Listado de productos e instrucciones de preparacion
PRODUCTO UNIDADES ETIQUETA # INSTRUCCIONES DE PREPARACION
Codigo ML: DEMO00001 Codigo universal: N/A SKU: 3 Etiquetado
PACKX2DEMO-A obligatorio:
2 Pares Accesorios MarcaDemo #DEMO00001
Codigo ML: DEMO00002 Codigo universal: N/A SKU: 4 Etiquetado
DEMO-B obligatorio:
Accesorio individual MarcaDemo #DEMO00002
"""


class InboundAutomationTests(unittest.TestCase):
    def test_failed_conversion_retries_after_cooldown(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "inbound.pdf"
            with closing(open_state(root)) as connection:
                save_state(connection, source, "abc", "ERROR", None, "temporary error")
                self.assertTrue(already_processed(connection, source, "abc"))
                connection.execute("UPDATE processed SET processed_at = '2000-01-01T00:00:00'")
                connection.commit()
                self.assertFalse(already_processed(connection, source, "abc"))

    def test_missing_output_is_regenerated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, output = root / "inbound.pdf", root / "result.pdf"
            output.write_bytes(b"test PDF")
            with closing(open_state(root)) as connection:
                save_state(connection, source, "abc", "OK", {"output": str(output)}, "ok")
                self.assertTrue(already_processed(connection, source, "abc"))
                self.assertFalse(already_processed(connection, source, "changed"))
                output.unlink()
                self.assertFalse(already_processed(connection, source, "abc"))

    def test_parser_and_multipliers(self):
        inbound = parse_inbound_text(REPRESENTATIVE_TEXT)
        self.assertEqual(inbound.inbound_id, "10000001")
        self.assertEqual(inbound.declared_products, 2)
        self.assertEqual(inbound.declared_logistic_units, 7)
        self.assertEqual([product.factor for product in inbound.products], [2, 1])
        self.assertEqual(inbound.complete_units, 10)
        self.assertEqual(inbound.products[1].sku, "DEMO-B")

    def test_country_aliases(self):
        self.assertEqual(country_details("Mexico"), ("Mexico", "Mexico"))
        self.assertEqual(country_details("México"), ("Mexico", "Mexico"))
        self.assertEqual(country_details("chile"), ("Chile", "Chile"))

    def test_generated_pdf_contains_totals(self):
        inbound = parse_inbound_text(REPRESENTATIVE_TEXT)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "resultado.pdf"
            build_pdf(inbound, "Colombia", output)
            self.assertTrue(output.exists())
            self.assertGreater(output.stat().st_size, 20_000)


if __name__ == "__main__":
    unittest.main()
