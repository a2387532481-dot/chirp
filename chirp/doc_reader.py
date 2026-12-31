"""办公文档正文提取模块（支持 PDF / Word .docx / Excel .xlsx / 纯文本，零重量级 C 依赖）。"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

MAX_FILE_BYTES = 20 * 1024 * 1024  # 20 MB 安全上限

TEXT_EXTENSIONS = {
    ".txt",
    ".md",
    ".markdown",
    ".csv",
    ".tsv",
    ".json",
    ".yaml",
    ".yml",
    ".log",
    ".py",
    ".js",
    ".ts",
    ".html",
    ".css",
    ".xml",
    ".ini",
    ".env",
    ".sql",
}


def _decode_text_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_docx(raw: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        if "word/document.xml" not in zf.namelist():
            raise ValueError("Word 文件缺少 word/document.xml 内容。")
        root = ET.fromstring(zf.read("word/document.xml"))

    paragraphs: list[str] = []
    for p in root.iter():
        if p.tag.endswith("}p") or p.tag == "p":
            texts = [t.text for t in p.iter() if (t.tag.endswith("}t") or t.tag == "t") and t.text]
            line = "".join(texts).strip()
            if line:
                paragraphs.append(line)
    return "\n".join(paragraphs)


def _col_ref_to_index(cell_ref: str) -> int | None:
    """将 Excel 单元格坐标（如 'C12' / 'AA3'）转为 0-based 列索引。"""
    col = 0
    found = False
    for ch in cell_ref:
        if ch.isalpha():
            col = col * 26 + (ord(ch.upper()) - ord("A") + 1)
            found = True
        else:
            break
    return (col - 1) if found else None


def _extract_xlsx(raw: bytes, max_rows: int = 200) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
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

        lines: list[str] = []
        for idx, sf in enumerate(sheet_files[:3], start=1):
            lines.append(f"=== 工作表 {idx} ===")
            s_root = ET.fromstring(zf.read(sf))
            row_count = 0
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
                    if col_idx is not None and col_idx < 64:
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
                    lines.append(" | ".join(cells))
                    row_count += 1
                if row_count >= max_rows:
                    lines.append("……（表格行数较多，已截断）")
                    break
        return "\n".join(lines)


def _extract_pdf(raw: bytes, max_pages: int = 40) -> str:
    try:
        from pypdf import PdfReader  # type: ignore
    except ImportError as exc:
        raise ValueError("当前环境缺少 pypdf 依赖，无法解析 PDF 文件。") from exc

    reader = PdfReader(io.BytesIO(raw))
    pages: list[str] = []
    for idx, page in enumerate(reader.pages[:max_pages], start=1):
        text = (page.extract_text() or "").strip()
        if text:
            pages.append(f"[第 {idx} 页]\n{text}")
    if len(reader.pages) > max_pages:
        pages.append(f"……（共 {len(reader.pages)} 页，仅提取前 {max_pages} 页）")
    return "\n\n".join(pages)


def extract_document_full_text(file_name: str, raw_bytes: bytes, max_chars: int = 120000) -> str:
    """提取文档尽量完整的正文（上限 12 万字），供本地 RAG 知识库全量分块索引使用。"""
    if len(raw_bytes) > MAX_FILE_BYTES:
        raise ValueError("文件超过 20 MB 上限，暂不支持直接解析。")

    ext = Path(file_name).suffix.lower()
    if ext == ".pdf":
        text = _extract_pdf(raw_bytes, max_pages=120)
    elif ext == ".docx":
        text = _extract_docx(raw_bytes)
    elif ext == ".xlsx":
        text = _extract_xlsx(raw_bytes, max_rows=1000)
    elif ext in TEXT_EXTENSIONS or not ext:
        text = _decode_text_bytes(raw_bytes)
    else:
        raise ValueError(
            f"暂不支持直接解析 `{ext}` 格式文件（目前支持：PDF、Word .docx、Excel .xlsx、TXT、MD、CSV、JSON、代码/日志）。"
        )

    cleaned = text.strip()
    if not cleaned:
        return "（未能从该文件中提取到可读文本，可能是纯扫描图片型 PDF 或空文件）"
    if len(cleaned) > max_chars:
        return cleaned[:max_chars].rstrip()
    return cleaned


def extract_document_text(file_name: str, raw_bytes: bytes, max_chars: int = 8000) -> str:
    """根据扩展名提取文件正文文本并安全截断（截断时明确告知总字数与 RAG 索引能力）。"""
    cleaned = extract_document_full_text(file_name, raw_bytes, max_chars=max(max_chars, 120000))
    if len(cleaned) > max_chars:
        return (
            cleaned[:max_chars].rstrip()
            + f"\n\n……（文档全文共约 {len(cleaned)} 字，此处展示前 {max_chars} 字；全文已分块写入本地知识库，可调用 search_knowledge_base 查后半段细节）"
        )
    return cleaned
