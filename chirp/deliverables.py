"""本地真实交付物生成、全量表格精准统计、中文图表渲染与安全工作区取件引擎（零新增重型依赖）。"""

from __future__ import annotations

import csv
import datetime as dt
import io
import math
import os
import re
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

from .doc_reader import MAX_FILE_BYTES, _col_ref_to_index, _decode_text_bytes

_SAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')

# 严禁通过本地取件泄露的敏感文件/目录
_FORBIDDEN_DIR_NAMES = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    ".idea",
    ".vscode",
    "build",
    "_internal",
}
_FORBIDDEN_FILE_PATTERNS = (
    ".env",
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".db",
    ".sqlite",
    ".sqlite3",
    "id_rsa",
    "id_ed25519",
    "credentials",
    "secret",
    "token",
    "password",
)

_CHINESE_FONT_CANDIDATES = (
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\simsun.ttc",
    r"C:\Windows\Fonts\Deng.ttf",
    "/System/Library/Fonts/PingFang.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
)


def sanitize_filename(name: str, default_stem: str = "deliverable", suffix: str = "") -> str:
    """清洗文件名，防止路径穿越与 Windows 非法字符。"""
    raw = _SAFE_FILENAME_RE.sub("_", (name or "").strip()).strip(" .")
    if not raw:
        raw = default_stem
    if suffix:
        suf = suffix if suffix.startswith(".") else f".{suffix}"
        if not raw.lower().endswith(suf.lower()):
            raw = f"{raw}{suf}"
    return raw[:100]


def _excel_col_letter(col_index_1based: int) -> str:
    result: list[str] = []
    n = col_index_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        result.append(chr(ord("A") + rem))
    return "".join(reversed(result))


def _is_numeric_value(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        if math.isfinite(float(val)):
            return float(val)
        return None
    s = str(val).strip().replace(",", "")
    if not s:
        return None
    if s.endswith("%"):
        return None
    try:
        num = float(s)
        if math.isfinite(num):
            return num
    except ValueError:
        return None
    return None


def _display_width(text: str) -> int:
    w = 0
    for ch in str(text):
        w += 2 if ord(ch) > 127 else 1
    return w


# =====================================================================
# 1. 标准 OpenXML .xlsx 生成器（可直接被 Excel / WPS / 飞书多维表格一键导入）
# =====================================================================

_XLSX_STYLES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <fonts count="2">
    <font><sz val="11"/><color rgb="FF1F2329"/><name val="微软雅黑"/></font>
    <font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="微软雅黑"/></font>
  </fonts>
  <fills count="4">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF1F4E79"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFF5F7FA"/><bgColor indexed="64"/></patternFill></fill>
  </fills>
  <borders count="2">
    <border><left/><right/><top/><bottom/><diagonal/></border>
    <border>
      <left style="thin"><color rgb="FFD9DFE6"/></left>
      <right style="thin"><color rgb="FFD9DFE6"/></right>
      <top style="thin"><color rgb="FFD9DFE6"/></top>
      <bottom style="thin"><color rgb="FFD9DFE6"/></bottom>
      <diagonal/>
    </border>
  </borders>
  <cellStyleXfs count="1">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>
  </cellStyleXfs>
  <cellXfs count="3">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1">
      <alignment vertical="center" wrapText="1"/>
    </xf>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment horizontal="center" vertical="center" wrapText="1"/>
    </xf>
    <xf numFmtId="0" fontId="0" fillId="3" borderId="1" xfId="0" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment vertical="center" wrapText="1"/>
    </xf>
  </cellXfs>
</styleSheet>
"""


def _build_worksheet_xml(headers: list[str], rows: list[list[Any]]) -> str:
    clean_headers = [str(h or "").strip() or f"列{i + 1}" for i, h in enumerate(headers)]
    col_count = max(len(clean_headers), max((len(r) for r in rows), default=0))
    while len(clean_headers) < col_count:
        clean_headers.append(f"列{len(clean_headers) + 1}")

    # 计算列宽
    col_widths = [max(10, min(42, _display_width(h) + 4)) for h in clean_headers]
    for row in rows[:200]:
        for idx in range(min(len(row), col_count)):
            w = _display_width(str(row[idx] if row[idx] is not None else "")) + 3
            if w > col_widths[idx]:
                col_widths[idx] = min(45, w)

    cols_xml = "".join(
        f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>'
        for i, w in enumerate(col_widths, start=1)
    )

    row_xml_parts: list[str] = []

    # 表头（第 1 行，style=1）
    header_cells: list[str] = []
    for c_idx, h in enumerate(clean_headers, start=1):
        ref = f"{_excel_col_letter(c_idx)}1"
        header_cells.append(f'<c r="{ref}" t="inlineStr" s="1"><is><t>{xml_escape(h)}</t></is></c>')
    row_xml_parts.append(f'<row r="1" ht="24" customHeight="1">{"".join(header_cells)}</row>')

    # 数据行（斑马纹 style=0 / 2）
    for r_offset, row in enumerate(rows, start=2):
        style_id = 2 if (r_offset % 2 == 1) else 0
        cells: list[str] = []
        for c_idx in range(1, col_count + 1):
            val = row[c_idx - 1] if (c_idx - 1) < len(row) else ""
            ref = f"{_excel_col_letter(c_idx)}{r_offset}"
            num = _is_numeric_value(val)
            if num is not None and not (isinstance(val, str) and len(val) >= 12 and val.isdigit()):
                num_str = str(int(num)) if num.is_integer() else str(num)
                cells.append(f'<c r="{ref}" s="{style_id}"><v>{num_str}</v></c>')
            else:
                txt = "" if val is None else str(val)
                cells.append(f'<c r="{ref}" t="inlineStr" s="{style_id}"><is><t>{xml_escape(txt)}</t></is></c>')
        row_xml_parts.append(f'<row r="{r_offset}">{"".join(cells)}</row>')

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetViews><sheetView workbookViewId="0">'
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
        "</sheetView></sheetViews>"
        f"<cols>{cols_xml}</cols>"
        f'<sheetData>{"".join(row_xml_parts)}</sheetData>'
        "</worksheet>"
    )


def build_xlsx_bytes(sheets: list[dict[str, Any]]) -> bytes:
    """将多个工作表数据生成标准 OpenXML .xlsx 字节流。"""
    if not sheets:
        raise ValueError("至少需要提供 1 个工作表。")

    normalized: list[tuple[str, list[str], list[list[Any]]]] = []
    used_names: set[str] = set()
    for idx, sh in enumerate(sheets, start=1):
        raw_name = re.sub(r"[\[\]:*?/\\]", "_", str(sh.get("name") or f"Sheet{idx}")).strip()[:28] or f"Sheet{idx}"
        name = raw_name
        suffix_num = 2
        while name in used_names:
            name = f"{raw_name[:24]}_{suffix_num}"
            suffix_num += 1
        used_names.add(name)

        headers = [str(h) for h in (sh.get("headers") or [])]
        raw_rows = sh.get("rows") or []
        rows: list[list[Any]] = []
        for r in raw_rows:
            if isinstance(r, dict) and headers:
                rows.append([r.get(h, "") for h in headers])
            elif isinstance(r, (list, tuple)):
                rows.append(list(r))
            else:
                rows.append([r])
        if not headers and rows:
            headers = [f"字段{i + 1}" for i in range(len(rows[0]))]
        normalized.append((name, headers, rows))

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        ct_overrides = [
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
        ]
        wb_sheets: list[str] = []
        wb_rels: list[str] = [
            '<Relationship Id="rIdStyles" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        ]

        for idx, (name, headers, rows) in enumerate(normalized, start=1):
            ct_overrides.append(
                f'<Override PartName="/xl/worksheets/sheet{idx}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            )
            wb_sheets.append(f'<sheet name="{xml_escape(name)}" sheetId="{idx}" r:id="rId{idx}"/>')
            wb_rels.append(
                f'<Relationship Id="rId{idx}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{idx}.xml"/>'
            )
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", _build_worksheet_xml(headers, rows).encode("utf-8"))

        content_types = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'{"".join(ct_overrides)}'
            "</Types>"
        )
        root_rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>"
        )
        workbook_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{"".join(wb_sheets)}</sheets>'
            "</workbook>"
        )
        workbook_rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'{"".join(wb_rels)}'
            "</Relationships>"
        )

        zf.writestr("[Content_Types].xml", content_types.encode("utf-8"))
        zf.writestr("_rels/.rels", root_rels.encode("utf-8"))
        zf.writestr("xl/workbook.xml", workbook_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels.encode("utf-8"))
        zf.writestr("xl/styles.xml", _XLSX_STYLES_XML.encode("utf-8"))

    return buf.getvalue()


def format_markdown_table(headers: list[str], rows: list[list[Any]], max_rows: int = 12) -> str:
    """将表格转为紧凑 Markdown 表格，供聊天框预览或一键复制。"""
    clean_h = [str(h).replace("|", "/") for h in headers]
    if not clean_h:
        return ""
    lines = [
        "| " + " | ".join(clean_h) + " |",
        "| " + " | ".join("---" for _ in clean_h) + " |",
    ]
    for r in rows[:max_rows]:
        cells = [
            str(r[i] if i < len(r) and r[i] is not None else "").replace("|", "/").replace("\n", " ")[:40]
            for i in range(len(clean_h))
        ]
        lines.append("| " + " | ".join(cells) + " |")
    if len(rows) > max_rows:
        lines.append(f"\n*（共 {len(rows)} 行，此处预览前 {max_rows} 行，完整数据见附件）*")
    return "\n".join(lines)


# =====================================================================
# 2. 标准 OpenXML .docx 生成器（Word / 飞书云文档一键导入）
# =====================================================================

def _docx_paragraph(text: str, *, bold: bool = False, size_half_pt: int = 22, color: str = "1F2329", space_after: int = 120) -> str:
    b_tag = "<w:b/>" if bold else ""
    return (
        "<w:p>"
        f'<w:pPr><w:spacing w:after="{space_after}" w:line="320" w:lineRule="auto"/></w:pPr>'
        "<w:r>"
        "<w:rPr>"
        '<w:rFonts w:ascii="微软雅黑" w:hAnsi="微软雅黑" w:eastAsia="微软雅黑"/>'
        f"{b_tag}"
        f'<w:color w:val="{color}"/>'
        f'<w:sz w:val="{size_half_pt}"/><w:szCs w:val="{size_half_pt}"/>'
        "</w:rPr>"
        f'<w:t xml:space="preserve">{xml_escape(text)}</w:t>'
        "</w:r>"
        "</w:p>"
    )


def build_docx_bytes(title: str, markdown_body: str) -> bytes:
    """将标题与 Markdown 正文生成排版干净的标准 Word .docx 字节流。"""
    paras: list[str] = []
    clean_title = (title or "未命名文档").strip()
    paras.append(_docx_paragraph(clean_title, bold=True, size_half_pt=36, color="1F4E79", space_after=200))
    paras.append(
        _docx_paragraph(
            f"生成时间：{dt.datetime.now().strftime('%Y-%m-%d %H:%M')} · 由 小鸡 CHIRP 生成",
            size_half_pt=18,
            color="646A73",
            space_after=240,
        )
    )

    for raw_line in (markdown_body or "").splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("### "):
            paras.append(_docx_paragraph(stripped[4:].strip(), bold=True, size_half_pt=24, color="1F4E79", space_after=100))
        elif stripped.startswith("## "):
            paras.append(_docx_paragraph(stripped[3:].strip(), bold=True, size_half_pt=28, color="1F4E79", space_after=140))
        elif stripped.startswith("# "):
            paras.append(_docx_paragraph(stripped[2:].strip(), bold=True, size_half_pt=32, color="1F4E79", space_after=160))
        elif stripped.startswith(("- ", "* ", "• ")):
            item = re.sub(r"\*\*(.+?)\*\*", r"\1", stripped[2:].strip())
            paras.append(_docx_paragraph(f"• {item}", size_half_pt=21, space_after=90))
        else:
            clean_p = re.sub(r"\*\*(.+?)\*\*", r"\1", stripped)
            clean_p = re.sub(r"`([^`]+)`", r"\1", clean_p)
            paras.append(_docx_paragraph(clean_p, size_half_pt=21, space_after=110))

    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f'<w:body>{"".join(paras)}'
        '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134"/></w:sectPr>'
        "</w:body></w:document>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types.encode("utf-8"))
        zf.writestr("_rels/.rels", root_rels.encode("utf-8"))
        zf.writestr("word/document.xml", document_xml.encode("utf-8"))
    return buf.getvalue()


# =====================================================================
# 3. 高颜值中文数据图表渲染器（Pillow，支持 bar / hbar / line）
# =====================================================================

def _load_font(size: int) -> Any:
    from PIL import ImageFont  # type: ignore

    for path in _CHINESE_FONT_CANDIDATES:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _fmt_num(v: float) -> str:
    if abs(v) >= 10000 and abs(v) < 100000000:
        return f"{v / 10000:.2f}万".rstrip("0").rstrip(".")
    if float(v).is_integer():
        return f"{int(v):,}"
    return f"{v:,.2f}".rstrip("0").rstrip(".")


def render_chart_png(
    title: str,
    labels: list[str],
    values: list[float],
    *,
    chart_type: str = "hbar",
    subtitle: str = "",
    unit: str = "",
) -> bytes:
    """使用 Pillow 绘制清晰的中文柱状图/水平排行图/折线图，返回 PNG 字节流。"""
    from PIL import Image, ImageDraw  # type: ignore

    if not labels or not values or len(labels) != len(values):
        raise ValueError("图表 labels 和 values 不能为空且长度必须一致。")
    n = min(len(labels), 16)
    labels = [str(x).strip()[:20] or f"项{i + 1}" for i, x in enumerate(labels[:n])]
    nums = [float(v) for v in values[:n]]
    ctype = (chart_type or "hbar").strip().lower()
    if ctype not in ("bar", "hbar", "line"):
        ctype = "hbar"

    bg = (252, 253, 255)
    card_border = (226, 232, 240)
    text_main = (23, 33, 47)
    text_sub = (100, 116, 139)
    grid_color = (229, 235, 242)
    palette = [
        (37, 99, 235),
        (14, 165, 233),
        (16, 185, 129),
        (245, 158, 11),
        (139, 92, 246),
        (236, 72, 153),
    ]

    width = 1080
    height = max(560, 210 + n * 54) if ctype == "hbar" else 640
    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)

    f_title = _load_font(30)
    f_sub = _load_font(17)
    f_label = _load_font(18)
    f_val = _load_font(17)
    f_foot = _load_font(14)

    # 外框与标题区
    draw.rounded_rectangle([(18, 18), (width - 18, height - 18)], radius=18, fill=(255, 255, 255), outline=card_border, width=2)
    draw.text((54, 44), title.strip() or "数据可视化图表", fill=text_main, font=f_title)
    sub_line = subtitle.strip() or (f"单位：{unit}" if unit else f"共 {n} 项数据 · 小鸡 CHIRP 生成")
    draw.text((54, 86), sub_line, fill=text_sub, font=f_sub)

    max_v = max(max(nums), 1e-6)
    min_v = min(min(nums), 0.0)
    span = max(max_v - min_v, 1e-6)

    if ctype == "hbar":
        left_x = 240
        right_x = width - 130
        top_y = 135
        row_h = max(44, (height - top_y - 68) // max(n, 1))
        bar_h = min(30, max(18, int(row_h * 0.56)))

        # 竖向参考网格
        for g in range(5):
            gx = left_x + int((right_x - left_x) * g / 4)
            draw.line([(gx, top_y - 10), (gx, top_y + n * row_h - 6)], fill=grid_color, width=1)

        for idx, (lab, val) in enumerate(zip(labels, nums)):
            cy = top_y + idx * row_h + row_h // 2
            y0 = cy - bar_h // 2
            y1 = cy + bar_h // 2
            bar_w = max(6, int((max(val, 0.0) / max_v) * (right_x - left_x)))
            color = palette[idx % len(palette)] if idx == 0 else palette[0]
            if idx == 0:
                color = (37, 99, 235)
            elif idx == 1:
                color = (59, 130, 246)
            else:
                color = (96, 165, 250)
            draw.text((54, cy - 11), lab[:12], fill=text_main, font=f_label)
            draw.rounded_rectangle([(left_x, y0), (left_x + bar_w, y1)], radius=6, fill=color)
            val_text = f"{_fmt_num(val)}{unit}"
            draw.text((left_x + bar_w + 12, cy - 10), val_text, fill=text_main, font=f_val)
    elif ctype == "bar":
        left_x, right_x = 96, width - 64
        top_y, bottom_y = 145, height - 110
        plot_w = right_x - left_x
        plot_h = bottom_y - top_y
        for g in range(5):
            gy = bottom_y - int(plot_h * g / 4)
            draw.line([(left_x, gy), (right_x, gy)], fill=grid_color, width=1)
            gv = max_v * g / 4
            draw.text((34, gy - 9), _fmt_num(gv), fill=text_sub, font=f_foot)

        step = plot_w / max(n, 1)
        bar_w = max(24, min(68, int(step * 0.54)))
        for idx, (lab, val) in enumerate(zip(labels, nums)):
            cx = int(left_x + step * (idx + 0.5))
            bh = max(4, int((max(val, 0.0) / max_v) * plot_h))
            x0, x1 = cx - bar_w // 2, cx + bar_w // 2
            y0, y1 = bottom_y - bh, bottom_y
            color = palette[idx % len(palette)] if n <= 6 else (37, 99, 235)
            draw.rounded_rectangle([(x0, y0), (x1, y1)], radius=6, fill=color)
            draw.text((cx - 24, y0 - 26), f"{_fmt_num(val)}{unit}", fill=text_main, font=f_val)
            draw.text((cx - min(42, len(lab) * 8), bottom_y + 14), lab[:8], fill=text_main, font=f_label)
    else:  # line
        left_x, right_x = 96, width - 64
        top_y, bottom_y = 145, height - 110
        plot_w = right_x - left_x
        plot_h = bottom_y - top_y
        for g in range(5):
            gy = bottom_y - int(plot_h * g / 4)
            draw.line([(left_x, gy), (right_x, gy)], fill=grid_color, width=1)
            gv = min_v + span * g / 4
            draw.text((34, gy - 9), _fmt_num(gv), fill=text_sub, font=f_foot)

        pts: list[tuple[int, int]] = []
        for idx, val in enumerate(nums):
            px = left_x + int(plot_w * (idx / max(n - 1, 1))) if n > 1 else (left_x + right_x) // 2
            py = bottom_y - int(((val - min_v) / span) * plot_h)
            pts.append((px, py))

        if len(pts) >= 2:
            draw.line(pts, fill=(37, 99, 235), width=4)
        for idx, ((px, py), lab, val) in enumerate(zip(pts, labels, nums)):
            draw.ellipse([(px - 6, py - 6), (px + 6, py + 6)], fill=(255, 255, 255), outline=(37, 99, 235), width=3)
            draw.text((px - 22, py - 28), f"{_fmt_num(val)}{unit}", fill=text_main, font=f_val)
            draw.text((px - min(36, len(lab) * 7), bottom_y + 14), lab[:8], fill=text_main, font=f_label)

    draw.text((54, height - 46), f"生成时间 {dt.datetime.now().strftime('%Y-%m-%d %H:%M')}", fill=text_sub, font=f_foot)
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


# =====================================================================
# 4. 全量表格解析与精准统计引擎（.xlsx / .csv / .tsv）
# =====================================================================

def parse_table_bytes(file_name: str, raw_bytes: bytes, *, max_rows: int = 50000) -> dict[str, Any]:
    """将上传的 .xlsx / .csv / .tsv 解析为结构化 headers + rows（保留全量行用于精准计算）。"""
    if len(raw_bytes) > MAX_FILE_BYTES:
        raise ValueError("表格文件超过 20 MB 上限。")
    ext = Path(file_name).suffix.lower()
    if ext in (".csv", ".tsv"):
        text = _decode_text_bytes(raw_bytes)
        delimiter = "\t" if ext == ".tsv" else ","
        reader = csv.reader(io.StringIO(text), delimiter=delimiter)
        all_rows = [row for row in reader if any(str(c).strip() for c in row)]
        if not all_rows:
            raise ValueError("CSV/TSV 表格内容为空。")
        headers = [str(c).strip() or f"列{i + 1}" for i, c in enumerate(all_rows[0])]
        rows = all_rows[1 : max_rows + 1]
        return {"sheet_name": Path(file_name).stem, "headers": headers, "rows": rows}

    if ext == ".xlsx":
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            names = zf.namelist()
            shared_strings: list[str] = []
            if "xl/sharedStrings.xml" in names:
                ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                for si in ss_root.iter():
                    if si.tag.endswith("}si") or si.tag == "si":
                        parts = [t.text for t in si.iter() if (t.tag.endswith("}t") or t.tag == "t") and t.text]
                        shared_strings.append("".join(parts))

            sheet_files = sorted(n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
            if not sheet_files:
                raise ValueError("Excel 文件未找到可读工作表。")

            s_root = ET.fromstring(zf.read(sheet_files[0]))
            parsed_rows: list[list[str]] = []
            for row in s_root.iter():
                if not (row.tag.endswith("}row") or row.tag == "row"):
                    continue
                cells: list[str] = []
                for c in row:
                    if not (c.tag.endswith("}c") or c.tag == "c"):
                        continue
                    c_type = c.attrib.get("t", "")
                    val_text = ""
                    for child in c:
                        if child.tag.endswith("}v") or child.tag == "v":
                            val_text = (child.text or "").strip()
                        elif child.tag.endswith("}is") or child.tag == "is":
                            val_text = "".join(
                                t.text for t in child.iter() if (t.tag.endswith("}t") or t.tag == "t") and t.text
                            ).strip()
                    if c_type == "s" and val_text.isdigit():
                        s_idx = int(val_text)
                        if 0 <= s_idx < len(shared_strings):
                            val_text = shared_strings[s_idx]
                    col_idx = _col_ref_to_index(c.attrib.get("r", ""))
                    if col_idx is not None and col_idx < 128:
                        while len(cells) < col_idx:
                            cells.append("")
                        if len(cells) == col_idx:
                            cells.append(val_text)
                        else:
                            cells[col_idx] = val_text
                    else:
                        cells.append(val_text)
                while cells and not cells[-1]:
                    cells.pop()
                if any(cells):
                    parsed_rows.append(cells)
                if len(parsed_rows) > max_rows:
                    break
            if not parsed_rows:
                raise ValueError("Excel 第一张工作表为空。")
            headers = [str(c).strip() or f"列{i + 1}" for i, c in enumerate(parsed_rows[0])]
            return {"sheet_name": "Sheet1", "headers": headers, "rows": parsed_rows[1:]}

    raise ValueError(f"当前精准表格分析仅支持 `.xlsx` / `.csv` / `.tsv`（收到 `{ext}`）。")


def _find_col_index(headers: list[str], col_query: str) -> int:
    q = (col_query or "").strip().lower()
    if not q:
        raise ValueError("请指定目标列名。")
    for idx, h in enumerate(headers):
        if h.strip().lower() == q:
            return idx
    for idx, h in enumerate(headers):
        if q in h.strip().lower():
            return idx
    raise ValueError(f"未找到列名「{col_query}」。可用列：{'、'.join(headers[:15])}")


def analyze_table_data(
    table: dict[str, Any],
    *,
    operation: str = "summary",
    group_by: str = "",
    value_col: str = "",
    agg: str = "sum",
    filter_col: str = "",
    filter_op: str = "contains",
    filter_val: str = "",
    top_n: int = 10,
) -> dict[str, Any]:
    """对全量结构化表格执行 100% 精确统计、分组聚合、筛选与排行。"""
    headers: list[str] = list(table.get("headers") or [])
    rows: list[list[Any]] = [list(r) for r in (table.get("rows") or [])]

    def _cell(row: list[Any], idx: int) -> str:
        return str(row[idx]).strip() if idx < len(row) and row[idx] is not None else ""

    # 先执行可选过滤
    if filter_col:
        f_idx = _find_col_index(headers, filter_col)
        op = (filter_op or "contains").strip().lower()
        target_num = _is_numeric_value(filter_val)
        filtered: list[list[Any]] = []
        for r in rows:
            raw_v = _cell(r, f_idx)
            row_num = _is_numeric_value(raw_v)
            matched = False
            if op in ("contains", "in"):
                matched = filter_val.lower() in raw_v.lower()
            elif op in ("==", "=", "eq"):
                matched = (row_num == target_num) if (row_num is not None and target_num is not None) else (raw_v.lower() == filter_val.lower())
            elif op in ("!=", "ne"):
                matched = (row_num != target_num) if (row_num is not None and target_num is not None) else (raw_v.lower() != filter_val.lower())
            elif op in (">", "gt") and row_num is not None and target_num is not None:
                matched = row_num > target_num
            elif op in (">=", "gte") and row_num is not None and target_num is not None:
                matched = row_num >= target_num
            elif op in ("<", "lt") and row_num is not None and target_num is not None:
                matched = row_num < target_num
            elif op in ("<=", "lte") and row_num is not None and target_num is not None:
                matched = row_num <= target_num
            if matched:
                filtered.append(r)
        rows = filtered

    op_name = (operation or "summary").strip().lower()
    top_n = max(1, min(50, int(top_n or 10)))

    if op_name == "filter":
        return {
            "operation": "filter",
            "matched_rows": len(rows),
            "headers": headers,
            "preview_rows": rows[:top_n],
            "export_headers": headers,
            "export_rows": rows,
        }

    if op_name == "group_by" and group_by:
        g_idx = _find_col_index(headers, group_by)
        v_idx = _find_col_index(headers, value_col) if value_col else -1
        agg_mode = (agg or ("sum" if v_idx >= 0 else "count")).strip().lower()

        buckets: dict[str, list[float]] = {}
        counts: dict[str, int] = {}
        for r in rows:
            key = _cell(r, g_idx) or "(空)"
            counts[key] = counts.get(key, 0) + 1
            if v_idx >= 0:
                num = _is_numeric_value(_cell(r, v_idx))
                if num is not None:
                    buckets.setdefault(key, []).append(num)

        out_rows: list[list[Any]] = []
        for k, cnt in counts.items():
            vals = buckets.get(k) or []
            s = sum(vals)
            avg = (s / len(vals)) if vals else 0.0
            mx = max(vals) if vals else 0.0
            mn = min(vals) if vals else 0.0
            if v_idx >= 0:
                out_rows.append([k, cnt, round(s, 4), round(avg, 4), round(mx, 4), round(mn, 4)])
            else:
                out_rows.append([k, cnt])

        sort_col = 1
        if v_idx >= 0:
            sort_col = {"count": 1, "sum": 2, "avg": 3, "max": 4, "min": 5}.get(agg_mode, 2)
        out_rows.sort(key=lambda item: float(item[sort_col]), reverse=True)
        out_headers = (
            [headers[g_idx], "行数", f"{headers[v_idx]}_求和", f"{headers[v_idx]}_均值", f"{headers[v_idx]}_最大", f"{headers[v_idx]}_最小"]
            if v_idx >= 0
            else [headers[g_idx], "行数"]
        )
        return {
            "operation": "group_by",
            "total_rows": len(rows),
            "groups_count": len(out_rows),
            "headers": out_headers,
            "rows": out_rows[:top_n],
            "export_headers": out_headers,
            "export_rows": out_rows,
        }

    if op_name == "top" and value_col:
        v_idx = _find_col_index(headers, value_col)
        scored: list[tuple[float, list[Any]]] = []
        for r in rows:
            num = _is_numeric_value(_cell(r, v_idx))
            if num is not None:
                scored.append((num, r))
        reverse = (agg or "desc").strip().lower() not in ("asc", "min")
        scored.sort(key=lambda x: x[0], reverse=reverse)
        top_rows = [r for _, r in scored[:top_n]]
        return {
            "operation": "top",
            "total_rows": len(rows),
            "headers": headers,
            "rows": top_rows,
            "export_headers": headers,
            "export_rows": top_rows,
        }

    # 默认 summary：全表画像 + 数值列精确统计 + 类别列 Top3
    numeric_stats: list[dict[str, Any]] = []
    categorical_stats: list[dict[str, Any]] = []
    for idx, h in enumerate(headers):
        nums: list[float] = []
        freq: dict[str, int] = {}
        non_empty = 0
        for r in rows:
            v = _cell(r, idx)
            if not v:
                continue
            non_empty += 1
            num = _is_numeric_value(v)
            if num is not None:
                nums.append(num)
            freq[v] = freq.get(v, 0) + 1
        if nums and len(nums) >= max(1, int(non_empty * 0.6)):
            numeric_stats.append(
                {
                    "column": h,
                    "count": len(nums),
                    "sum": round(sum(nums), 4),
                    "avg": round(sum(nums) / len(nums), 4),
                    "min": round(min(nums), 4),
                    "max": round(max(nums), 4),
                }
            )
        else:
            top_vals = sorted(freq.items(), key=lambda x: x[1], reverse=True)[:3]
            categorical_stats.append(
                {
                    "column": h,
                    "non_empty": non_empty,
                    "unique": len(freq),
                    "top_values": [{"value": k, "count": c} for k, c in top_vals],
                }
            )

    return {
        "operation": "summary",
        "total_rows": len(rows),
        "total_cols": len(headers),
        "headers": headers,
        "numeric_stats": numeric_stats[:12],
        "categorical_stats": categorical_stats[:10],
        "sample_rows": rows[:5],
    }


# =====================================================================
# 5. 安全电脑本机工作区文件检索（只读 + 白名单根目录 + 敏感文件红线）
# =====================================================================

def is_sensitive_filename(path: Path) -> bool:
    name_low = path.name.lower()
    if name_low.startswith(".env"):
        return True
    for pat in _FORBIDDEN_FILE_PATTERNS:
        if pat in name_low:
            return True
    return False


def validate_safe_local_file(file_path: str | Path, allowed_roots: list[Path]) -> Path:
    """校验目标文件严格位于允许的白名单根目录内，且非敏感文件、非超限文件。"""
    candidate = Path(file_path).expanduser().resolve()
    if not candidate.is_file():
        raise ValueError(f"未找到文件：{file_path}")
    if is_sensitive_filename(candidate):
        raise ValueError("出于安全红线，禁止通过机器人外发 `.env`、密钥、数据库或敏感配置文件。")
    if candidate.stat().st_size > MAX_FILE_BYTES:
        raise ValueError("文件超过 20 MB，暂不支持直接发回飞书。")

    resolved_roots = [Path(r).expanduser().resolve() for r in allowed_roots if r]
    for root in resolved_roots:
        try:
            candidate.relative_to(root)
            return candidate
        except ValueError:
            continue
    raise ValueError("目标文件不在允许的本机取件白名单目录内（出于安全保护已拦截）。")


def search_workspace_files(
    query: str,
    allowed_roots: list[Path],
    *,
    limit: int = 10,
    max_depth: int = 4,
) -> list[dict[str, Any]]:
    """在安全白名单目录内按文件名关键词搜索可发送的本机文件。"""
    q = (query or "").strip().lower()
    tokens = [t for t in re.split(r"\s+", q) if t]
    results: list[dict[str, Any]] = []
    seen: set[str] = set()

    for raw_root in allowed_roots:
        root = Path(raw_root).expanduser()
        if not root.is_dir():
            continue
        root_resolved = root.resolve()
        root_depth = len(root_resolved.parts)
        for dirpath, dirnames, filenames in os.walk(root_resolved):
            cur_path = Path(dirpath)
            depth = len(cur_path.parts) - root_depth
            dirnames[:] = [
                d for d in dirnames
                if d not in _FORBIDDEN_DIR_NAMES and not d.startswith(".") and depth < max_depth
            ]
            for fn in filenames:
                fpath = cur_path / fn
                if is_sensitive_filename(fpath):
                    continue
                low_name = fn.lower()
                low_full = str(fpath).lower()
                if tokens and not all((t in low_name or t in low_full) for t in tokens):
                    continue
                key = str(fpath)
                if key in seen:
                    continue
                try:
                    st = fpath.stat()
                except OSError:
                    continue
                if st.st_size > MAX_FILE_BYTES:
                    continue
                seen.add(key)
                score = 2 if (q and q in low_name) else 1
                results.append(
                    {
                        "name": fn,
                        "path": key,
                        "size_kb": round(st.st_size / 1024, 1),
                        "modified": dt.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                        "_score": score,
                        "_mtime": st.st_mtime,
                    }
                )
                if len(results) >= 120:
                    break

    results.sort(key=lambda item: (item["_score"], item["_mtime"]), reverse=True)
    return [
        {k: v for k, v in item.items() if not k.startswith("_")}
        for item in results[: max(1, min(20, limit))]
    ]


def save_deliverable(output_dir: Path, filename: str, raw_bytes: bytes) -> Path:
    """将生成的交付物安全落盘到 data/deliverables 目录，返回最终路径。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    safe = sanitize_filename(filename)
    stem = Path(safe).stem
    suf = Path(safe).suffix
    stamp = dt.datetime.now().strftime("%m%d_%H%M%S")
    target = output_dir / f"{stem}_{stamp}{suf}"
    target.write_bytes(raw_bytes)
    return target
