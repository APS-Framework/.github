"""Comprueba lo que el repo publica por el MCP aps-framework (las secciones de mcp-manifest.json).

Falla (exit 1) si:
  - una sección supera el tamaño máximo (por defecto 50 KB; aviso a partir de 30 KB);
  - una sección declara un fichero que no existe o publica algo de seguridad (ruta con un segmento
    «seguridad» o contenido con el marcador «seguridad:archivo»);
  - un fichero publicado contiene algo con forma de secreto (tokens, claves, cadenas de conexión) o de dato
    personal (emails, números de tarjeta o de billete);
  - una sección consultable bajo demanda (`browse`) declara una ruta que no existe, absoluta o con «..»,
    o declara a la vez `files` y `browse`;
  - un Markdown publicado enlaza (enlace relativo) a una ruta que no existe o que sale del repo;
  - un fichero publicado contiene una ruta de una máquina (`C:\\…`, `/Users/…`, `/home/…`, `AppData`, scratchpad);
  - un fichero publicado no es UTF-8 válido o tiene caracteres corruptos (`Ã©`, `â€`, `\ufffd`).

Avisa (sin fallar) si un Markdown publicado empieza por BOM, si una sección ocupa más de 30 KB o si la descripción de la tool del área (cabecera y una línea
`- nombre: descripción` por sección) pasa de 2.048 caracteres: el servidor la compacta a los nombres de las secciones o
a sus prefijos, y el agente deja de ver el «Úsala cuando…» de cada una.

Las secciones con `browse` no se miden: el servidor las sirve por fragmentos (índice, consulta o páginas), no enteras.
Sus ficheros se revisan como los demás salvo los contratos del proveedor (`.wsdl`, `.xsd`), que no se editan aquí. Una línea que contenga «mcp-check: ignorar» no se revisa (para ejemplos inventados). En
GitHub Actions los avisos y errores salen como anotaciones en la PR.

Se usa desde el workflow reutilizable `APS-Framework/.github/.github/workflows/mcp-sections-check.yml`.

Uso: python check_mcp_sections.py [--manifest mcp-manifest.json] [--warn-kb 30] [--max-kb 50]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath

# Contratos del proveedor servidos en secciones `browse`: no se editan aquí, así que no se revisan.
CONTRACT_EXTENSIONS = {".wsdl", ".xsd"}

SECURITY_MARKER = "seguridad:archivo"
IGNORE_MARKER = "mcp-check: ignorar"

# Dominios que pueden aparecer en ejemplos o como cuentas de servicio sin ser un dato personal.
ALLOWED_EMAIL_DOMAINS = {"example.com", "example.org", "example.net", "ejemplo.com"}
# Dominios de marcador de posición habituales en ejemplos («tudominio.com», «yourdomain.com»…).
PLACEHOLDER_EMAIL_DOMAIN = re.compile(
    r"(?i)^(?:[a-z0-9-]+\.)*(?:example|ejemplo|your-?domain|my-?domain|mi-?dominio|tu-?dominio|dominio|domain|company|empresa)\.[a-z]{2,}$"
)

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("token de GitHub", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})\b")),
    ("clave privada", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("cadena de conexión con clave", re.compile(r"(?i)\b(?:AccountKey|SharedAccessKey|Password|Pwd)\s*=\s*[^;\s`'\"<>{}]{8,}")),
    ("firma SAS", re.compile(r"(?i)[?&]sig=[A-Za-z0-9%+/=]{20,}")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("clave de API de Adyen", re.compile(r"\bAQE[A-Za-z0-9+/=_-]{40,}")),
    ("clave de suscripción", re.compile(r"(?i)(?:subscription-key|api[_-]?key)\s*[:=]\s*[`'\"]?[0-9a-f]{32}\b")),
]

EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
# 13 a 19 cifras seguidas (o en grupos de 4): candidatas a tarjeta; se confirman con Luhn.
CARD = re.compile(r"(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d-])")
# Número de billete completo: prefijo de aerolínea (3 cifras) + 10 cifras.
TICKET = re.compile(r"(?<!\d)(?:005|075)-?\d{10}(?!\d)")

# Rutas de una máquina concreta: no sirven a nadie más y filtran el usuario de quien escribió.
MACHINE_PATH = re.compile(
    r"(?i)(?<![A-Za-z0-9])[A-Z]:[\\/](?:Users|Proyectos|Repos|Projects|Documents and Settings|Temp)[\\/]"
    r"|(?<![\w.])/(?:Users|home)/[A-Za-z0-9._-]+/"
    r"|\\AppData\\|/AppData/|scratchpad"
)
# Texto UTF-8 leído como Latin-1 (y vuelto a guardar): «Ã©», «Ã±», «â€™», o el carácter de sustitución.
MOJIBAKE = re.compile("Ã[\u0080-\u00bf]|Â[\u0080-\u00bf]|â€|\ufffd")
# Enlaces Markdown `[texto](destino)` y `![alt](destino)`; el destino puede llevar título.
MD_LINK = re.compile(r"!?\[[^\]\n]*\]\(\s*<?((?:[^()\s<>]|\([^()\s]*\))+)>?(?:\s+[\"'(][^)]*)?\)")
EXTERNAL_LINK = re.compile(r"(?i)^(?:[a-z][a-z0-9+.-]*:|//|#)")

# Límite de la descripción de la tool del área, igual para todos los clientes (donde corta Claude Code): el servidor
# MCP la compacta si lo supera (sdk-mcp-server, src/tool-description.ts, MAX_TOOL_DESCRIPTION_LENGTH).
MAX_AREA_DESCRIPTION = 2048


def area_description(manifest: dict) -> str:
    """Descripción completa de la tool del área, con el mismo formato que compone el servidor MCP."""
    tools = [tool for tool in manifest.get("tools", []) if isinstance(tool, dict)]
    lines = [
        f"[{manifest.get('name', '')}] {manifest.get('description', '')}",
        "Elige la sección con el parámetro `section`:",
        *(f"- {tool.get('name', '')}: {tool.get('description', '')}" for tool in tools),
    ]
    browse = [tool.get("name", "") for tool in tools if "browse" in tool]
    if browse:
        lines.append(
            f"Consultables ({', '.join(browse)}): sin `file` dan un índice; después usa `file`+`query` "
            "(operación o tipo) o `file`+`page`."
        )
    return "\n".join(lines)


def check_area_description(manifest: dict, manifest_name: str, report: Report) -> None:
    sections = len([tool for tool in manifest.get("tools", []) if isinstance(tool, dict)])
    length = len(area_description(manifest))
    if length > MAX_AREA_DESCRIPTION:
        report.warning(
            f"la descripción de la tool del área ocupa {length} caracteres con {sections} secciones "
            f"(máximo {MAX_AREA_DESCRIPTION}): el servidor la compacta y el agente solo ve los nombres de las "
            "secciones (o sus prefijos), sin su «Úsala cuando…». Acorta las descripciones (2–5 palabras con 10 o "
            "más secciones) o reúne secciones",
            manifest_name,
        )
    else:
        print(f"ok  {'(descripción del área)':28} {length:6} caracteres")


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    in_actions: bool = os.environ.get("GITHUB_ACTIONS") == "true"

    def _emit(self, level: str, message: str, file: str | None, line: int | None) -> None:
        if self.in_actions:
            location = ""
            if file:
                location = f" file={file}" + (f",line={line}" if line else "")
            print(f"::{level}{location}::{message}")
        else:
            where = f"{file}:{line}: " if file and line else (f"{file}: " if file else "")
            print(f"{level.upper()}: {where}{message}")

    def error(self, message: str, file: str | None = None, line: int | None = None) -> None:
        self.errors.append(message)
        self._emit("error", message, file, line)

    def warning(self, message: str, file: str | None = None, line: int | None = None) -> None:
        self.warnings.append(message)
        self._emit("warning", message, file, line)


def luhn_ok(digits: str) -> bool:
    total, parity = 0, len(digits) % 2
    for i, char in enumerate(digits):
        d = int(char)
        if i % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def scan_content(path: str, text: str, report: Report) -> None:
    if SECURITY_MARKER in text:
        report.error(f"publica un fichero de seguridad (marcador «{SECURITY_MARKER}»)", path)
    for number, line in enumerate(text.splitlines(), start=1):
        if IGNORE_MARKER in line:
            continue
        for label, pattern in SECRET_PATTERNS:
            if pattern.search(line):
                report.error(f"posible secreto ({label}): publica solo el nombre de la variable", path, number)
        for match in EMAIL.finditer(line):
            domain = match.group(1).lower()
            if domain not in ALLOWED_EMAIL_DOMAINS and not PLACEHOLDER_EMAIL_DOMAIN.match(domain):
                report.error("posible dato personal (email): usa un ejemplo inventado o márcalo", path, number)
        for match in CARD.finditer(line):
            digits = re.sub(r"\D", "", match.group(0))
            if 13 <= len(digits) <= 19 and luhn_ok(digits):
                report.error("posible número de tarjeta", path, number)
        if TICKET.search(line):
            report.error("posible número de billete completo", path, number)


def read_published(root: Path, rel: str, path: Path, report: Report) -> str:
    """Lee un fichero publicado comprobando la codificación: UTF-8 válido (error) y, en Markdown, sin BOM (aviso;
    en el código fuente es habitual y no molesta)."""
    data = path.read_bytes()
    if data.startswith(b"\xef\xbb\xbf") and rel.lower().endswith((".md", ".markdown")):
        report.warning("empieza por BOM: guárdalo como UTF-8 sin BOM", rel)
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        report.error(f"no es UTF-8 válido (byte {exc.start}): guárdalo en UTF-8", rel)
        return data.decode("utf-8-sig", errors="replace")


def scan_hygiene(root: Path, rel: str, text: str, report: Report) -> None:
    """Caracteres corruptos, rutas de máquina y, en Markdown, enlaces relativos que no resuelven o salen del repo."""
    is_markdown = rel.lower().endswith((".md", ".markdown"))
    base = (root / rel).parent
    root_resolved = root.resolve()
    fence = None
    for number, line in enumerate(text.splitlines(), start=1):
        if IGNORE_MARKER in line:
            continue
        if MOJIBAKE.search(line):
            report.error("caracteres corruptos (texto UTF-8 leído con otra codificación): recupéralo de la fuente", rel, number)
        if MACHINE_PATH.search(line):
            report.error("ruta de una máquina concreta: usa una ruta relativa al repo o un ejemplo genérico", rel, number)
        if not is_markdown:
            continue
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            marker = stripped[:3]
            fence = None if fence == marker else (fence or marker)
            continue
        if fence:
            continue
        for match in MD_LINK.finditer(re.sub(r"`[^`]*`", "", line)):
            target = match.group(1)
            if EXTERNAL_LINK.match(target):
                continue
            target = urllib.parse.unquote(target.split("#", 1)[0].split("?", 1)[0])
            if not target:
                continue
            resolved = (root / target.lstrip("/")) if target.startswith("/") else (base / target)
            resolved = resolved.resolve()
            if not resolved.is_relative_to(root_resolved):
                report.error(f"enlace que sale del repo ({target}): enlaza la URL de GitHub o cita el repo", rel, number)
            elif not resolved.exists():
                report.error(f"enlace roto ({target})", rel, number)


def scan_file(root: Path, rel: str, path: Path, report: Report) -> None:
    text = read_published(root, rel, path, report)
    scan_content(rel, text, report)
    scan_hygiene(root, rel, text, report)


def browse_files(root: Path, rel: str) -> list[tuple[str, Path]]:
    """Ficheros que sirve una ruta de `browse` (carpeta, recursiva, o fichero), con su ruta relativa al repo.
    Sin enlaces simbólicos: el servidor MCP no los sirve."""
    base = root / rel.strip()
    if base.is_file():
        paths = [] if base.is_symlink() else [base]
    else:
        paths = sorted(p for p in base.rglob("*") if p.is_file() and not p.is_symlink())
    return [(p.relative_to(root).as_posix(), p) for p in paths]


def check_browse(name: str, tool: dict, root: Path, report: Report, scanned: set[str]) -> None:
    """Sección consultable bajo demanda: no se mide; sus rutas existen dentro del repo y sus ficheros se revisan,
    salvo los contratos del proveedor (`CONTRACT_EXTENSIONS`)."""
    browse = tool["browse"]
    if "files" in tool:
        report.error(f"la sección '{name}' declara files y browse: usa solo uno")
        return
    if not isinstance(browse, list) or not browse or not all(isinstance(rel, str) and rel.strip() for rel in browse):
        report.error(f"la sección '{name}' declara browse que no es una lista de rutas")
        return
    ok = True
    for rel in browse:
        path = PurePosixPath(rel.strip().replace("\\", "/"))
        parts = [part for part in path.parts if part not in ("/", ".")]
        if not parts or ".." in parts or path.is_absolute() or PureWindowsPath(rel.strip()).drive:
            report.error(f"la sección '{name}' declara en browse una ruta absoluta, vacía o con '..'", rel)
            ok = False
        elif any(part.lower() == "seguridad" or part.lower().startswith("seguridad.") for part in parts):
            report.error(f"la sección '{name}' publica una ruta de seguridad", rel)
            ok = False
        elif not (root / rel.strip()).exists():
            report.error(f"la sección '{name}' declara en browse una ruta que no existe", rel)
            ok = False
        elif not (root / rel.strip()).resolve().is_relative_to(root.resolve()):
            report.error(f"la sección '{name}' declara en browse una ruta que sale del repo (enlace simbólico)", rel)
            ok = False
    if not ok:
        return
    reviewed = 0
    for rel in browse:
        for rel_path, path in browse_files(root, rel):
            if any(part.lower() == "seguridad" or part.lower().startswith("seguridad.") for part in PurePosixPath(rel_path).parts):
                report.error(f"la sección '{name}' publica una ruta de seguridad", rel_path)
            if path.suffix.lower() in CONTRACT_EXTENSIONS or rel_path in scanned:
                continue
            scanned.add(rel_path)
            reviewed += 1
            scan_file(root, rel_path, path, report)
    print(f"ok  {name:28} consultable bajo demanda (browse); {reviewed} ficheros revisados")


def check(manifest_path: Path, warn_bytes: int, max_bytes: int, report: Report) -> None:
    root = manifest_path.parent
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        report.error(f"no se puede leer el manifiesto: {exc}", str(manifest_path))
        return

    check_area_description(manifest, manifest_path.name, report)

    scanned: set[str] = set()
    for tool in manifest.get("tools", []):
        name = tool.get("name", "(sin nombre)")
        if "browse" in tool:
            check_browse(name, tool, root, report, scanned)
            continue
        files = tool.get("files") or []
        if not files:
            report.warning(f"la sección '{name}' no declara files: el servidor expande entryPoints y no se revisa aquí")
            continue
        total = 0
        for rel in files:
            path = root / rel
            if any(part.lower() == "seguridad" or part.lower().startswith("seguridad.") for part in Path(rel).parts):
                report.error(f"la sección '{name}' publica una ruta de seguridad", rel)
            if not path.is_file():
                report.error(f"la sección '{name}' declara un fichero que no existe", rel)
                continue
            total += path.stat().st_size
            if rel not in scanned:
                scanned.add(rel)
                scan_file(root, rel, path, report)
        kb = total / 1024
        if total > max_bytes:
            report.error(
                f"la sección '{name}' ocupa {kb:.1f} KB (máximo {max_bytes // 1024} KB): divídela por tema. "
                "El cliente corta las respuestas grandes (Claude Code, 25.000 tokens por defecto)",
                str(manifest_path.name),
            )
        elif total > warn_bytes:
            report.warning(
                f"la sección '{name}' ocupa {kb:.1f} KB (recomendado hasta {warn_bytes // 1024} KB)",
                str(manifest_path.name),
            )
        else:
            print(f"ok  {name:28} {kb:6.1f} KB")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--manifest", default="mcp-manifest.json")
    parser.add_argument("--warn-kb", type=int, default=30)
    parser.add_argument("--max-kb", type=int, default=50)
    args = parser.parse_args(argv)

    report = Report()
    check(Path(args.manifest), args.warn_kb * 1024, args.max_kb * 1024, report)
    print(f"\n{len(report.errors)} error(es), {len(report.warnings)} aviso(s)")
    return 1 if report.errors else 0


if __name__ == "__main__":
    sys.exit(main())
