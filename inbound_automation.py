from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
import unicodedata
from collections import Counter
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

import pdfplumber
from pypdf import PdfReader
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    KeepTogether,
    PageTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)


APP_NAME = "Inbound Automation Demo"
TASK_NAME = "InboundAutomationDemo"
SUPPORTED_COUNTRIES = {
    "argentina": ("Argentina", "Argentina"),
    "chile": ("Chile", "Chile"),
    "colombia": ("Colombia", "Colombia"),
    "mexico": ("Mexico", "Mexico"),
}
INPUT_PATTERN = "Inbound-*-preparation-instructions*.pdf"

GREEN = colors.HexColor("#00A650")
DARK = colors.HexColor("#202124")
MID = colors.HexColor("#5F6368")
LIGHT = colors.HexColor("#F3F5F4")
LINE = colors.HexColor("#D5D9D7")
PALE_GREEN = colors.HexColor("#EAF7F0")
WHITE = colors.white


@dataclass(frozen=True)
class Product:
    ml_code: str
    sku: str
    description: str
    inbound_quantity: int
    factor: int

    @property
    def complete_units(self) -> int:
        return self.inbound_quantity * self.factor


@dataclass(frozen=True)
class Inbound:
    inbound_id: str
    declared_products: int
    declared_logistic_units: int
    products: tuple[Product, ...]
    source_text: str

    @property
    def complete_units(self) -> int:
        return sum(product.complete_units for product in self.products)


def default_downloads() -> Path:
    return Path.home() / "Downloads"


def default_input_root() -> Path:
    return default_downloads() / "Inbounds"


def normalized(value: str) -> str:
    value = unicodedata.normalize("NFKD", value)
    value = "".join(char for char in value if not unicodedata.combining(char))
    return re.sub(r"\s+", " ", value).strip().lower()


def country_details(value: str) -> tuple[str, str]:
    key = normalized(value)
    if key not in SUPPORTED_COUNTRIES:
        supported = ", ".join(item[0] for item in SUPPORTED_COUNTRIES.values())
        raise ValueError(f"Pais no reconocido: {value}. Opciones: {supported}")
    return SUPPORTED_COUNTRIES[key]


def format_number(value: int) -> str:
    return f"{value:,}".replace(",", ".")


def read_pdf_text(path: Path) -> str:
    with pdfplumber.open(path) as pdf:
        pages = [page.extract_text(x_tolerance=2, y_tolerance=3) or "" for page in pdf.pages]
    text = "\n".join(pages)
    if not text.strip():
        raise ValueError("El PDF no contiene texto extraible")
    return text


def clean_row_line(line: str, ml_code: str) -> str:
    line = line.strip()
    if not line:
        return ""
    if re.match(r"^PRODUCTO\s+UNIDADES\b", line, flags=re.IGNORECASE):
        return ""
    line = re.sub(r"\s+obligatorio:?\s*$", "", line, flags=re.IGNORECASE)
    line = re.sub(rf"\s*#{re.escape(ml_code)}\s*$", "", line, flags=re.IGNORECASE)
    if re.fullmatch(r"obligatorio:?", line, flags=re.IGNORECASE):
        return ""
    return re.sub(r"\s+", " ", line).strip()


def explicit_pack_factor(sku: str, description: str) -> int:
    source = normalized(f"{sku} {description}").upper()
    patterns = (
        r"PACK\s*X\s*(\d+)",
        r"\bX\s*(\d+)\s*PARES?\b",
        r"\b(\d+)\s*PARES\b",
    )
    factors: set[int] = set()
    for pattern in patterns:
        factors.update(int(match) for match in re.findall(pattern, source))
    factors = {factor for factor in factors if factor > 1}
    if len(factors) > 1:
        raise ValueError(f"Multiplicadores contradictorios en {sku}: {sorted(factors)}")
    return next(iter(factors), 1)


def parse_inbound(path: Path) -> Inbound:
    return parse_inbound_text(read_pdf_text(path))


def parse_inbound_text(text: str) -> Inbound:
    inbound_match = re.search(r"Env.o\s*#?\s*(\d+)", text, flags=re.IGNORECASE)
    summary_match = re.search(
        r"Productos\s+del\s+env.o\s*:\s*(\d+)\s*\|\s*Total\s+de\s+unidades\s*:\s*(\d+)",
        text,
        flags=re.IGNORECASE,
    )
    if not inbound_match or not summary_match:
        raise ValueError("No se pudo leer el numero o el resumen del inbound")

    lines = [line.strip() for line in text.splitlines()]
    row_starts = [
        index
        for index, line in enumerate(lines)
        if re.search(r"C.digo\s+ML\s*:", line, flags=re.IGNORECASE)
    ]
    products: list[Product] = []
    for position, start in enumerate(row_starts):
        end = row_starts[position + 1] if position + 1 < len(row_starts) else len(lines)
        block = lines[start:end]
        header = block[0]
        ml_match = re.search(r"C.digo\s+ML\s*:\s*([A-Z0-9]+)", header, flags=re.IGNORECASE)
        quantity_match = re.search(
            r"SKU\s*:\s*(?:-\s*)?(\d+)\s+Etiquetado",
            header,
            flags=re.IGNORECASE,
        )
        if not ml_match or not quantity_match:
            raise ValueError(f"Fila ilegible cerca de: {header[:120]}")

        ml_code = ml_match.group(1).upper()
        quantity = int(quantity_match.group(1))
        missing_sku = bool(re.search(r"SKU\s*:\s*-\s*\d+", header, flags=re.IGNORECASE))
        cleaned = [clean_row_line(line, ml_code) for line in block[1:]]
        cleaned = [line for line in cleaned if line]
        if not cleaned:
            raise ValueError(f"La fila {ml_code} no contiene SKU ni descripcion")

        if missing_sku:
            sku = "-"
            description_lines = cleaned
        else:
            sku = cleaned[0].split()[0]
            description_lines = cleaned[1:]
        description = re.sub(r"\s+", " ", " ".join(description_lines)).strip()
        if not description:
            description = sku
        factor = explicit_pack_factor(sku, description)
        products.append(Product(ml_code, sku, description, quantity, factor))

    inbound = Inbound(
        inbound_id=inbound_match.group(1),
        declared_products=int(summary_match.group(1)),
        declared_logistic_units=int(summary_match.group(2)),
        products=tuple(products),
        source_text=text,
    )
    if len(inbound.products) != inbound.declared_products:
        raise ValueError(
            f"El inbound declara {inbound.declared_products} productos, pero se extrajeron {len(inbound.products)}"
        )
    extracted_units = sum(product.inbound_quantity for product in inbound.products)
    if extracted_units != inbound.declared_logistic_units:
        raise ValueError(
            f"El inbound declara {inbound.declared_logistic_units} unidades, pero las filas suman {extracted_units}"
        )
    return inbound


def register_fonts() -> tuple[str, str]:
    regular = Path(r"C:\Windows\Fonts\arial.ttf")
    bold = Path(r"C:\Windows\Fonts\arialbd.ttf")
    if regular.exists() and bold.exists():
        if "InboundArial" not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont("InboundArial", str(regular)))
            pdfmetrics.registerFont(TTFont("InboundArial-Bold", str(bold)))
        return "InboundArial", "InboundArial-Bold"
    return "Helvetica", "Helvetica-Bold"


class InboundDocTemplate(BaseDocTemplate):
    def __init__(self, filename: str, inbound_id: str, country: str, font: str, **kwargs):
        self.inbound_id = inbound_id
        self.country = country
        self.font = font
        super().__init__(filename, **kwargs)
        page_w, page_h = landscape(A4)
        frame = Frame(
            14 * mm,
            14 * mm,
            page_w - 28 * mm,
            page_h - 27 * mm,
            leftPadding=0,
            rightPadding=0,
            topPadding=0,
            bottomPadding=0,
            id="main",
        )
        self.addPageTemplates(PageTemplate(id="main", frames=[frame], onPage=self.draw_page))

    def draw_page(self, canvas, doc):
        page_w, _ = landscape(A4)
        canvas.saveState()
        canvas.setStrokeColor(LINE)
        canvas.setLineWidth(0.5)
        canvas.line(14 * mm, 10.5 * mm, page_w - 14 * mm, 10.5 * mm)
        canvas.setFont(self.font, 7)
        canvas.setFillColor(MID)
        canvas.drawString(
            14 * mm,
            6.5 * mm,
            f"Fuente: Inbound #{self.inbound_id} ({self.country}) - conversion de packs a unidades completas",
        )
        canvas.drawRightString(page_w - 14 * mm, 6.5 * mm, f"Pagina {doc.page}")
        canvas.restoreState()


def escaped(value: object) -> str:
    return html.escape(str(value), quote=False)


def pack_mix(products: tuple[Product, ...]) -> str:
    counts = Counter(product.factor for product in products if product.factor > 1)
    if not counts:
        return "Sin packs explicitos"
    return ", ".join(f"{counts[factor]} X{factor}" for factor in sorted(counts))


def criterion_text(inbound: Inbound) -> str:
    counts = Counter(product.factor for product in inbound.products if product.factor > 1)
    if counts:
        packs = ", ".join(
            f"{counts[factor]} {'publicacion' if counts[factor] == 1 else 'publicaciones'} X{factor}"
            for factor in sorted(counts)
        )
        opening = f"Se aplicaron los multiplicadores explicitos: {packs}."
    else:
        opening = "No se detectaron packs con multiplicador explicito."
    simple_count = sum(product.factor == 1 for product in inbound.products)
    kit_count = sum(
        product.factor == 1 and "kit" in normalized(product.description)
        for product in inbound.products
    )
    kit_note = ""
    if kit_count:
        kit_note = (
            f" Los {kit_count} Kit Combo se mantuvieron como una unidad porque el inbound no informa una cantidad interna."
        )
    simple_subject = (
        f"La {simple_count} publicacion de producto o par simple se mantuvo"
        if simple_count == 1
        else f"Las {simple_count} publicaciones de productos o pares simples se mantuvieron"
    )
    return (
        f"{opening} {simple_subject} como una unidad."
        f"{kit_note} Para armado y etiquetado prevalece la cantidad original del inbound: "
        f"{format_number(inbound.declared_logistic_units)} paquetes/unidades logisticas."
    )


def source_instruction_text(inbound: Inbound) -> str:
    source = normalized(inbound.source_text)
    if "empaque translucido" in source and "identific" in source:
        return (
            "Instruccion del inbound: cada producto debe quedar completamente cubierto por un empaque translucido "
            "y llevar de forma visible el codigo universal o la etiqueta del producto."
        )
    return (
        "Instruccion del inbound: cada unidad debe quedar completamente cubierta por su empaque; el stock fragil "
        "requiere empaque reforzado. Cada producto debe llevar la etiqueta con el codigo ML indicado."
    )


def build_pdf(inbound: Inbound, country: str, output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    font, font_bold = register_fonts()
    sample = getSampleStyleSheet()
    title = ParagraphStyle(
        "title",
        parent=sample["Title"],
        fontName=font_bold,
        fontSize=18,
        leading=21,
        textColor=DARK,
        alignment=TA_LEFT,
        spaceAfter=1.5 * mm,
    )
    subtitle = ParagraphStyle(
        "subtitle",
        parent=sample["Normal"],
        fontName=font,
        fontSize=8.5,
        leading=10,
        textColor=MID,
    )
    section = ParagraphStyle(
        "section",
        parent=sample["Heading2"],
        fontName=font_bold,
        fontSize=10.5,
        leading=12,
        textColor=DARK,
        spaceBefore=1 * mm,
        spaceAfter=1.5 * mm,
    )
    body = ParagraphStyle(
        "body",
        parent=sample["Normal"],
        fontName=font,
        fontSize=6.8,
        leading=8.1,
        textColor=DARK,
    )
    body_bold = ParagraphStyle("body_bold", parent=body, fontName=font_bold)
    small = ParagraphStyle("small", parent=body, fontSize=6.2, leading=7.4, textColor=MID)
    small_right = ParagraphStyle("small_right", parent=small, alignment=TA_RIGHT)
    white_head = ParagraphStyle(
        "white_head", parent=body_bold, textColor=WHITE, fontSize=6.8, leading=8
    )
    value = ParagraphStyle("value", parent=title, fontSize=18, leading=20, textColor=GREEN)
    rule = ParagraphStyle("rule", parent=body_bold, fontSize=11, leading=13, textColor=DARK)
    eyebrow = ParagraphStyle(
        "eyebrow", parent=body_bold, fontSize=8, leading=10, textColor=GREEN
    )

    def p(value_to_render: object, style=body) -> Paragraph:
        return Paragraph(escaped(value_to_render), style)

    summary_data = [
        [p("UNIDADES DEL INBOUND", small), p("UNIDADES COMPLETAS", small), p("CRITERIO PARA PARES", small), p("IDENTIFICACION", small)],
        [p(format_number(inbound.declared_logistic_units), value), p(format_number(inbound.complete_units), value), p("1 par = 1 unidad", rule), p("Etiqueta obligatoria", rule)],
        [p(f"{inbound.declared_products} publicaciones originales", small), p(pack_mix(inbound.products), small), p("Solo se multiplican packs explicitos", small), p("Codigo ML indicado", small)],
    ]
    summary = Table(
        summary_data,
        colWidths=[42 * mm, 90 * mm, 82 * mm, 50 * mm],
        rowHeights=[7 * mm, 9 * mm, 10 * mm],
    )
    summary.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), PALE_GREEN),
                ("BOX", (0, 0), (-1, -1), 0.7, colors.HexColor("#B8DFCA")),
                ("INNERGRID", (0, 0), (-1, -1), 0.45, colors.HexColor("#CDE8D8")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )

    table_data = [[
        p("CODIGO ML / SKU", white_head),
        p("PRODUCTO", white_head),
        p("INBOUND", white_head),
        p("PRESENTACION", white_head),
        p("UNIDADES COMPLETAS", white_head),
        p("CALCULO", white_head),
    ]]
    for product in inbound.products:
        presentation = f"Pack de {product.factor} pares" if product.factor > 1 else "1 unidad"
        table_data.append(
            [
                Paragraph(f"<b>{escaped(product.ml_code)}</b><br/>{escaped(product.sku)}", small),
                p(product.description, body),
                Paragraph(f"<b>{product.inbound_quantity}</b>", body),
                p(presentation, body),
                Paragraph(f"<b>{product.complete_units} unidades</b>", body_bold),
                p(f"{product.inbound_quantity} x {product.factor}", small_right),
            ]
        )
    detail = Table(
        table_data,
        colWidths=[48 * mm, 75 * mm, 20 * mm, 42 * mm, 42 * mm, 35 * mm],
        repeatRows=1,
        hAlign="LEFT",
    )
    detail_style = [
        ("BACKGROUND", (0, 0), (-1, 0), GREEN),
        ("BOX", (0, 0), (-1, -1), 0.6, LINE),
        ("INNERGRID", (0, 0), (-1, -1), 0.45, LINE),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, 0), 5),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 5),
        ("TOPPADDING", (0, 1), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 1), (-1, -1), 4),
    ]
    for index, product in enumerate(inbound.products, start=1):
        if index % 2 == 0:
            detail_style.append(("BACKGROUND", (0, index), (-1, index), LIGHT))
        if product.factor > 1:
            detail_style.append(("BACKGROUND", (2, index), (5, index), PALE_GREEN))
    detail.setStyle(TableStyle(detail_style))

    temp_path = output_path.with_name(f".{output_path.name}.tmp.pdf")
    try:
        doc = InboundDocTemplate(
            str(temp_path),
            inbound_id=inbound.inbound_id,
            country=country,
            font=font,
            pagesize=landscape(A4),
            leftMargin=14 * mm,
            rightMargin=14 * mm,
            topMargin=14 * mm,
            bottomMargin=14 * mm,
            title=f"Inbound {inbound.inbound_id} - {country} - unidades completas",
            author=APP_NAME,
            subject="Conversion de packs a unidades completas; cada par cuenta como una unidad",
        )
        story = [
            p(f"INBOUND #{inbound.inbound_id} - {country.upper()}", eyebrow),
            p("Unidades completas", title),
            p("Conversion de packs a unidades; una publicacion de un solo par se mantiene como una unidad.", subtitle),
            Spacer(1, 3 * mm),
            summary,
            Spacer(1, 3 * mm),
            p("Detalle por producto", section),
            detail,
            Spacer(1, 2 * mm),
            KeepTogether(
                [
                    p("Criterio de conversion", section),
                    p(criterion_text(inbound), small),
                    Spacer(1, 1.5 * mm),
                    p(source_instruction_text(inbound), small),
                ]
            ),
        ]
        doc.build(story)
        reader = PdfReader(str(temp_path))
        rendered_text = " ".join(page.extract_text() or "" for page in reader.pages)
        required = [inbound.inbound_id, format_number(inbound.complete_units)]
        if not reader.pages or not all(token in rendered_text for token in required):
            raise ValueError("El PDF generado no supero la validacion de contenido")
        os.replace(temp_path, output_path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def output_filename(inbound_id: str, country_filename: str) -> str:
    return f"Inbound-{inbound_id}-{country_filename}-unidades-completas.pdf"


def process_pdf(input_path: Path, country_value: str, output_dir: Path) -> dict[str, object]:
    country_filename, country_display = country_details(country_value)
    inbound = parse_inbound(input_path)
    output_path = output_dir / output_filename(inbound.inbound_id, country_filename)
    build_pdf(inbound, country_display, output_path)
    return {
        "inbound_id": inbound.inbound_id,
        "country": country_display,
        "products": inbound.declared_products,
        "logistic_units": inbound.declared_logistic_units,
        "complete_units": inbound.complete_units,
        "output": str(output_path),
    }


def file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def open_state(root: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(root / "state.sqlite3", timeout=30)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS processed (
            source_path TEXT PRIMARY KEY,
            sha256 TEXT NOT NULL,
            status TEXT NOT NULL,
            inbound_id TEXT,
            country TEXT,
            output_path TEXT,
            message TEXT,
            processed_at TEXT NOT NULL
        )
        """
    )
    connection.commit()
    return connection


def already_processed(connection: sqlite3.Connection, path: Path, sha256: str) -> bool:
    row = connection.execute(
        "SELECT sha256, status, output_path, processed_at FROM processed WHERE source_path = ?",
        (str(path.resolve()),),
    ).fetchone()
    if not row or row[0] != sha256:
        return False
    if row[1] == "OK":
        return bool(row[2] and Path(row[2]).is_file())
    # Retry failures without logging the same invalid PDF on every three-second scan.
    try:
        elapsed = (datetime.now() - datetime.fromisoformat(row[3])).total_seconds()
    except (TypeError, ValueError):
        return False
    return 0 <= elapsed < 300


def save_state(
    connection: sqlite3.Connection,
    path: Path,
    sha256: str,
    status: str,
    result: dict[str, object] | None,
    message: str,
) -> None:
    connection.execute(
        """
        INSERT INTO processed(source_path, sha256, status, inbound_id, country, output_path, message, processed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source_path) DO UPDATE SET
            sha256=excluded.sha256,
            status=excluded.status,
            inbound_id=excluded.inbound_id,
            country=excluded.country,
            output_path=excluded.output_path,
            message=excluded.message,
            processed_at=excluded.processed_at
        """,
        (
            str(path.resolve()),
            sha256,
            status,
            str(result.get("inbound_id")) if result else None,
            str(result.get("country")) if result else None,
            str(result.get("output")) if result else None,
            message,
            datetime.now().isoformat(timespec="seconds"),
        ),
    )
    connection.commit()


def append_history(root: Path, path: Path, status: str, result: dict[str, object] | None, message: str) -> None:
    history = root / "historial.csv"
    is_new = not history.exists()
    with history.open("a", newline="", encoding="utf-8-sig") as stream:
        writer = csv.writer(stream)
        if is_new:
            writer.writerow(
                [
                    "fecha",
                    "estado",
                    "inbound",
                    "pais",
                    "publicaciones",
                    "unidades_logisticas",
                    "unidades_completas",
                    "archivo_origen",
                    "archivo_salida",
                    "mensaje",
                ]
            )
        writer.writerow(
            [
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                status,
                result.get("inbound_id", "") if result else "",
                result.get("country", "") if result else "",
                result.get("products", "") if result else "",
                result.get("logistic_units", "") if result else "",
                result.get("complete_units", "") if result else "",
                str(path),
                result.get("output", "") if result else "",
                message,
            ]
        )


def setup_logger(root: Path) -> logging.Logger:
    logger = logging.getLogger("inbound_automation")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        handler = logging.FileHandler(root / "automation.log", encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
        logger.addHandler(handler)
    return logger


def ensure_input_folders(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for country_filename, _ in SUPPORTED_COUNTRIES.values():
        (root / country_filename).mkdir(parents=True, exist_ok=True)


def scan_once(root: Path, output_dir: Path, connection: sqlite3.Connection, logger: logging.Logger) -> int:
    processed_count = 0
    for country_filename, _ in SUPPORTED_COUNTRIES.values():
        country_dir = root / country_filename
        for path in sorted(country_dir.glob(INPUT_PATTERN)):
            if not path.is_file() or time.time() - path.stat().st_mtime < 2:
                continue
            sha256 = file_hash(path)
            if already_processed(connection, path, sha256):
                continue
            try:
                result = process_pdf(path, country_filename, output_dir)
                message = (
                    f"OK: {result['logistic_units']} logisticas -> {result['complete_units']} completas"
                )
                save_state(connection, path, sha256, "OK", result, message)
                append_history(root, path, "OK", result, message)
                logger.info("%s | %s", path.name, message)
                processed_count += 1
            except Exception as exc:
                message = f"ERROR: {type(exc).__name__}: {exc}"
                save_state(connection, path, sha256, "ERROR", None, message)
                append_history(root, path, "ERROR", None, message)
                logger.exception("%s | %s", path.name, message)
    return processed_count


class SingleInstance:
    def __init__(self, root: Path):
        self.path = root / ".watcher.lock"
        self.handle = None

    def __enter__(self):
        import msvcrt

        self.handle = self.path.open("a+b")
        if self.path.stat().st_size == 0:
            self.handle.write(b"0")
            self.handle.flush()
        self.handle.seek(0)
        try:
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            self.handle.close()
            raise RuntimeError("La automatizacion ya esta ejecutandose") from exc
        return self

    def __exit__(self, exc_type, exc, traceback):
        import msvcrt

        if self.handle:
            self.handle.seek(0)
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            self.handle.close()


def run_watch(root: Path, output_dir: Path, poll_seconds: float, once: bool) -> int:
    ensure_input_folders(root)
    logger = setup_logger(root)
    with closing(open_state(root)) as connection:
        if once:
            return scan_once(root, output_dir, connection, logger)
        with SingleInstance(root):
            pid_path = root / "watcher.pid"
            pid_path.write_text(str(os.getpid()), encoding="ascii")
            logger.info("Automatizacion iniciada | PID %s | carpeta %s", os.getpid(), root)
            try:
                while True:
                    scan_once(root, output_dir, connection, logger)
                    time.sleep(max(1.0, poll_seconds))
            finally:
                if pid_path.exists() and pid_path.read_text(encoding="ascii").strip() == str(os.getpid()):
                    pid_path.unlink()
                logger.info("Automatizacion detenida | PID %s", os.getpid())


def watcher_pid(root: Path) -> int | None:
    pid_path = root / "watcher.pid"
    if not pid_path.exists():
        return None
    try:
        pid = int(pid_path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return pid
        except OSError:
            return None
    import ctypes

    handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    ctypes.windll.kernel32.CloseHandle(handle)
    return pid


def worker_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--watch"]
    return [sys.executable, str(Path(__file__).resolve()), "--watch"]


def start_worker(root: Path) -> int:
    existing = watcher_pid(root)
    if existing:
        return existing
    creation_flags = 0
    if os.name == "nt":
        creation_flags = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS
    subprocess.Popen(
        worker_command(),
        creationflags=creation_flags,
        close_fds=True,
        cwd=str(Path(__file__).resolve().parent),
    )
    for _ in range(20):
        time.sleep(0.25)
        started = watcher_pid(root)
        if started:
            return started
    raise RuntimeError(f"No se pudo iniciar. Revisa {root / 'automation.log'}")


def stop_worker(root: Path) -> bool:
    pid = watcher_pid(root)
    if not pid:
        return False
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/F"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    else:
        os.kill(pid, 15)
    pid_path = root / "watcher.pid"
    if pid_path.exists():
        pid_path.unlink()
    return True


def launch_gui(root: Path, output_dir: Path) -> int:
    import tkinter as tk
    from tkinter import messagebox

    ensure_input_folders(root)
    window = tk.Tk()
    window.title(APP_NAME)
    window.geometry("610x390")
    window.minsize(610, 390)
    window.configure(bg="#F5F7F6")

    heading = tk.Label(
        window,
        text="Automatizador de inbounds",
        font=("Segoe UI", 20, "bold"),
        fg="#202124",
        bg="#F5F7F6",
    )
    heading.pack(anchor="w", padx=28, pady=(24, 2))
    subtitle = tk.Label(
        window,
        text="Coloca cada PDF en la carpeta de su pais. El resultado aparece en Descargas.",
        font=("Segoe UI", 10),
        fg="#5F6368",
        bg="#F5F7F6",
    )
    subtitle.pack(anchor="w", padx=30, pady=(0, 16))

    status_frame = tk.Frame(window, bg="#EAF7F0", highlightbackground="#B8DFCA", highlightthickness=1)
    status_frame.pack(fill="x", padx=28, pady=(0, 16), ipady=10)
    status_var = tk.StringVar()
    status_label = tk.Label(
        status_frame,
        textvariable=status_var,
        font=("Segoe UI", 12, "bold"),
        bg="#EAF7F0",
    )
    status_label.pack(side="left", padx=14)

    button_frame = tk.Frame(window, bg="#F5F7F6")
    button_frame.pack(fill="x", padx=28)

    def refresh_status():
        pid = watcher_pid(root)
        if pid:
            status_var.set(f"ACTIVA - proceso {pid}")
            status_label.configure(fg="#008744")
        else:
            status_var.set("INACTIVA")
            status_label.configure(fg="#B3261E")
        window.after(2000, refresh_status)

    def on_start():
        try:
            pid = start_worker(root)
            messagebox.showinfo(APP_NAME, f"Automatizacion activa (proceso {pid}).")
        except Exception as exc:
            messagebox.showerror(APP_NAME, str(exc))

    def on_stop():
        if stop_worker(root):
            messagebox.showinfo(APP_NAME, "Automatizacion detenida.")
        else:
            messagebox.showinfo(APP_NAME, "La automatizacion ya estaba detenida.")

    def open_path(path: Path):
        path.mkdir(parents=True, exist_ok=True)
        os.startfile(path)

    common_button = {
        "font": ("Segoe UI", 10, "bold"),
        "borderwidth": 0,
        "padx": 16,
        "pady": 9,
        "cursor": "hand2",
    }
    tk.Button(button_frame, text="Iniciar", command=on_start, bg="#00A650", fg="white", **common_button).pack(side="left", padx=(0, 8))
    tk.Button(button_frame, text="Detener", command=on_stop, bg="#E6E9E7", fg="#202124", **common_button).pack(side="left", padx=(0, 8))
    tk.Button(button_frame, text="Abrir Inbounds", command=lambda: open_path(root), bg="#E6E9E7", fg="#202124", **common_button).pack(side="left")

    countries_label = tk.Label(
        window,
        text="CARPETAS DE ENTRADA",
        font=("Segoe UI", 9, "bold"),
        fg="#5F6368",
        bg="#F5F7F6",
    )
    countries_label.pack(anchor="w", padx=30, pady=(24, 8))
    countries_frame = tk.Frame(window, bg="#F5F7F6")
    countries_frame.pack(fill="x", padx=28)
    for country_filename, country_display in SUPPORTED_COUNTRIES.values():
        tk.Button(
            countries_frame,
            text=country_display,
            command=lambda name=country_filename: open_path(root / name),
            font=("Segoe UI", 9),
            bg="white",
            fg="#202124",
            borderwidth=1,
            relief="solid",
            padx=12,
            pady=8,
            cursor="hand2",
        ).pack(side="left", padx=(0, 8))

    footer = tk.Label(
        window,
        text=f"Salidas: {output_dir}   |   Historial: {root / 'historial.csv'}",
        font=("Segoe UI", 8),
        fg="#5F6368",
        bg="#F5F7F6",
        wraplength=550,
        justify="left",
    )
    footer.pack(anchor="w", padx=30, pady=(24, 0))
    refresh_status()
    window.mainloop()
    return 0


def serialize_inbound(inbound: Inbound) -> dict[str, object]:
    return {
        "inbound_id": inbound.inbound_id,
        "declared_products": inbound.declared_products,
        "logistic_units": inbound.declared_logistic_units,
        "complete_units": inbound.complete_units,
        "products": [asdict(product) | {"complete_units": product.complete_units} for product in inbound.products],
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Convierte inbounds de Mercado Libre a unidades completas")
    parser.add_argument("--input", type=Path, help="Procesa un unico PDF")
    parser.add_argument("--inspect", type=Path, help="Extrae y valida un PDF sin generar salida")
    parser.add_argument("--country", help="Argentina, Chile, Colombia o Mexico")
    parser.add_argument("--output-dir", type=Path, default=default_downloads())
    parser.add_argument("--root", type=Path, default=default_input_root())
    parser.add_argument("--watch", action="store_true", help="Ejecuta el observador en segundo plano")
    parser.add_argument("--once", action="store_true", help="Escanea las carpetas una vez y termina")
    parser.add_argument("--poll-seconds", type=float, default=3.0)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.inspect:
        print(json.dumps(serialize_inbound(parse_inbound(args.inspect)), ensure_ascii=False, indent=2))
        return 0
    if args.input:
        if not args.country:
            raise SystemExit("--country es obligatorio cuando se usa --input")
        result = process_pdf(args.input, args.country, args.output_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.once or args.watch or not getattr(sys, "frozen", False):
        run_watch(args.root, args.output_dir, args.poll_seconds, args.once)
        return 0
    launch_gui(args.root, args.output_dir)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(0)
