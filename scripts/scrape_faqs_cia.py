#!/usr/bin/env python3
"""
Scrape the FAQS.org CIA released documents mirror into structured local files.

Default behavior:
- refresh index metadata for all periods/documents
- do not download document bodies unless --fetch-documents is set

Design goals:
- resumable long-running full-text crawl
- atomic writes to avoid corrupt partial files
- minimal dependencies (standard library only)
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import random
import re
import sys
import time
from dataclasses import dataclass, asdict
from datetime import datetime
from pathlib import Path
from typing import Iterable, List, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import Request, urlopen


BASE_URL = "http://www.faqs.org/cia/"
USER_AGENT = "Mozilla/5.0 (compatible; qingbao-faqs-cia-scraper/1.0)"


INDEX_LINK_RE = re.compile(r"<a href='index_(\d+)\.html'>(.*?)</a>", re.I | re.S)
DOC_LIST_RE = re.compile(
    r"<div class='articlelistitem'><a href='([^']+)'>(.*?)</a></div>\s*"
    r"<div class='articlelistitemd'>released date ([^<]+)</div>",
    re.I | re.S,
)
CREATED_RE = re.compile(r"<h2>Created:\s*(.*?)</h2>", re.I | re.S)
PERIOD_IN_DOC_RE = re.compile(r"Documents released in period:\s*(.*?)</a>", re.I | re.S)
TEXT_SECTION_RE = re.compile(
    r"<h3>OCR scan of the original document, errors are possible</h3>(.*?)"
    r"<a href=\"http://www\.foia\.cia\.gov/browse_docs\.asp\?doc_no=.*?\".*?>Original document\.</a>",
    re.I | re.S,
)
PARAGRAPH_RE = re.compile(r"<p>(.*?)</p>", re.I | re.S)
TAG_RE = re.compile(r"<[^>]+>")


@dataclass
class PeriodRecord:
    period_id: int
    label: str
    index_url: str


@dataclass
class MetadataRecord:
    doc_no: str
    title: str
    release_date: Optional[str]
    release_date_raw: str
    period_id: int
    period_label: str
    mirror_path: str
    mirror_url: str
    foia_url: Optional[str]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Scrape FAQS.org CIA released documents")
    parser.add_argument("--base-url", default=BASE_URL, help="Base URL of the FAQS CIA mirror")
    parser.add_argument(
        "--output-dir",
        default="data/faqs_cia",
        help="Output directory relative to repo root or absolute path",
    )
    parser.add_argument(
        "--fetch-documents",
        action="store_true",
        help="Fetch document full text into documents/*.json",
    )
    parser.add_argument(
        "--max-documents",
        type=int,
        default=0,
        help="Limit number of documents to fetch in this run; 0 means no limit",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.4,
        help="Base delay in seconds between requests",
    )
    parser.add_argument(
        "--jitter",
        type=float,
        default=0.15,
        help="Random extra delay in seconds added to each request",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=4,
        help="Request retries before giving up",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="HTTP timeout in seconds",
    )
    parser.add_argument(
        "--overwrite-documents",
        action="store_true",
        help="Re-download documents even if documents/<doc_no>.json already exists",
    )
    parser.add_argument(
        "--skip-metadata-refresh",
        action="store_true",
        help="Use existing metadata files and only fetch documents",
    )
    return parser.parse_args()


def decode_text(value: str) -> str:
    return html.unescape(value).strip()


def normalize_whitespace(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def parse_date(value: str) -> Optional[str]:
    value = value.strip()
    if not value:
        return None
    try:
        return datetime.strptime(value, "%m/%d/%Y").strftime("%Y-%m-%d")
    except ValueError:
        return None


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="")
    tmp.replace(path)


def atomic_write_json(path: Path, payload: object) -> None:
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))


def build_request(url: str) -> Request:
    return Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Connection": "close",
        },
    )


def fetch_html(url: str, *, delay: float, jitter: float, retries: int, timeout: float) -> str:
    last_error: Optional[Exception] = None
    for attempt in range(retries + 1):
        if delay > 0:
            time.sleep(delay + (random.random() * jitter if jitter > 0 else 0))
        try:
            with urlopen(build_request(url), timeout=timeout) as response:
                raw = response.read()
            return raw.decode("utf-8", errors="replace")
        except (HTTPError, URLError, TimeoutError) as exc:
            last_error = exc
            if attempt >= retries:
                break
            backoff = min(30.0, (2 ** attempt) + random.random())
            time.sleep(backoff)
    raise RuntimeError(f"Failed to fetch {url}: {last_error}")


def extract_periods(index_html: str, base_url: str) -> List[PeriodRecord]:
    periods: List[PeriodRecord] = []
    for match in INDEX_LINK_RE.finditer(index_html):
        period_id = int(match.group(1))
        label = decode_text(match.group(2))
        periods.append(
            PeriodRecord(
                period_id=period_id,
                label=label,
                index_url=urljoin(base_url, f"index_{period_id}.html"),
            )
        )
    periods.sort(key=lambda x: x.period_id)
    return periods


def extract_metadata(period_html: str, period: PeriodRecord, base_url: str) -> List[MetadataRecord]:
    rows: List[MetadataRecord] = []
    for match in DOC_LIST_RE.finditer(period_html):
        mirror_path = decode_text(match.group(1))
        title = decode_text(match.group(2))
        release_date_raw = decode_text(match.group(3))
        parts = mirror_path.split("/")
        doc_no = parts[2] if len(parts) >= 3 else ""
        rows.append(
            MetadataRecord(
                doc_no=doc_no,
                title=title,
                release_date=parse_date(release_date_raw),
                release_date_raw=release_date_raw,
                period_id=period.period_id,
                period_label=period.label,
                mirror_path=mirror_path,
                mirror_url=urljoin(base_url, mirror_path),
                foia_url=f"http://www.foia.cia.gov/browse_docs.asp?doc_no={doc_no}" if doc_no else None,
            )
        )
    return rows


def extract_paragraphs(text_section_html: str) -> List[str]:
    paragraphs: List[str] = []
    for match in PARAGRAPH_RE.finditer(text_section_html):
        text = TAG_RE.sub(" ", match.group(1))
        text = decode_text(text)
        text = normalize_whitespace(text)
        if text:
            paragraphs.append(text)
    return paragraphs


def parse_document_html(doc_html: str, metadata: MetadataRecord) -> dict:
    created_match = CREATED_RE.search(doc_html)
    period_match = PERIOD_IN_DOC_RE.search(doc_html)
    text_match = TEXT_SECTION_RE.search(doc_html)

    paragraphs = extract_paragraphs(text_match.group(1)) if text_match else []
    created_raw = decode_text(created_match.group(1)) if created_match else ""
    period_label = decode_text(period_match.group(1)) if period_match else metadata.period_label

    return {
        "doc_no": metadata.doc_no,
        "title": metadata.title,
        "release_date": metadata.release_date,
        "created_date": parse_date(created_raw),
        "period_id": metadata.period_id,
        "period_label": period_label,
        "mirror_url": metadata.mirror_url,
        "foia_url": metadata.foia_url,
        "ocr_warning": True,
        "paragraph_count": len(paragraphs),
        "text": "\n\n".join(paragraphs),
        "paragraphs": paragraphs,
    }


def write_metadata_files(output_dir: Path, periods: List[PeriodRecord], metadata_rows: List[MetadataRecord]) -> None:
    periods_path = output_dir / "periods.json"
    metadata_jsonl_path = output_dir / "documents_metadata.jsonl"
    metadata_csv_path = output_dir / "documents_metadata.csv"

    atomic_write_json(periods_path, [asdict(x) for x in periods])

    jsonl_text = "\n".join(json.dumps(asdict(row), ensure_ascii=False) for row in metadata_rows) + "\n"
    atomic_write_text(metadata_jsonl_path, jsonl_text)

    tmp_csv = metadata_csv_path.with_suffix(metadata_csv_path.suffix + ".tmp")
    with tmp_csv.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(asdict(metadata_rows[0]).keys()) if metadata_rows else [])
        if metadata_rows:
            writer.writeheader()
            for row in metadata_rows:
                writer.writerow(asdict(row))
    tmp_csv.replace(metadata_csv_path)


def load_metadata_from_jsonl(path: Path) -> List[MetadataRecord]:
    rows: List[MetadataRecord] = []
    if not path.exists():
        raise FileNotFoundError(f"Metadata file not found: {path}")
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rows.append(MetadataRecord(**json.loads(line)))
    return rows


def iter_target_metadata(rows: List[MetadataRecord], max_documents: int) -> Iterable[MetadataRecord]:
    if max_documents and max_documents > 0:
        return rows[:max_documents]
    return rows


def write_manifest(
    output_dir: Path,
    *,
    source: str,
    period_count: int,
    document_count: int,
    documents_fetched: int,
    documents_skipped: int,
    documents_saved_total: int,
) -> None:
    manifest = {
        "source": source,
        "scraped_at": datetime.now().isoformat(timespec="seconds"),
        "period_count": period_count,
        "document_count": document_count,
        "documents_fetched": documents_fetched,
        "documents_skipped": documents_skipped,
        "documents_saved_total": documents_saved_total,
        "output_files": [
            "periods.json",
            "documents_metadata.jsonl",
            "documents_metadata.csv",
            "documents/*.json",
        ],
    }
    atomic_write_json(output_dir / "manifest.json", manifest)


def main() -> int:
    args = parse_args()
    repo_root = Path(__file__).resolve().parent.parent
    output_dir = Path(args.output_dir)
    if not output_dir.is_absolute():
        output_dir = repo_root / output_dir
    output_dir.mkdir(parents=True, exist_ok=True)

    documents_dir = output_dir / "documents"
    documents_dir.mkdir(parents=True, exist_ok=True)

    base_url = args.base_url.rstrip("/") + "/"
    metadata_jsonl_path = output_dir / "documents_metadata.jsonl"
    periods_json_path = output_dir / "periods.json"

    periods: List[PeriodRecord]
    metadata_rows: List[MetadataRecord]

    if args.skip_metadata_refresh:
        metadata_rows = load_metadata_from_jsonl(metadata_jsonl_path)
        if periods_json_path.exists():
            periods_data = json.loads(periods_json_path.read_text(encoding="utf-8"))
            periods = [PeriodRecord(**row) for row in periods_data]
        else:
            periods = []
    else:
        index_html = fetch_html(
            urljoin(base_url, "index.html"),
            delay=args.delay,
            jitter=args.jitter,
            retries=args.retries,
            timeout=args.timeout,
        )
        periods = extract_periods(index_html, base_url)

        metadata_rows = []
        for period in periods:
            period_html = fetch_html(
                period.index_url,
                delay=args.delay,
                jitter=args.jitter,
                retries=args.retries,
                timeout=args.timeout,
            )
            metadata_rows.extend(extract_metadata(period_html, period, base_url))

        write_metadata_files(output_dir, periods, metadata_rows)

    documents_fetched = 0
    documents_skipped = 0

    if args.fetch_documents:
        for row in iter_target_metadata(metadata_rows, args.max_documents):
            if not row.doc_no:
                continue

            output_path = documents_dir / f"{row.doc_no}.json"
            if output_path.exists() and not args.overwrite_documents:
                documents_skipped += 1
                continue

            doc_html = fetch_html(
                row.mirror_url,
                delay=args.delay,
                jitter=args.jitter,
                retries=args.retries,
                timeout=args.timeout,
            )
            payload = parse_document_html(doc_html, row)
            atomic_write_json(output_path, payload)
            documents_fetched += 1

            if documents_fetched % 100 == 0:
                saved_total = len(list(documents_dir.glob("*.json")))
                write_manifest(
                    output_dir,
                    source=urljoin(base_url, "index.html"),
                    period_count=len(periods),
                    document_count=len(metadata_rows),
                    documents_fetched=documents_fetched,
                    documents_skipped=documents_skipped,
                    documents_saved_total=saved_total,
                )

    saved_total = len(list(documents_dir.glob("*.json")))
    write_manifest(
        output_dir,
        source=urljoin(base_url, "index.html"),
        period_count=len(periods),
        document_count=len(metadata_rows),
        documents_fetched=documents_fetched,
        documents_skipped=documents_skipped,
        documents_saved_total=saved_total,
    )

    print(f"Periods: {len(periods)}")
    print(f"Metadata rows: {len(metadata_rows)}")
    print(f"Documents fetched: {documents_fetched}")
    print(f"Documents skipped: {documents_skipped}")
    print(f"Documents saved total: {saved_total}")
    print(f"Output: {output_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
