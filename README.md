# Open Library Data Pipeline

This mini-project implements the "Open Library Data Pipeline" assessment. The pipeline queries the Open Library Search API, normalizes book metadata into three relational CSV files, and remains idempotent across multiple runs by loading and deduplicating existing output before appending new rows.

## Prerequisites

-   Python 3.10+
-   Install dependencies: `pip install -r requirements.txt` (adds `requests` for the API call)

## Running the pipeline

```
python books_pipeline.py --search "subject:horses" --limit 20 --output-dir open_library_pipeline/output --log-level INFO
```

Parameters:

-   `--search` (default `subject:horses`): any query supported by Open Library, e.g. `subject:equine`
-   `--limit` (default `20`): max number of API docs to process
-   `--output-dir` (default current directory): location for `authors.csv`, `books.csv`, `book_subjects.csv`
-   `--log-level`: `DEBUG`, `INFO`, etc.

The script prints a summary and writes/updates the CSVs in the chosen directory. Re-running with overlapping search terms reuses existing IDs, skips duplicates, and only appends truly new books.

## Deduplication & state management

-   **Authors**: keyed by `author_key` from the API. Existing authors keep their IDs; blank names are backfilled when better data arrives.
-   **Books**: primary key is the Open Library work `key`. When absent, the fallback key is `fallback::<title>|<author_key>` (documented inline). URLs are blank for fallback cases.
-   **Subjects**: stored as `(book_id, subject)` pairs. Subject names are de-duplicated case-insensitively per book. The API call explicitly requests the `subject`/`subject_facet` fields so subjects are always present when Open Library publishes them.
-   IDs remain stable by reading existing CSVs, tracking the max ID, and incrementing from there.

## Business rules

-   `vendor` is hardcoded to `Open Library` to mimic a Shopify-style catalog import.
-   Price formula: `$10 + $2 * decades_old + $1 * edition_count`, capped at `$50`. If the publish year or edition count is missing/invalid, the pipeline omits that component.
-   Records missing both `title` or `author_key` are skipped and counted in the summary.

## Idempotency example

Sample run (see `open_library_pipeline/output`):

1. `python books_pipeline.py --search "subject:horses" --limit 20 --output-dir open_library_pipeline/output`
2. `python books_pipeline.py --search "subject:equine" --limit 20 --output-dir open_library_pipeline/output`

The second run only adds authors/books that were not present after the first run, while retaining consistent IDs and updating author book counts.

## Output files

-   `authors.csv`: author roster with stable IDs and book counts
-   `books.csv`: catalog-ready book rows (handle/title/price/etc.)
-   `book_subjects.csv`: linking table for book-to-subject relationships

All files are UTF-8 CSV with headers. They can be opened directly in spreadsheet tools.

## Assumptions

-   Books without `author_key` or `title` are skipped because they break referential integrity.
-   When the API omits `first_publish_year`, the price defaults to the `$10` base.
-   Only the first author in `author_name`/`author_key` arrays is used, matching the simplified schema requested in the brief.

