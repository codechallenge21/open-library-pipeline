"""CLI for extracting book data from Open Library into normalized CSV files.

The script is deliberately self-contained so it can run in environments where only the
standard library plus ``requests`` are available. It preserves idempotency by loading
any existing CSV outputs, deduplicating against the Open Library identifiers, and then
rewriting all CSVs after adding new rows. Minimal state is kept in memory so the
pipeline stays easy to reason about.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import requests

API_URL = "https://openlibrary.org/search.json"
DEFAULT_SEARCH = "subject:horses"
DEFAULT_LIMIT = 20
DEFAULT_VENDOR = "Open Library"


@dataclass
class Author:
    author_id: int
    author_key: str
    name: str
    book_count: int = 0


@dataclass
class Book:
    book_id: int
    identifier: str
    title: str
    handle: str
    author_id: int
    author_key: str
    vendor: str
    price: str
    first_publish_year: Optional[int]
    edition_count: Optional[int]
    url: str


class PipelineState:
    def __init__(self, base_path: Path) -> None:
        self.base_path = base_path
        self.authors_path = base_path / "authors.csv"
        self.books_path = base_path / "books.csv"
        self.subjects_path = base_path / "book_subjects.csv"
        self.authors: Dict[str, Author] = {}
        self.books: Dict[str, Book] = {}
        self.subject_pairs: set[Tuple[int, str]] = set()
        self.next_author_id: int = 1
        self.next_book_id: int = 1

    def load(self) -> None:
        self._load_authors()
        self._load_books()
        self._load_subjects()
        logging.debug(
            "Loaded existing state: %s authors, %s books, %s subject links",
            len(self.authors),
            len(self.books),
            len(self.subject_pairs),
        )

    def _load_authors(self) -> None:
        if not self.authors_path.exists():
            return
        with self.authors_path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                try:
                    author_id = int(row["author_id"])
                except (KeyError, ValueError):
                    logging.warning("Skipping malformed author row: %s", row)
                    continue
                author_key = row.get("author_key")
                name = row.get("name", "").strip()
                if not author_key:
                    logging.warning("Skipping author row without key: %s", row)
                    continue
                try:
                    book_count = int(row.get("book_count", 0))
                except ValueError:
                    book_count = 0
                self.authors[author_key] = Author(
                    author_id=author_id,
                    author_key=author_key,
                    name=name,
                    book_count=book_count,
                )
                self.next_author_id = max(self.next_author_id, author_id + 1)

    def _load_books(self) -> None:
        if not self.books_path.exists():
            return
        with self.books_path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                identifier = self._infer_identifier_from_row(row)
                try:
                    book_id = int(row["book_id"])
                except (KeyError, ValueError):
                    logging.warning("Skipping malformed book row: %s", row)
                    continue
                try:
                    author_id = int(row["author_id"])
                except (KeyError, ValueError):
                    logging.warning("Book row missing author: %s", row)
                    continue
                first_publish_year = _coerce_int(row.get("first_publish_year"))
                edition_count = _coerce_int(row.get("edition_count"))
                book = Book(
                    book_id=book_id,
                    identifier=identifier,
                    title=row.get("title", ""),
                    handle=row.get("handle", ""),
                    author_id=author_id,
                    author_key=row.get("author_key", ""),
                    vendor=row.get("vendor", DEFAULT_VENDOR),
                    price=row.get("price", "0.00"),
                    first_publish_year=first_publish_year,
                    edition_count=edition_count,
                    url=row.get("url", ""),
                )
                self.books[identifier] = book
                self.next_book_id = max(self.next_book_id, book_id + 1)

    def _infer_identifier_from_row(self, row: Dict[str, str]) -> str:
        url = row.get("url", "")
        if url.startswith("https://openlibrary.org/works/"):
            return url.removeprefix("https://openlibrary.org")
        title = row.get("title", "").strip().lower()
        author_key = row.get("author_key", "").strip()
        return f"fallback::{title}|{author_key}" if title and author_key else url

    def _load_subjects(self) -> None:
        if not self.subjects_path.exists():
            return
        with self.subjects_path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                try:
                    book_id = int(row["book_id"])
                except (KeyError, ValueError):
                    logging.warning("Skipping malformed subject row: %s", row)
                    continue
                subject = row.get("subject")
                if not subject:
                    continue
                self.subject_pairs.add((book_id, subject))

    def add_author(self, author_key: str, name: str) -> Tuple[Author, bool]:
        existing = self.authors.get(author_key)
        if existing:
            if not existing.name and name:
                existing.name = name
            return existing, False
        author = Author(
            author_id=self.next_author_id,
            author_key=author_key,
            name=name,
            book_count=0,
        )
        self.next_author_id += 1
        self.authors[author_key] = author
        return author, True

    def add_book(
        self,
        identifier: str,
        title: str,
        handle: str,
        author: Author,
        author_key: str,
        vendor: str,
        price: str,
        first_publish_year: Optional[int],
        edition_count: Optional[int],
        url: str,
    ) -> Tuple[Optional[Book], bool]:
        existing = self.books.get(identifier)
        if existing:
            return existing, False
        book = Book(
            book_id=self.next_book_id,
            identifier=identifier,
            title=title,
            handle=handle,
            author_id=author.author_id,
            author_key=author_key,
            vendor=vendor,
            price=price,
            first_publish_year=first_publish_year,
            edition_count=edition_count,
            url=url,
        )
        self.next_book_id += 1
        self.books[identifier] = book
        return book, True

    def add_subjects(self, book: Book, subjects: Iterable[str]) -> int:
        added = 0
        for subject in subjects:
            key = (book.book_id, subject)
            if key in self.subject_pairs:
                continue
            self.subject_pairs.add(key)
            added += 1
        return added

    def recompute_book_counts(self) -> None:
        counts: Dict[int, int] = defaultdict(int)
        for book in self.books.values():
            counts[book.author_id] += 1
        for author in self.authors.values():
            author.book_count = counts.get(author.author_id, 0)

    def write_files(self) -> None:
        self.recompute_book_counts()
        self._write_authors()
        self._write_books()
        self._write_subjects()

    def _write_authors(self) -> None:
        fieldnames = ["author_id", "author_key", "name", "book_count"]
        with self.authors_path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames)
            writer.writeheader()
            for author in sorted(self.authors.values(), key=lambda a: a.author_id):
                writer.writerow(
                    {
                        "author_id": author.author_id,
                        "author_key": author.author_key,
                        "name": author.name,
                        "book_count": author.book_count,
                    }
                )

    def _write_books(self) -> None:
        fieldnames = [
            "book_id",
            "handle",
            "title",
            "author_id",
            "author_key",
            "vendor",
            "price",
            "first_publish_year",
            "edition_count",
            "url",
        ]
        with self.books_path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames)
            writer.writeheader()
            for book in sorted(self.books.values(), key=lambda b: b.book_id):
                writer.writerow(
                    {
                        "book_id": book.book_id,
                        "handle": book.handle,
                        "title": book.title,
                        "author_id": book.author_id,
                        "author_key": book.author_key,
                        "vendor": book.vendor,
                        "price": book.price,
                        "first_publish_year": book.first_publish_year or "",
                        "edition_count": book.edition_count or "",
                        "url": book.url,
                    }
                )

    def _write_subjects(self) -> None:
        fieldnames = ["book_id", "subject"]
        with self.subjects_path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames)
            writer.writeheader()
            for book_id, subject in sorted(self.subject_pairs):
                writer.writerow({"book_id": book_id, "subject": subject})


def slugify(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    text = re.sub(r"-+", "-", text)
    return text.strip("-")


def _coerce_int(value: Optional[str]) -> Optional[int]:
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def fetch_books(search: str, limit: int) -> Sequence[dict]:
    logging.info("Fetching up to %s records for search term '%s'", limit, search)
    try:
        response = requests.get(
            API_URL,
            params={
                "q": search,
                "limit": limit,
                "fields": "key,title,author_key,author_name,first_publish_year,edition_count,subject,subject_facet",
            },
            timeout=30,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        logging.error("Failed to fetch data: %s", exc)
        raise SystemExit(1) from exc
    payload = response.json()
    docs = payload.get("docs", [])
    logging.debug("Received %s docs from API", len(docs))
    return docs


def compute_price(first_publish_year: Optional[int], edition_count: Optional[int]) -> str:
    price = 10.0
    current_year = dt.date.today().year
    if first_publish_year:
        decades_old = max((current_year - first_publish_year) // 10, 0)
        price += decades_old * 2
    if edition_count:
        price += edition_count
    return f"{min(price, 50.0):.2f}"


def normalize_subjects(raw_subjects: Optional[Sequence[str]]) -> List[str]:
    if not raw_subjects:
        return []
    seen = set()
    normalized = []
    for subject in raw_subjects:
        clean = subject.strip()
        if not clean:
            continue
        key = clean.lower()
        if key in seen:
            continue
        seen.add(key)
        normalized.append(clean)
    return normalized


def collect_subjects(doc: dict) -> List[str]:
    subjects: List[str] = []
    for field in ("subject", "subject_facet"):
        value = doc.get(field)
        if isinstance(value, list):
            subjects.extend(str(item) for item in value)
        elif value:
            subjects.append(str(value))
    return normalize_subjects(subjects)


def determine_identifier(doc: dict, title: str, author_key: str) -> str:
    work_key = doc.get("key")
    if work_key:
        return work_key
    fallback = f"fallback::{title.lower()}|{author_key}"
    return fallback


def determine_url(doc: dict) -> str:
    work_key = doc.get("key")
    return f"https://openlibrary.org{work_key}" if work_key else ""


def process_docs(state: PipelineState, docs: Sequence[dict]) -> dict:
    stats = {
        "authors_added": 0,
        "books_added": 0,
        "subjects_added": 0,
        "skipped": 0,
    }
    for doc in docs:
        title = (doc.get("title") or "").strip()
        author_keys = doc.get("author_key") or []
        author_names = doc.get("author_name") or []
        if not title or not author_keys:
            stats["skipped"] += 1
            logging.debug("Skipping doc lacking title or author: %s", doc.get("key"))
            continue
        author_key = author_keys[0]
        author_name = author_names[0] if author_names else ""
        author, created = state.add_author(author_key, author_name)
        if created:
            stats["authors_added"] += 1
        identifier = determine_identifier(doc, title, author_key)
        handle = slugify(title)
        first_publish_year = doc.get("first_publish_year")
        if isinstance(first_publish_year, list):  # defensive, though API returns int
            first_publish_year = first_publish_year[0] if first_publish_year else None
        try:
            first_publish_year_int = int(first_publish_year) if first_publish_year else None
        except (TypeError, ValueError):
            first_publish_year_int = None
        edition_count = doc.get("edition_count")
        try:
            edition_count_int = int(edition_count) if edition_count is not None else None
        except (TypeError, ValueError):
            edition_count_int = None
        price = compute_price(first_publish_year_int, edition_count_int)
        url = determine_url(doc)
        book, created_book = state.add_book(
            identifier=identifier,
            title=title,
            handle=handle,
            author=author,
            author_key=author_key,
            vendor=DEFAULT_VENDOR,
            price=price,
            first_publish_year=first_publish_year_int,
            edition_count=edition_count_int,
            url=url,
        )
        subjects_added = state.add_subjects(book, collect_subjects(doc))
        if created_book:
            stats["books_added"] += 1
            stats["subjects_added"] += subjects_added
        else:
            stats["subjects_added"] += subjects_added
            logging.debug("Book already exists, appended %s new subjects: %s", subjects_added, identifier)
    return stats


def print_summary(stats: dict) -> None:
    logging.info(
        "Added %s authors, %s books, %s subjects. Skipped %s docs.",
        stats["authors_added"],
        stats["books_added"],
        stats["subjects_added"],
        stats["skipped"],
    )
    print(
        "Summary:\n"
        f"  Authors added: {stats['authors_added']}\n"
        f"  Books added: {stats['books_added']}\n"
        f"  Subjects added: {stats['subjects_added']}\n"
        f"  Docs skipped: {stats['skipped']}\n"
    )


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Open Library ETL pipeline")
    parser.add_argument("--search", default=DEFAULT_SEARCH, help="Search term for Open Library query")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="Maximum number of records to fetch")
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Logging level",
    )
    parser.add_argument(
        "--output-dir",
        default=".",
        help="Directory to store CSV outputs (defaults to current directory)",
    )
    return parser.parse_args(argv)


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(message)s",
    )


def ensure_output_dir(path: str) -> Path:
    output_path = Path(path).resolve()
    output_path.mkdir(parents=True, exist_ok=True)
    return output_path


def main(argv: Optional[Sequence[str]] = None) -> None:
    args = parse_args(argv)
    configure_logging(args.log_level)
    output_dir = ensure_output_dir(args.output_dir)
    state = PipelineState(output_dir)
    state.load()
    docs = fetch_books(args.search, args.limit)
    stats = process_docs(state, docs)
    state.write_files()
    print_summary(stats)


if __name__ == "__main__":
    main()
