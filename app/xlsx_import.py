"""FinScope v1 workbook codec. Numeric cells retain their XML decimal values."""
import csv
import io
import posixpath
import zipfile
from xml.etree import ElementTree as ET

from app.imports import COLUMNS, MAX_BYTES, MAX_ROWS

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


def xml(archive: zipfile.ZipFile, name: str):
    data = archive.read(name)
    if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise ValueError("XML с объявлениями сущностей не поддерживается.")
    return ET.fromstring(data)


def xlsx_to_csv(content: bytes) -> bytes:
    if len(content) > MAX_BYTES:
        raise ValueError("Размер XLSX превышает 1 МБ.")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            infos = archive.infolist()
            if (len(infos) > 200 or sum(info.file_size for info in infos) > 8_000_000
                    or len({info.filename for info in infos}) != len(infos)):
                raise ValueError("XLSX превышает ограничения распаковки.")
            workbook = xml(archive, "xl/workbook.xml")
            sheets = workbook.findall(f"{NS}sheets/{NS}sheet")
            if len(sheets) != 1:
                raise ValueError("В XLSX должен быть один лист с операциями.")
            relation = sheets[0].get(f"{REL}id")
            relationships = xml(archive, "xl/_rels/workbook.xml.rels")
            target = next((item.get("Target") for item in relationships
                           if item.get("Id") == relation and item.get("TargetMode") != "External"), None)
            if not target:
                raise ValueError("Не найден лист операций.")
            path = posixpath.normpath(posixpath.join("xl", target)) if not target.startswith("/") else target[1:]
            if not path.startswith("xl/"):
                raise ValueError("Некорректный путь листа.")
            strings = []
            if "xl/sharedStrings.xml" in archive.namelist():
                for item in xml(archive, "xl/sharedStrings.xml"):
                    strings.append("".join(node.text or "" for node in item.iter(f"{NS}t")))
            sheet = xml(archive, path)
            output = io.StringIO()
            writer = csv.writer(output, delimiter=";")
            count = 0
            for row in sheet.findall(f"{NS}sheetData/{NS}row"):
                values = [""] * len(COLUMNS)
                occupied = set()
                for cell in row.findall(f"{NS}c"):
                    reference = cell.get("r", "")
                    letters = reference.rstrip("0123456789")
                    if not letters or not letters.isascii() or not letters.isalpha():
                        raise ValueError("Некорректный адрес ячейки.")
                    column = 0
                    for letter in letters.upper():
                        column = column * 26 + ord(letter) - 64
                    column -= 1
                    if column >= len(COLUMNS) or column in occupied:
                        raise ValueError("Лишние или повторные столбцы в листе.")
                    occupied.add(column)
                    if cell.find(f"{NS}f") is not None:
                        raise ValueError("Формулы запрещены. Сохраните значения в ячейках.")
                    cell_type = cell.get("t")
                    value = cell.findtext(f"{NS}v", "")
                    if cell_type == "s":
                        index = int(value)
                        if not 0 <= index < len(strings):
                            raise ValueError("Некорректная строка XLSX.")
                        value = strings[index]
                    elif cell_type == "inlineStr":
                        value = "".join(node.text or "" for node in cell.iter(f"{NS}t"))
                    elif cell_type not in (None, "n", "str", "d"):
                        raise ValueError("Неподдерживаемый тип ячейки.")
                    values[column] = value
                if not any(values):
                    continue
                count += 1
                if count > MAX_ROWS + 1:
                    raise ValueError("В файле больше 1000 операций.")
                writer.writerow(values)
            result = output.getvalue().encode("utf-8")
            if len(result) > MAX_BYTES:
                raise ValueError("Содержимое XLSX превышает 1 МБ.")
            return result
    except (zipfile.BadZipFile, KeyError, ET.ParseError, IndexError, OverflowError, RuntimeError) as error:
        raise ValueError("Некорректный файл XLSX FinScope v1.") from error


def make_template() -> bytes:
    """Generate the bot's small fixed interchange template with text dates."""
    from xml.sax.saxutils import escape

    rows = [COLUMNS, ["demo-account", "trade-1", "buy", "stock", "SBER",
                     "2026-11-01", "10", "100", "RUB", "5", ""]]
    data = []
    for number, row in enumerate(rows, 1):
        cells = "".join(
            f'<c r="{chr(65 + column)}{number}" t="inlineStr"><is><t>{escape(value)}</t></is></c>'
            for column, value in enumerate(row)
        )
        data.append(f'<row r="{number}">{cells}</row>')
    parts = {
        "[Content_Types].xml": (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '</Types>'
        ),
        "_rels/.rels": (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>'
        ),
        "xl/workbook.xml": (
            f'<workbook xmlns="{NS[1:-1]}" xmlns:r="{REL[1:-1]}">'
            '<sheets><sheet name="Operations" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '</Relationships>'
        ),
        "xl/worksheets/sheet1.xml": f'<worksheet xmlns="{NS[1:-1]}"><sheetData>{"".join(data)}</sheetData></worksheet>',
    }
    with io.BytesIO() as buffer:
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, text in parts.items():
                archive.writestr(name, text)
        return buffer.getvalue()
