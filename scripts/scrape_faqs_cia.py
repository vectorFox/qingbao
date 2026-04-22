#!/usr/bin/env python3
"""
FAQS CIA scraper.

Outputs:
- data/faqs_cia/periods.json
- data/faqs_cia/documents_metadata.jsonl
- data/faqs_cia/documents_metadata.csv
- data/faqs_cia/documents/<doc_no>.json
- data/faqs_cia/manifest.json

This version is optimized for long-running full-text crawls:
- requests.Session for connection reuse
- BeautifulSoup for more robust HTML parsing
- resumable document download
- atomic writes
- periodic manifest updates
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urldefrag

import pandas as pd
import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from tqdm import tqdm
from urllib3.util.retry import Retry


BASE_URL = "http://www.faqs.org/cia/"
USER_AGENT = "Mozilla/5.0 (compatible; qingbao-faqs-cia-scraper/2.0)"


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


@dataclass
class FailedDocumentRecord:
    doc_no: str
    title: str
    mirror_url: str
    error: str
    failed_at: str


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Scrape FAQS.org CIA released documents")
    parser.add_argument("--base-url", default=BASE_URL, help="Base URL of the FAQS CIA mirror")
    parser.add_argument("--output-dir", default="data/faqs_cia", help="Output directory")
    parser.add_argument("--fetch-documents", action="store_true", help="Fetch full-text document JSON")
    parser.add_argument("--max-documents", type=int, default=0, help="Limit fetched documents; 0 means all")
    parser.add_argument("--delay", type=float, default=0.35, help="Base delay between requests in seconds")
    parser.add_argument("--jitter", type=float, default=0.2, help="Additional random delay in seconds")
    parser.add_argument("--timeout", type=float, default=30.0, help="Request timeout in seconds")
    parser.add_argument("--retries", type=int, default=5, help="HTTP retry count")
    parser.add_argument("--overwrite-documents", action="store_true", help="Overwrite existing document JSON")
    parser.add_argument("--skip-metadata-refresh", action="store_true", help="Use existing metadata files")
    parser.add_argument("--manifest-every", type=int, default=100, help="Rewrite manifest every N new documents")
    return parser.parse_args()


def normalize_base_url(base_url: str) -> str:
    return base_url.rstrip("/") + "/"


def parse_date(value: str) -> Optional[str]:
    value = (value or "").strip()
    if not value:
        return None
    try:
        return datetime.strptime(value, "%m/%d/%Y").strftime("%Y-%m-%d")
    except ValueError:
        return None


def normalize_text(value: str) -> str:
    return " ".join((value or "").split()).strip()


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="")
    tmp.replace(path)


def atomic_write_json(path: Path, payload: object) -> None:
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))


def normalize_url(url: str) -> str:
    clean_url, _fragment = urldefrag(url)
    return clean_url


def build_session(retries: int) -> requests.Session:
    retry = Retry(
        total=retries,
        read=retries,
        connect=retries,
        backoff_factor=1.0,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=10)
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
    )
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def polite_pause(delay: float, jitter: float) -> None:
    time.sleep(max(0.0, delay) + (random.random() * max(0.0, jitter)))


def fetch_html(session: requests.Session, url: str, *, delay: float, jitter: float, timeout: float) -> str:
    polite_pause(delay, jitter)
    response = session.get(normalize_url(url), timeout=timeout)
    response.raise_for_status()
    response.encoding = response.encoding or "utf-8"
    return response.text


def parse_periods(index_html: str, base_url: str) -> list[PeriodRecord]:
    soup = BeautifulSoup(index_html, "lxml")
    periods: list[PeriodRecord] = []
    for anchor in soup.select("table.datelist a[href^='index_']"):
        href = anchor.get("href", "").strip()
        label = normalize_text(anchor.get_text(" ", strip=True))
        try:
            period_id = int(href.replace("index_", "").replace(".html", ""))
        except ValueError:
            continue
        periods.append(
            PeriodRecord(
                period_id=period_id,
                label=label,
                index_url=f"{base_url}index_{period_id}.html",
            )
        )
    periods.sort(key=lambda row: row.period_id)
    return periods


def parse_period_metadata(period_html: str, period: PeriodRecord, base_url: str) -> list[MetadataRecord]:
    soup = BeautifulSoup(period_html, "lxml")
    rows: list[MetadataRecord] = []
    items = soup.select("div.articlelistitem")
    for item in items:
        anchor = item.find("a")
        if anchor is None:
            continue
        date_block = item.find_next_sibling("div", class_="articlelistitemd")
        release_date_raw = ""
        if date_block is not None:
            release_date_raw = normalize_text(date_block.get_text(" ", strip=True).replace("released date", "").strip())

        mirror_path = anchor.get("href", "").strip()
        title = normalize_text(anchor.get_text(" ", strip=True))
        path_parts = mirror_path.split("/")
        doc_no = path_parts[2] if len(path_parts) >= 3 else ""

        rows.append(
            MetadataRecord(
                doc_no=doc_no,
                title=title,
                release_date=parse_date(release_date_raw),
                release_date_raw=release_date_raw,
                period_id=period.period_id,
                period_label=period.label,
                mirror_path=mirror_path,
                mirror_url=f"{base_url}{mirror_path}",
                foia_url=f"http://www.foia.cia.gov/browse_docs.asp?doc_no={doc_no}" if doc_no else None,
            )
        )
    return rows


def extract_period_label_from_doc(soup: BeautifulSoup, fallback: str) -> str:
    for anchor in soup.select("div.breadcrumbs a"):
        text = normalize_text(anchor.get_text(" ", strip=True))
        if text.startswith("Documents released in period:"):
            return text.replace("Documents released in period:", "").strip()
    return fallback


def parse_document_html(doc_html: str, metadata: MetadataRecord) -> dict:
    soup = BeautifulSoup(doc_html, "lxml")

    created_date = None
    created_node = soup.find("h2")
    if created_node:
        created_text = normalize_text(created_node.get_text(" ", strip=True))
        if created_text.startswith("Created:"):
            created_date = parse_date(created_text.replace("Created:", "").strip())

    content_start = soup.find("h3", string=lambda s: s and "OCR scan of the original document" in s)
    paragraphs: list[str] = []
    if content_start is not None:
        for sibling in content_start.find_all_next():
            if sibling.name == "a" and normalize_text(sibling.get_text(" ", strip=True)) == "Original document.":
                break
            if sibling.name == "p":
                text = normalize_text(sibling.get_text(" ", strip=True))
                if text:
                    paragraphs.append(text)

    payload = {
        "doc_no": metadata.doc_no,
        "title": metadata.title,
        "release_date": metadata.release_date,
        "created_date": created_date,
        "period_id": metadata.period_id,
        "period_label": extract_period_label_from_doc(soup, metadata.period_label),
        "mirror_url": metadata.mirror_url,
        "foia_url": metadata.foia_url,
        "ocr_warning": True,
        "paragraph_count": len(paragraphs),
        "text": "\n\n".join(paragraphs),
        "paragraphs": paragraphs,
    }
    return payload


def write_metadata_files(output_dir: Path, periods: list[PeriodRecord], metadata_rows: list[MetadataRecord]) -> None:
    atomic_write_json(output_dir / "periods.json", [asdict(row) for row in periods])

    jsonl = "\n".join(json.dumps(asdict(row), ensure_ascii=False) for row in metadata_rows) + "\n"
    atomic_write_text(output_dir / "documents_metadata.jsonl", jsonl)

    df = pd.DataFrame([asdict(row) for row in metadata_rows])
    tmp_csv = output_dir / "documents_metadata.csv.tmp"
    df.to_csv(tmp_csv, index=False, encoding="utf-8")
    tmp_csv.replace(output_dir / "documents_metadata.csv")


def load_metadata(path: Path) -> list[MetadataRecord]:
    rows: list[MetadataRecord] = []
    with path.open("r", encoding="utf-8-sig") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            rows.append(MetadataRecord(**json.loads(line)))
    return rows


def iter_metadata(rows: list[MetadataRecord], max_documents: int) -> Iterable[MetadataRecord]:
    if max_documents > 0:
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


def append_failed_document(output_dir: Path, record: FailedDocumentRecord) -> None:
    failed_path = output_dir / "failed_documents.jsonl"
    line = json.dumps(asdict(record), ensure_ascii=False)
    with failed_path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line + "\n")


def refresh_metadata(
    session: requests.Session,
    *,
    base_url: str,
    output_dir: Path,
    delay: float,
    jitter: float,
    timeout: float,
) -> tuple[list[PeriodRecord], list[MetadataRecord]]:
    index_html = fetch_html(session, f"{base_url}index.html", delay=delay, jitter=jitter, timeout=timeout)
    periods = parse_periods(index_html, base_url)

    metadata_rows: list[MetadataRecord] = []
    for period in tqdm(periods, desc="Refreshing period indexes", unit="period"):
        period_html = fetch_html(session, period.index_url, delay=delay, jitter=jitter, timeout=timeout)
        metadata_rows.extend(parse_period_metadata(period_html, period, base_url))

    write_metadata_files(output_dir, periods, metadata_rows)
    return periods, metadata_rows


def fetch_documents(
    session: requests.Session,
    *,
    metadata_rows: list[MetadataRecord],
    documents_dir: Path,
    delay: float,
    jitter: float,
    timeout: float,
    max_documents: int,
    overwrite_documents: bool,
    manifest_every: int,
    output_dir: Path,
    source: str,
    period_count: int,
) -> tuple[int, int]:
    documents_fetched = 0
    documents_skipped = 0
    documents_failed = 0

    targets = list(iter_metadata(metadata_rows, max_documents))
    for row in tqdm(targets, desc="Fetching documents", unit="doc"):
        if not row.doc_no:
            documents_skipped += 1
            continue

        output_path = documents_dir / f"{row.doc_no}.json"
        if output_path.exists() and not overwrite_documents:
            documents_skipped += 1
            continue

        try:
            doc_html = fetch_html(session, row.mirror_url, delay=delay, jitter=jitter, timeout=timeout)
            payload = parse_document_html(doc_html, row)

            if not payload["paragraphs"]:
                raise ValueError("Document page fetched but no OCR paragraphs were extracted")

            atomic_write_json(output_path, payload)
            documents_fetched += 1
        except Exception as exc:
            documents_failed += 1
            append_failed_document(
                output_dir,
                FailedDocumentRecord(
                    doc_no=row.doc_no,
                    title=row.title,
                    mirror_url=normalize_url(row.mirror_url),
                    error=str(exc),
                    failed_at=datetime.now().isoformat(timespec="seconds"),
                ),
            )
            continue

        if manifest_every > 0 and documents_fetched % manifest_every == 0:
            write_manifest(
                output_dir,
                source=source,
                period_count=period_count,
                document_count=len(metadata_rows),
                documents_fetched=documents_fetched,
                documents_skipped=documents_skipped,
                documents_saved_total=len(list(documents_dir.glob("*.json"))),
            )

    return documents_fetched, documents_skipped, documents_failed


def main() -> int:
    args = parse_args()
    base_url = normalize_base_url(args.base_url)
    repo_root = Path(__file__).resolve().parent.parent
    output_dir = Path(args.output_dir)
    if not output_dir.is_absolute():
        output_dir = repo_root / output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    documents_dir = output_dir / "documents"
    documents_dir.mkdir(parents=True, exist_ok=True)

    session = build_session(args.retries)

    if args.skip_metadata_refresh:
        metadata_rows = load_metadata(output_dir / "documents_metadata.jsonl")
        periods_path = output_dir / "periods.json"
        if periods_path.exists():
            periods = [PeriodRecord(**row) for row in json.loads(periods_path.read_text(encoding="utf-8-sig"))]
        else:
            periods = []
    else:
        periods, metadata_rows = refresh_metadata(
            session,
            base_url=base_url,
            output_dir=output_dir,
            delay=args.delay,
            jitter=args.jitter,
            timeout=args.timeout,
        )

    documents_fetched = 0
    documents_skipped = 0
    documents_failed = 0
    if args.fetch_documents:
        documents_fetched, documents_skipped, documents_failed = fetch_documents(
            session,
            metadata_rows=metadata_rows,
            documents_dir=documents_dir,
            delay=args.delay,
            jitter=args.jitter,
            timeout=args.timeout,
            max_documents=args.max_documents,
            overwrite_documents=args.overwrite_documents,
            manifest_every=args.manifest_every,
            output_dir=output_dir,
            source=f"{base_url}index.html",
            period_count=len(periods),
        )

    saved_total = len(list(documents_dir.glob("*.json")))
    write_manifest(
        output_dir,
        source=f"{base_url}index.html",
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
    print(f"Documents failed: {documents_failed}")
    print(f"Documents saved total: {saved_total}")
    print(f"Output: {output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
