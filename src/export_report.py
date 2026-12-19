"""DOCX / PDF 보고서 내보내기 모듈.

`python-docx` 또는 `reportlab`이 미설치된 환경에서도 import 시점에 실패하지 않도록
의존성 존재 여부를 점검하는 헬퍼(`is_docx_available`, `is_pdf_available`)를 제공한다.
"""

from __future__ import annotations

import html
import importlib.util
import io
import re

from report_generator import (
    BADGE_COLORS,
    JUDGEMENT_BASIS,
    category_from_ko,
    placement_markdown,
)

_TABLE_ROW_RE = re.compile(r"^\s*\|")
_QUOTE_ROW_RE = re.compile(r"^\s*>")
_BULLET_ROW_RE = re.compile(r"^\s*[-*]\s+")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_PDF_TABLE_WEIGHTS = {2: (0.35, 0.65), 3: (0.5, 1.3, 2.2), 4: (0.7, 1.1, 1.1, 2.1), 5: (0.9, 1.3, 1.3, 1.6, 3.0)}


def is_docx_available() -> bool:
    return importlib.util.find_spec("docx") is not None


def is_pdf_available() -> bool:
    return importlib.util.find_spec("reportlab") is not None


def _split_report_sections(report_text: str) -> list[tuple[str, str]]:
    """'## n. 제목' 헤더 기준으로 (제목, 본문) 리스트로 쪼갠다."""
    parts = re.split(r"(?m)^#{1,3}\s*\d*\.?\s*(.+)$", report_text)
    if len(parts) == 1:
        return [("최종 분석 결과", report_text.strip())]
    out = []
    for i in range(1, len(parts), 2):
        title = parts[i].strip()
        body = parts[i + 1].strip() if i + 1 < len(parts) else ""
        out.append((title, body))
    return out


def _parse_table(lines: list[str]) -> tuple[list[str], list[list[str]]]:
    """마크다운 파이프 테이블(헤더/구분선/데이터행)을 (헤더, 행 리스트)로 파싱."""

    def cells(line: str) -> list[str]:
        stripped = line.strip().strip("|")
        return [c.strip() for c in stripped.split("|")]

    header = cells(lines[0])
    body = [cells(line) for line in lines[2:] if line.strip()]
    return header, body


def _parse_blocks(body: str) -> list[tuple[str, object]]:
    """섹션 본문을 (table|quote|bullet|para, data) 블록 리스트로 분해한다."""
    lines = body.split("\n")
    blocks: list[tuple[str, object]] = []
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
        elif _TABLE_ROW_RE.match(line):
            j = i
            while j < n and _TABLE_ROW_RE.match(lines[j]):
                j += 1
            if j - i >= 2:
                blocks.append(("table", _parse_table(lines[i:j])))
            i = j
        elif _QUOTE_ROW_RE.match(line):
            j, quote = i, []
            while j < n and _QUOTE_ROW_RE.match(lines[j]):
                quote.append(_QUOTE_ROW_RE.sub("", lines[j]).strip())
                j += 1
            blocks.append(("quote", " ".join(t for t in quote if t)))
            i = j
        elif _BULLET_ROW_RE.match(line):
            blocks.append(("bullet", _BULLET_ROW_RE.sub("", line).strip()))
            i += 1
        else:
            j, para = i, []
            while j < n and lines[j].strip() and not (
                _TABLE_ROW_RE.match(lines[j])
                or _QUOTE_ROW_RE.match(lines[j])
                or _BULLET_ROW_RE.match(lines[j])
            ):
                para.append(lines[j].strip())
                j += 1
            blocks.append(("para", " ".join(para)))
            i = j
    return blocks


def _bold_runs(text: str) -> list[tuple[str, bool]]:
    """'**굵게**' 마크다운을 (텍스트, bold여부) 런 리스트로 쪼갠다."""
    runs, pos = [], 0
    for m in _BOLD_RE.finditer(text):
        if m.start() > pos:
            runs.append((text[pos : m.start()], False))
        runs.append((m.group(1), True))
        pos = m.end()
    if pos < len(text):
        runs.append((text[pos:], False))
    return runs or [("", False)]


def _docx_add_runs(paragraph, text: str) -> None:
    for chunk, bold in _bold_runs(text):
        if chunk:
            paragraph.add_run(chunk).bold = bold


def _docx_shade_cell(cell, hex_color: str) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    shd = OxmlElement("w:shd")
    shd.set(qn("w:fill"), hex_color)
    cell._tc.get_or_add_tcPr().append(shd)


def _docx_add_table(doc, header: list[str], rows: list[list[str]]) -> None:
    from docx.shared import RGBColor

    table = doc.add_table(rows=1, cols=len(header))
    table.style = "Light List Accent 1"
    for cell, text in zip(table.rows[0].cells, header):
        cell.paragraphs[0].add_run(text).bold = True
    for row in rows:
        cells = table.add_row().cells
        for cell, text in zip(cells, row):
            p = cell.paragraphs[0]
            cat = category_from_ko(text)
            if cat:
                bg, fg = BADGE_COLORS[cat]
                _docx_shade_cell(cell, bg)
                run = p.add_run(text)
                run.bold = True
                run.font.color.rgb = RGBColor.from_string(fg)
            else:
                _docx_add_runs(p, text)


def _docx_add_callout(doc, text: str) -> None:
    table = doc.add_table(rows=1, cols=1)
    cell = table.rows[0].cells[0]
    _docx_shade_cell(cell, "FFFBEB")
    run = cell.paragraphs[0].add_run("⚠ 데이터 제약 사항 — " + text)
    run.italic = True


def export_text(report: dict) -> str:
    """DOCX/PDF 용 본문. 화면은 배치 판정을 <details>로 그리지만 문서는 소제목+불릿이다."""
    return (report.get("content") or "") + "\n\n" + placement_markdown(report["plan"])


def build_docx_bytes(report_text: str, rows: list[dict] | None = None) -> bytes:
    if not is_docx_available():
        raise RuntimeError("python-docx 패키지가 설치되지 않았습니다 (`pip install python-docx`).")
    from docx import Document

    doc = Document()
    doc.add_heading("SMART-MSDS 최종 분석 결과", level=1)
    for title, body in _split_report_sections(report_text):
        doc.add_heading(title, level=2)
        for kind, data in _parse_blocks(body):
            if kind == "table":
                header, trows = data
                if trows:
                    _docx_add_table(doc, header, trows)
            elif kind == "quote" and data:
                _docx_add_callout(doc, data)
            elif kind == "bullet":
                _docx_add_runs(doc.add_paragraph(style="List Bullet"), data)
            elif kind == "para" and data:
                _docx_add_runs(doc.add_paragraph(), data)

    doc.add_heading("판정 기준 및 참고사항", level=2)
    doc.add_paragraph(JUDGEMENT_BASIS)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _pdf_escape(text: str) -> str:
    return html.escape(text, quote=False)


def _pdf_bold_markup(text: str) -> str:
    escaped = _pdf_escape(text)
    return _BOLD_RE.sub(r"<b>\1</b>", escaped)


def _pdf_col_widths(header: list[str], total: float) -> list[float]:
    weights = _PDF_TABLE_WEIGHTS.get(len(header), tuple([1.0] * len(header)))
    s = sum(weights)
    return [total * w / s for w in weights]


def _pdf_table(header: list[str], rows: list[list[str]], font: str):
    from reportlab.lib import colors
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import Paragraph, Table, TableStyle

    hstyle = ParagraphStyle("th", fontName=font, fontSize=8.5, leading=11, textColor=colors.HexColor("#0F172A"))
    cstyle = ParagraphStyle("td", fontName=font, fontSize=8.5, leading=12)

    style_cmds = [
        ("FONTNAME", (0, 0), (-1, -1), font),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#E2E8F0")),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F1F5F9")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]
    data = [[Paragraph(_pdf_escape(h), hstyle) for h in header]]
    for r, row in enumerate(rows, start=1):
        cells = []
        for c, text in enumerate(row):
            cat = category_from_ko(text)
            if cat:
                bg, fg = BADGE_COLORS[cat]
                style_cmds.append(("BACKGROUND", (c, r), (c, r), colors.HexColor(f"#{bg}")))
                pstyle = ParagraphStyle(f"badge{r}_{c}", parent=cstyle, textColor=colors.HexColor(f"#{fg}"))
                cells.append(Paragraph(f"<b>{_pdf_escape(text)}</b>", pstyle))
            else:
                cells.append(Paragraph(_pdf_bold_markup(text), cstyle))
        data.append(cells)

    tbl = Table(data, colWidths=_pdf_col_widths(header, 450), hAlign="LEFT")
    tbl.setStyle(TableStyle(style_cmds))
    return tbl


def build_pdf_bytes(report_text: str, rows: list[dict] | None = None) -> bytes:
    if not is_pdf_available():
        raise RuntimeError("reportlab 패키지가 설치되지 않았습니다 (`pip install reportlab`).")
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

    font_name = "HYSMyeongJo-Medium"  # reportlab 내장 CID 폰트 - 별도 폰트파일 없이 한글 지원
    pdfmetrics.registerFont(UnicodeCIDFont(font_name))
    h1 = ParagraphStyle("h1", fontName=font_name, fontSize=16, leading=20, spaceAfter=12)
    h2 = ParagraphStyle("h2", fontName=font_name, fontSize=12, leading=16, spaceBefore=10, spaceAfter=6)
    body_style = ParagraphStyle("body", fontName=font_name, fontSize=9.5, leading=14)
    bullet_style = ParagraphStyle("bullet", parent=body_style, leftIndent=12, bulletIndent=2)
    quote_style = ParagraphStyle(
        "quote",
        fontName=font_name,
        fontSize=9,
        leading=13,
        textColor=colors.HexColor("#7C2D12"),
        backColor=colors.HexColor("#FFFBEB"),
        borderPadding=8,
        leftIndent=4,
        spaceBefore=4,
        spaceAfter=4,
    )

    story = [Paragraph("SMART-MSDS 최종 분석 결과", h1)]
    for title, sect_body in _split_report_sections(report_text):
        story.append(Paragraph(_pdf_escape(title), h2))
        for kind, data in _parse_blocks(sect_body):
            if kind == "table":
                header, trows = data
                if trows:
                    story.append(_pdf_table(header, trows, font_name))
                    story.append(Spacer(1, 6))
            elif kind == "quote" and data:
                story.append(Paragraph("⚠ 데이터 제약 사항 — " + _pdf_bold_markup(data), quote_style))
            elif kind == "bullet":
                story.append(Paragraph("• " + _pdf_bold_markup(data), bullet_style))
            elif kind == "para" and data:
                story.append(Paragraph(_pdf_bold_markup(data), body_style))

    story.append(Paragraph("판정 기준 및 참고사항", h2))
    story.append(Paragraph(_pdf_escape(JUDGEMENT_BASIS), body_style))

    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4).build(story)
    return buf.getvalue()
