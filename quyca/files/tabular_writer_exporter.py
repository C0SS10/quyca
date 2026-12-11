import csv
from io import BytesIO, StringIO
from typing import Generator, Iterable
from openpyxl import Workbook


def write_csv(
    rows: Iterable[dict], columns: list[str], delimiter: str = ",", bom: bool = False
) -> Generator[str, None, None]:
    """CSV by parts. `bom` puts the UTF-8 byte order mark first: it is how a spreadsheet knows the file is UTF-8."""
    output = StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=columns, delimiter=delimiter)
    writer.writeheader()
    yield ("\ufeff" if bom else "") + output.getvalue()
    output.seek(0)
    output.truncate(0)

    for row in rows:
        writer.writerow(row)
        yield output.getvalue()
        output.seek(0)
        output.truncate(0)


def write_excel(rows: Iterable[dict], columns: list[str], sheet_name: str = "Data") -> BytesIO:
    output = BytesIO()
    workbook = Workbook(write_only=True)
    worksheet = workbook.create_sheet(sheet_name)
    worksheet.append(columns)

    for row in rows:
        worksheet.append([row.get(column) for column in columns])

    workbook.save(output)
    output.seek(0)
    return output
