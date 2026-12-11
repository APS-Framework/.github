"""Tests de check_mcp_sections.py. Uso: python -m unittest discover -s .github/scripts/mcp"""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

import check_mcp_sections as checker


def run(files: dict[str, str | bytes], tools: list[dict], warn_kb: int = 30, max_kb: int = 50) -> checker.Report:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for rel, content in files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                path.write_bytes(content)
            else:
                path.write_text(content, encoding="utf-8")
        manifest = root / "mcp-manifest.json"
        manifest.write_text(json.dumps({"tools": tools}), encoding="utf-8")
        report = checker.Report(in_actions=False)
        checker.check(manifest, warn_kb * 1024, max_kb * 1024, report)
        return report


def section(*files: str) -> list[dict]:
    return [{"name": "s", "description": "d", "files": list(files)}]


class CheckMcpSectionsTests(unittest.TestCase):
    def test_clean_section_passes(self):
        report = run({"docs/a.md": "# Reglas\nTexto de negocio sin datos.\n"}, section("docs/a.md"))
        self.assertEqual(report.errors, [])
        self.assertEqual(report.warnings, [])

    def test_size_warns_above_30_kb_and_fails_above_50_kb(self):
        warn = run({"a.md": "x" * 31 * 1024}, section("a.md"))
        self.assertEqual(warn.errors, [])
        self.assertEqual(len(warn.warnings), 1)
        fail = run({"a.md": "x" * 30 * 1024, "b.md": "x" * 21 * 1024}, section("a.md", "b.md"))
        self.assertEqual(len(fail.errors), 1, "cuenta la sección entera, no cada fichero")

    def test_security_path_and_marker_fail(self):
        self.assertTrue(run({"docs/seguridad.md": "x"}, section("docs/seguridad.md")).errors)
        self.assertTrue(run({"docs/seguridad/x.md": "x"}, section("docs/seguridad/x.md")).errors)
        self.assertTrue(run({"a.md": "<!-- seguridad:archivo -->\n"}, section("a.md")).errors)

    def test_missing_file_fails(self):
        self.assertTrue(run({}, section("no-existe.md")).errors)

    def test_secrets_fail(self):
        samples = [
            "token ghp_" + "a" * 36,
            "Endpoint=sb://x.servicebus.windows.net/;SharedAccessKeyName=r;SharedAccessKey=abcdefghijklmnop",
            "DefaultEndpointsProtocol=https;AccountName=a;AccountKey=QWERTYUIOPASDFGH==",
            "https://a.blob.core.windows.net/c?sv=2020&sig=abcdefghijklmnopqrstuvwxyz123",
            "-----BEGIN RSA PRIVATE KEY-----",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmno",
            "Ocp-Apim-Subscription-Key: 0123456789abcdef0123456789abcdef",
        ]
        for sample in samples:
            with self.subTest(sample=sample[:20]):
                self.assertTrue(run({"a.md": sample}, section("a.md")).errors)

    def test_secret_names_are_allowed(self):
        text = "La clave va en `MCP_TOKEN_KEYS` y la cadena en `AppConfig:Connection` (Key Vault).\nPassword=<secreto>\n"
        self.assertEqual(run({"a.md": text}, section("a.md")).errors, [])

    def test_personal_data_fails(self):
        for sample in ["contacto: pasajero.real@gmail.com", "tarjeta 4111 1111 1111 1111", "billete 0751234567890"]:
            with self.subTest(sample=sample):
                self.assertTrue(run({"a.md": sample}, section("a.md")).errors)

    def test_examples_and_non_personal_numbers_are_allowed(self):
        text = (
            "Ejemplo: agente@example.com\n"
            "Pedido 1234567890123\n"  # 13 cifras que no pasan Luhn
            "Correo real de ejemplo maria@flylevel.com mcp-check: ignorar\n"
        )
        self.assertEqual(run({"a.md": text}, section("a.md")).errors, [])


def browse_section(*paths) -> list[dict]:
    return [{"name": "wsdl", "description": "d", "browse": list(paths)}]


class BrowseSectionTests(unittest.TestCase):
    def test_browse_contracts_are_not_measured_nor_scanned(self):
        files = {
            "contratos/A.wsdl": "<x>pasajero.real@gmail.com</x>\n" + "x" * 60 * 1024,
            "contratos/sub/B.xsd": "<y>pasajero.real@gmail.com</y>\n",
        }
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            report = run(files, browse_section("contratos/"))
        self.assertEqual(report.errors, [])
        self.assertEqual(report.warnings, [])
        self.assertIn("consultable bajo demanda (browse); 0 ficheros revisados", out.getvalue())

    def test_browse_documents_are_scanned_but_not_measured(self):
        files = {"fichas/RES/Op.md": "# Op\n" + "x" * 60 * 1024, "fichas/TKT/Otra.md": "contacto: pasajero.real@gmail.com\n"}
        report = run(files, browse_section("fichas"))
        self.assertEqual(report.warnings, [], "no se mide el tamaño")
        self.assertEqual(len(report.errors), 1)
        self.assertIn("dato personal", report.errors[0])

    def test_browse_documents_already_scanned_by_another_section_are_scanned_once(self):
        files = {"fichas/A.md": "contacto: pasajero.real@gmail.com\n"}
        tools = [{"name": "s", "description": "d", "files": ["fichas/A.md"]}, *browse_section("fichas")]
        self.assertEqual(len(run(files, tools).errors), 1)

    def test_browse_symlink_out_of_the_repo_fails(self):
        with tempfile.TemporaryDirectory() as outside_dir:
            outside = Path(outside_dir)
            (outside / "contract.wsdl").write_text("<x/>", encoding="utf-8")
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                try:
                    (root / "external").symlink_to(outside, target_is_directory=True)
                    (root / "contract.wsdl").symlink_to(outside / "contract.wsdl")
                except OSError:
                    self.skipTest("el sistema no permite crear enlaces simbólicos")
                for browse in (["external"], ["contract.wsdl"]):
                    with self.subTest(browse=browse):
                        manifest = root / "mcp-manifest.json"
                        manifest.write_text(json.dumps({"tools": browse_section(*browse)}), encoding="utf-8")
                        report = checker.Report(in_actions=False)
                        checker.check(manifest, 30 * 1024, 50 * 1024, report)
                        self.assertTrue(any("sale del repo" in e for e in report.errors), report.errors)

    def test_browse_skips_symlinked_files_inside_the_folder(self):
        with tempfile.TemporaryDirectory() as outside_dir:
            secret = Path(outside_dir) / "otro.md"
            secret.write_text("contacto: pasajero.real@gmail.com\n", encoding="utf-8")
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "fichas").mkdir()
                (root / "fichas" / "A.md").write_text("ok\n", encoding="utf-8")
                try:
                    (root / "fichas" / "enlace.md").symlink_to(secret)
                except OSError:
                    self.skipTest("el sistema no permite crear enlaces simbólicos")
                self.assertEqual([rel for rel, _ in checker.browse_files(root, "fichas")], ["fichas/A.md"])

    def test_browse_security_file_inside_a_folder_fails(self):
        files = {"fichas/seguridad.md": "x", "fichas/A.md": "x"}
        self.assertTrue(run(files, browse_section("fichas")).errors)

    def test_browse_accepts_files_and_folders(self):
        files = {"contratos/A.wsdl": "<x/>", "contratos/B.xsd": "<y/>"}
        self.assertEqual(run(files, browse_section("contratos", "contratos/B.xsd")).errors, [])

    def test_browse_missing_path_fails(self):
        self.assertTrue(run({"contratos/A.wsdl": "<x/>"}, browse_section("no-existe/")).errors)

    def test_browse_parent_or_absolute_path_fails(self):
        files = {"contratos/A.wsdl": "<x/>"}
        for path in ["contratos/../contratos/", "../fuera/", "/etc/", "C:/Windows/", "./"]:
            with self.subTest(path=path):
                self.assertTrue(run(files, browse_section(path)).errors)

    def test_browse_and_files_together_fail(self):
        files = {"contratos/A.wsdl": "<x/>"}
        tools = [{"name": "wsdl", "description": "d", "browse": ["contratos/"], "files": ["contratos/A.wsdl"]}]
        self.assertTrue(run(files, tools).errors)

    def test_browse_must_be_a_list_of_paths(self):
        files = {"contratos/A.wsdl": "<x/>"}
        for browse in ["contratos/", [], [3]]:
            with self.subTest(browse=browse):
                tools = [{"name": "wsdl", "description": "d", "browse": browse}]
                self.assertTrue(run(files, tools).errors)


class AreaDescriptionTests(unittest.TestCase):
    def test_matches_the_server_format(self):
        manifest = {
            "name": "CS.Example",
            "description": "Ejemplo.",
            "tools": [
                {"name": "api", "description": "usar la API.", "files": ["a.md"]},
                {"name": "wsdl", "description": "contratos.", "browse": ["contratos/"]},
            ],
        }
        self.assertEqual(
            checker.area_description(manifest),
            "[CS.Example] Ejemplo.\n"
            "Elige la sección con el parámetro `section`:\n"
            "- api: usar la API.\n"
            "- wsdl: contratos.\n"
            "Consultables (wsdl): sin `file` dan un índice; después usa `file`+`query` (operación o tipo) o "
            "`file`+`page`.",
        )

    def test_short_description_does_not_warn(self):
        self.assertEqual(run({"a.md": "x"}, section("a.md")).warnings, [])

    def test_long_description_warns_without_failing(self):
        files = {f"docs/{i}.md": "x" for i in range(40)}
        tools = [
            {"name": f"ops_docs_seccion_{i}", "description": "consultar y modificar reservas de ejemplo.", "files": [f"docs/{i}.md"]}
            for i in range(40)
        ]
        report = run(files, tools)
        self.assertEqual(report.errors, [])
        self.assertEqual(len(report.warnings), 1)
        self.assertIn("con 40 secciones (máximo 2048)", report.warnings[0])


if __name__ == "__main__":
    unittest.main()


class HygieneTests(unittest.TestCase):
    def test_relative_links_must_resolve_inside_the_repo(self):
        ok = run({"docs/a.md": "[b](b.md) [c](../README.md#uso) [web](https://x.org) [ancla](#t)\n",
                  "docs/b.md": "x", "README.md": "x"}, section("docs/a.md"))
        self.assertEqual(ok.errors, [])
        self.assertTrue(run({"docs/a.md": "[x](no.md)\n"}, section("docs/a.md")).errors)
        self.assertTrue(run({"docs/a.md": "[x](../../otro-repo/a.md)\n"}, section("docs/a.md")).errors)

    def test_links_with_parentheses_spaces_and_code_are_handled(self):
        files = {"docs/a.md": "[d](f%20(1).md)\n`[x](no.md)`\n```\n[x](no.md)\n```\n", "docs/f (1).md": "x"}
        self.assertEqual(run(files, section("docs/a.md")).errors, [])

    def test_links_are_only_checked_in_markdown(self):
        self.assertEqual(run({"a.cs": "// [x](no.md)\n"}, section("a.cs")).errors, [])

    def test_machine_paths_fail(self):
        for sample in ["C:\\Users\\ana\\repo", "c:/Proyectos/x", "/Users/ana/repo", "/home/ana/x", "en el scratchpad"]:
            with self.subTest(sample=sample):
                self.assertTrue(run({"a.md": sample + "\n"}, section("a.md")).errors)
        self.assertEqual(run({"a.md": "./tools/x.ps1 -Spec ./spec.json\n/home/ \n"}, section("a.md")).errors, [])
        self.assertEqual(run({"a.md": "C:\\Users\\x mcp-check: ignorar\n"}, section("a.md")).errors, [])

    def test_invalid_utf8_and_mojibake_fail(self):
        self.assertTrue(run({"a.cs": "// c\u00f3digo".encode("cp1252")}, section("a.cs")).errors)
        self.assertTrue(run({"a.md": "c\u00c3\u00b3digo\n"}, section("a.md")).errors)
        self.assertEqual(run({"a.md": "c\u00f3digo S\u00e3o\n"}, section("a.md")).errors, [])

    def test_bom_warns_only_in_markdown(self):
        bom = "\ufeff# T\n".encode("utf-8")
        md = run({"a.md": bom}, section("a.md"))
        self.assertEqual(md.errors, [])
        self.assertEqual(len(md.warnings), 1)
        self.assertEqual(run({"a.cs": bom}, section("a.cs")).warnings, [])

    def test_placeholder_email_domains_are_allowed(self):
        for sample in ["noreply@tudominio.com", "x@yourdomain.com", "a@sub.example.net"]:
            with self.subTest(sample=sample):
                self.assertEqual(run({"a.md": sample + "\n"}, section("a.md")).errors, [])
