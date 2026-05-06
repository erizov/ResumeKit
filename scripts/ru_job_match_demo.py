"""
Demo script: pick one open RU vacancy and tailor resume + cover letter.

This script is intended for local testing. It:
- Fetches one open vacancy page from a RU job site (career.habr.com)
- Runs ResumeKit tailoring using your local resume facts (DOCX)
- Saves adjusted resume and a relevant cover letter (both in Russian)

Usage (PowerShell):
    python .\\scripts\\ru_job_match_demo.py

Optional environment variables:
    JOB_QUERY="Python FastAPI"    # search query (Habr Career)
    RESUME_PATH="ResumeEugeneRizov.docx"
    OUT_DIR="output"

Notes:
    - This script generates a deterministic, more "human" RU output,
      based on your existing resume facts and vacancy keywords.
    - It also runs the output through the local humanizer (no network).
"""

from __future__ import annotations

import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Iterable, Tuple

import httpx
from bs4 import BeautifulSoup
from docx import Document

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_PROJECT_ROOT))

# Ensure Russian output works in Windows consoles.
stdout_reconfigure = getattr(sys.stdout, "reconfigure", None)
if callable(stdout_reconfigure):
    stdout_reconfigure(encoding="utf-8", errors="replace")

# Default to stub tailoring unless user explicitly enabled OpenAI.
from app.schemas import LanguageCode
from app.schemas import RecommendOptions
from app.schemas import TargetRole
from app.services.humanizer import humanize_text
from app.services.keyword_coverage import compute_coverage


_DEFAULT_QUERY = "Python FastAPI"
_DEFAULT_RESUME_PATH = "ResumeEugeneRizov.docx"
_DEFAULT_OUT_DIR = "output"
_MAX_KEYWORDS = 10
_MAX_EXPERIENCE_BULLETS = 8
_MAX_BULLET_LEN = 200
_MAX_EXPERIENCE_LINES = 14
_MAX_EDU_LINES = 6
_MAX_RESUME_CHARS = 5200


def _get_text(url: str) -> str:
    headers = {"User-Agent": "Mozilla/5.0"}
    with httpx.Client(timeout=20.0, headers=headers, follow_redirects=True) as c:
        resp = c.get(url)
        resp.raise_for_status()
        return resp.text


def _pick_one_habr_career_vacancy_url(query: str) -> str:
    search_url = "https://career.habr.com/vacancies"
    html = _get_text(f"{search_url}?q={httpx.QueryParams({'q': query})['q']}")
    soup = BeautifulSoup(html, "lxml")

    vacancy_urls: list[str] = []
    for a in soup.find_all("a", href=True):
        # BeautifulSoup types are dynamic; keep it simple for type checkers.
        href = str(getattr(a, "get", lambda _k, _d=None: _d)("href") or "")
        if re.match(r"^/vacancies/\d+", href):
            vacancy_urls.append(href)

    if not vacancy_urls:
        raise RuntimeError(
            "Не нашёл вакансий на career.habr.com по запросу "
            f"{query!r}."
        )

    return "https://career.habr.com" + vacancy_urls[0]


def _fetch_job_text(url: str) -> str:
    html = _get_text(url)
    soup = BeautifulSoup(html, "lxml")
    h1 = soup.find("h1")
    title = ""
    if h1:
        title = " ".join(h1.get_text(" ", strip=True).split())
    text = soup.get_text("\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        raise RuntimeError("Пустой текст вакансии после парсинга HTML")
    if title and title not in text:
        return f"ВАКАНСИЯ: {title}\n\n{text}\n"
    return text + "\n"


def _pick_one_open_position(*, query: str) -> Tuple[str, str]:
    """
    Returns (source_url, job_text).
    """
    url = _pick_one_habr_career_vacancy_url(query)
    job_text = _fetch_job_text(url)
    return url, job_text


def _extract_docx_text(path: Path) -> str:
    document = Document(str(path))
    paragraphs = [p.text for p in document.paragraphs if p.text]
    return "\n".join(paragraphs).strip() + "\n"


def _first_non_empty(lines: Iterable[str]) -> str:
    for line in lines:
        value = line.strip()
        if value:
            return value
    return ""


def _extract_email(text: str) -> str:
    match = re.search(r"[\w.\-+]+@[\w.\-]+\.\w+", text)
    return match.group(0) if match else ""


def _extract_phone(text: str) -> str:
    match = re.search(r"(\+?\d[\d\s()\-\u2013]{8,}\d)", text)
    return match.group(1).strip() if match else ""


def _extract_links(text: str) -> list[str]:
    links = re.findall(r"(https?://\S+)", text)
    cleaned: list[str] = []
    for url in links:
        url = url.strip().rstrip(").,;")
        if url not in cleaned:
            cleaned.append(url)
    return cleaned


def _guess_name(text: str) -> str:
    first = _first_non_empty(text.splitlines()[0:5])
    if not first:
        return ""
    if "@" in first or "http" in first.lower():
        return ""
    if len(first) > 60:
        return ""
    if any(char.isdigit() for char in first):
        return ""
    return first.strip()


def _pick_relevant_bullets(
    *,
    resume_text: str,
    matched_keywords: list[str],
    limit: int,
) -> list[str]:
    lines = [ln.strip() for ln in resume_text.splitlines() if ln.strip()]
    keywords_lower = [k.lower() for k in matched_keywords]

    candidates: list[str] = []
    for line in lines:
        if len(line) < 12:
            continue
        if line.startswith(("http://", "https://")):
            continue
        cleaned = line.lstrip("-•– \t")
        line_lower = cleaned.lower()
        if any(k in line_lower for k in keywords_lower):
            candidates.append(cleaned)

    # De-dup while preserving order
    unique: list[str] = []
    for c in candidates:
        if c not in unique:
            unique.append(c)

    trimmed: list[str] = []
    for item in unique:
        item = " ".join(item.split())
        if len(item) > _MAX_BULLET_LEN:
            # Keep first sentence-ish chunk.
            item = re.split(r"[.!?]\s+", item, maxsplit=1)[0].strip()
        if item and item not in trimmed:
            trimmed.append(item)
        if len(trimmed) >= limit:
            break

    return trimmed


def _extract_section_lines(
    *,
    resume_text: str,
    header: str,
    max_lines: int,
) -> list[str]:
    """
    Best-effort extraction of a section by a single RU header.

    We look for a line that equals the header (case-insensitive), then
    capture subsequent non-empty lines until another ALL-CAPS-like header
    or we hit max_lines.
    """
    lines = [ln.rstrip() for ln in resume_text.splitlines()]
    start_idx: int | None = None
    header_lower = header.strip().lower()

    for i, ln in enumerate(lines):
        if ln.strip().lower() == header_lower:
            start_idx = i + 1
            break

    if start_idx is None:
        return []

    out: list[str] = []
    for ln in lines[start_idx:]:
        s = ln.strip()
        if not s:
            continue
        is_next_header = (
            len(s) <= 32
            and s == s.upper()
            and any(ch.isalpha() for ch in s)
        )
        if is_next_header:
            break
        out.append(s.lstrip("-•– \t"))
        if len(out) >= max_lines:
            break

    cleaned: list[str] = []
    for item in out:
        item = " ".join(item.split())
        if len(item) > _MAX_BULLET_LEN:
            item = re.split(r"[.!?]\s+", item, maxsplit=1)[0].strip()
        if item and item not in cleaned:
            cleaned.append(item)

    return cleaned


def _trim_to_chars(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1].rstrip() + "\n"


def _build_adjusted_resume_ru(
    *,
    resume_text: str,
    job_text: str,
) -> str:
    coverage = compute_coverage(resume_text, job_text)
    matched_raw = coverage.get("matched") or []
    matched: list[str] = []
    for k in matched_raw:
        if k == "NET":
            k = ".NET"
        if k and k not in matched:
            matched.append(k)
    matched = matched[:_MAX_KEYWORDS]

    name = _guess_name(resume_text)
    email = _extract_email(resume_text)
    phone = _extract_phone(resume_text)
    links = _extract_links(resume_text)

    bullets = _pick_relevant_bullets(
        resume_text=resume_text,
        matched_keywords=matched,
        limit=_MAX_EXPERIENCE_BULLETS,
    )

    parts: list[str] = []
    parts.append(name or "Резюме")
    contact_bits = [b for b in [email, phone] if b]
    if contact_bits:
        parts.append("Контакты: " + " · ".join(contact_bits))
    if links:
        parts.append("Ссылки: " + " · ".join(links[:3]))

    parts.append("")
    parts.append("Целевая позиция: Backend-разработчик (Python)")
    parts.append("")

    name_lower = (name or "").strip().lower()
    is_feminine = bool(name_lower) and name_lower.endswith("а")
    focus_phrase = "Сфокусирована" if is_feminine else "Сфокусирован"

    summary_lines: list[str] = []
    if matched:
        summary_lines.append(
            f"{focus_phrase} на backend-разработке и поддержке API."
        )
        summary_lines.append(
            "По требованиям вакансии ближе всего темы: "
            + ", ".join(matched[:6])
            + "."
        )
    else:
        summary_lines.append(
            f"{focus_phrase} на backend-разработке и поддержке API."
        )

    parts.append("Кратко:")
    for ln in summary_lines:
        parts.append(f"- {ln}")

    if matched:
        parts.append("")
        parts.append("Ключевые навыки:")
        for k in matched:
            parts.append(f"- {k}")

    if bullets:
        parts.append("")
        parts.append("Релевантный опыт:")
        for b in bullets:
            parts.append(f"- {b}")

    exp_lines = _extract_section_lines(
        resume_text=resume_text,
        header="ОПЫТ",
        max_lines=_MAX_EXPERIENCE_LINES,
    )
    if exp_lines:
        parts.append("")
        parts.append("Опыт:")
        for ln in exp_lines:
            parts.append(f"- {ln}")

    edu_lines = _extract_section_lines(
        resume_text=resume_text,
        header="ОБРАЗОВАНИЕ",
        max_lines=_MAX_EDU_LINES,
    )
    if edu_lines:
        parts.append("")
        parts.append("Образование:")
        for ln in edu_lines:
            parts.append(f"- {ln}")

    adjusted = "\n".join(parts).strip() + "\n"
    adjusted = _trim_to_chars(adjusted, _MAX_RESUME_CHARS)
    return humanize_text(adjusted, language="ru", apply_variations=True)


def _build_cover_letter_ru(
    *,
    resume_text: str,
    job_text: str,
    vacancy_source_url: str,
) -> str:
    coverage = compute_coverage(resume_text, job_text)
    matched_raw = (coverage.get("matched") or [])[:_MAX_KEYWORDS]
    matched: list[str] = []
    for k in matched_raw:
        if k == "NET":
            k = ".NET"
        if k and k not in matched:
            matched.append(k)

    name = _guess_name(resume_text) or ""
    email = _extract_email(resume_text)
    phone = _extract_phone(resume_text)

    bullets = _pick_relevant_bullets(
        resume_text=resume_text,
        matched_keywords=matched,
        limit=3,
    )

    skill_line = ", ".join(matched[:6]) if matched else "backend-разработка"

    parts: list[str] = []
    parts.append("Здравствуйте!")
    parts.append("")
    parts.append("Откликаюсь на вакансию по ссылке ниже.")
    parts.append(f"Ссылка: {vacancy_source_url}")
    parts.append("")
    parts.append(
        "По описанию у вас важны: "
        f"{skill_line}. По моему резюме это как раз те темы, "
        "с которыми я регулярно работал(а)."
    )

    if bullets:
        parts.append("")
        parts.append("Несколько релевантных фактов из моего опыта:")
        for b in bullets:
            parts.append(f"- {b}")

    parts.append("")
    parts.append(
        "Если интересно, могу быстро рассказать подробнее про "
        "последний похожий кейс и показать примеры кода/решений."
    )
    parts.append("")
    parts.append("С уважением,")
    parts.append(name or "Евгений")
    if email or phone:
        parts.append("")
        contact_bits = [b for b in [email, phone] if b]
        parts.append("Контакты: " + " · ".join(contact_bits))

    letter = "\n".join(parts).strip() + "\n"
    return humanize_text(letter, language="ru", apply_variations=True)


def main() -> int:
    query = os.getenv("JOB_QUERY", _DEFAULT_QUERY)
    resume_path = Path(os.getenv("RESUME_PATH", _DEFAULT_RESUME_PATH))
    out_dir = Path(os.getenv("OUT_DIR", _DEFAULT_OUT_DIR))

    if not resume_path.exists():
        raise FileNotFoundError(
            "Не найден файл резюме. Укажите RESUME_PATH или положите "
            f"файл в корень проекта: {resume_path}"
        )

    source_url, job_text = _pick_one_open_position(query=query)
    resume_text = _extract_docx_text(resume_path)

    now = datetime.now().strftime("%Y%m%d.%H.%M.%S")
    run_dir = out_dir / f"hh_demo_{now}"
    run_dir.mkdir(parents=True, exist_ok=True)

    (run_dir / "vacancy_source.txt").write_text(
        f"Источник: {source_url}\n",
        encoding="utf-8",
    )
    (run_dir / "job_description_ru.txt").write_text(job_text, encoding="utf-8")
    adjusted_resume = _build_adjusted_resume_ru(
        resume_text=resume_text,
        job_text=job_text,
    )
    (run_dir / "tailored_resume_ru.txt").write_text(
        adjusted_resume,
        encoding="utf-8",
    )

    cover_letter_text = _build_cover_letter_ru(
        resume_text=resume_text,
        job_text=job_text,
        vacancy_source_url=source_url,
    )

    (run_dir / "cover_letter_ru.txt").write_text(
        cover_letter_text + "\n",
        encoding="utf-8",
    )

    print("Готово.")
    print(f"Вакансия (источник): {source_url}")
    print(f"Папка результата: {run_dir}")
    print("Файлы:")
    print("- job_description_ru.txt")
    print("- tailored_resume_ru.txt")
    print("- cover_letter_ru.txt")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

