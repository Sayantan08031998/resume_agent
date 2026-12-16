"""Resume text extraction: PDF, DOCX, Markdown, plain text."""
from __future__ import annotations

import io
import re
from pathlib import Path
from typing import Optional

SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".md", ".markdown", ".txt"}


class ExtractionError(Exception):
    """Raised when a file cannot be parsed into text."""


def extract_text(path: Path) -> str:
    """Extract raw text from a resume file. Raises ExtractionError on failure."""
    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        raise ExtractionError(f"unsupported extension '{path.suffix}'")
    try:
        if suffix == ".pdf":
            return _extract_pdf(path)
        if suffix == ".docx":
            return _extract_docx(path)
        return _extract_plain(path)
    except ExtractionError:
        raise
    except Exception as exc:  # noqa: BLE001 - normalize all parser errors
        raise ExtractionError(f"{type(exc).__name__}: {exc}") from exc


# ----------------------------------------------------------------- helpers
def _extract_pdf(path: Path) -> str:
    """pypdf first (fast); fall back to pdfplumber for tricky layouts."""
    text = ""
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        pages = [page.extract_text() or "" for page in reader.pages]
        text = "\n".join(pages)
    except Exception:  # noqa: BLE001
        text = ""

    if len(text.strip()) >= 80:
        return text

    # fallback: pdfplumber handles multi-column / table-heavy resumes better
    try:
        import pdfplumber

        with pdfplumber.open(str(path)) as pdf:
            text = "\n".join((page.extract_text() or "") for page in pdf.pages)
    except Exception as exc:  # noqa: BLE001
        if not text:
            raise ExtractionError(f"PDF extraction failed: {exc}") from exc
    return text


def _extract_docx(path: Path) -> str:
    """python-docx: paragraphs + tables (skills often live in tables)."""
    import docx  # type: ignore

    document = docx.Document(str(path))
    parts: list[str] = [p.text for p in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    return "\n".join(parts)


def _extract_plain(path: Path) -> str:
    """Markdown / TXT — read with encoding fallback."""
    data = path.read_bytes()
    for encoding in ("utf-8", "utf-8-sig", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ExtractionError("could not decode file as utf-8/latin-1")


# ------------------------------------------------------- section splitting
SECTION_ALIASES = {
    "summary": ["summary", "profile", "objective", "about", "about me"],
    "experience": [
        "experience", "work experience", "professional experience",
        "employment", "employment history", "work history", "career history",
    ],
    "education": ["education", "academic background", "academics", "educational qualification"],
    "projects": ["projects", "personal projects", "key projects", "side projects"],
    "skills": [
        "skills", "technical skills", "core skills", "skill set",
        "technologies", "technical expertise", "competencies",
    ],
    "certifications": ["certifications", "certificates", "licenses", "courses"],
    "achievements": ["achievements", "awards", "honors", "accomplishments"],
    "publications": ["publications", "papers", "research"],
    "languages": ["languages", "spoken languages"],
    "interests": ["interests", "hobbies", "activities"],
}


def split_sections(text: str) -> dict[str, str]:
    """Split resume text into logical sections keyed by canonical name.

    Handles ALL-CAPS, Title Case and trailing ':' headers.
    """
    lines = text.splitlines()
    # match "EXPERIENCE", "Experience:", "## Work Experience", "### SKILLS ---"
    header_pattern = re.compile(r"^\s*#{0,6}\s*-?\s*([A-Z][A-Za-z /&,+\-]{1,60}?)\s*:?\s*-{0,4}\s*$")
    alias_to_section: dict[str, str] = {}
    for section, aliases in SECTION_ALIASES.items():
        for alias in aliases:
            alias_to_section[alias] = section

    sections: dict[str, list[str]] = {}
    current = "header"
    sections[current] = []

    for line in lines:
        candidate = line.strip().lstrip("#").strip().strip("-").strip()
        match = header_pattern.match(line)
        if match:
            key = re.sub(r"\s+", " ", candidate).lower().rstrip(":").strip()
            if key in alias_to_section:
                current = alias_to_section[key]
                sections.setdefault(current, [])
                continue
        sections[current].append(line)

    return {name: "\n".join(lines_).strip() for name, lines_ in sections.items() if lines_}


def normalize_text(text: str) -> str:
    """Lowercase + collapse whitespace + strip bullets/markdown noise."""
    text = text.replace("|", " ").replace("•", " ").replace("●", " ")
    text = re.sub(r"[#*_`>]+", " ", text)
    text = re.sub(r"[\u2013\u2014\u2022]", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.lower().strip()


def clean_filename(name: str) -> str:
    """Filesystem-safe candidate name for routed files."""
    name = re.sub(r"[^\w\s.\-]", "", name).strip()
    return re.sub(r"\s+", "_", name) or "candidate"


def safe_read(path: Path, max_bytes: int = 10 * 1024 * 1024) -> Optional[str]:
    """Read a text file if it exists and is small enough; else None."""
    try:
        if not path.is_file() or path.stat().st_size > max_bytes:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
