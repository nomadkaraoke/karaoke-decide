"""Building blocks shared by the dump -> BigQuery refresh jobs.

Used by ``musicbrainz_refresh`` (``mb-refresh``) and ``listenbrainz_refresh``
(``lb-refresh``). Both follow the same shape: download a public dump archive
once into our GCS bucket (resuming after stalls), stream the members they need
from that copy to GCS staging, load + build in a staging dataset, validate,
then copy the results over prod and record the run in a log table.

Bandwidth etiquette for data.metabrainz.org: each archive is fetched over a
single connection, at most once per dump. A stall or disconnect resumes with
an HTTP Range request (If-Range on the ETag, so a changed file is never
spliced) instead of restarting, and the verified copy in GCS is reused by
retries and reruns until the bucket's staging/ lifecycle rule removes it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
import tarfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import IO, Any

import httpx
from google.api_core.exceptions import NotFound
from google.cloud import bigquery

from karaoke_decide.core.cloud_logging import CloudLoggingFormatter

logger = logging.getLogger("etl_refresh")

CHUNK = 8 * 1024 * 1024
GIB = 1024**3
PUBLISH_ATTEMPTS = 3

# Download resilience. A stalled connection is abandoned after READ_TIMEOUT_S
# and resumed from the last byte received; MAX_RESUMES bounds a server that
# keeps failing. Backoff grows linearly so we don't hammer a struggling server.
READ_TIMEOUT_S = 120.0
MAX_RESUMES = 10
RESUME_BACKOFF_S = 15.0
# Upload buffer for the archive copy in GCS (also the resumable-upload chunk).
ARCHIVE_UPLOAD_CHUNK = 64 * 1024 * 1024


class RefreshError(RuntimeError):
    """A refresh step failed before publishing; prod tables were not modified."""


class PartialPublishError(RefreshError):
    """Publishing stopped partway: some prod tables already hold the new dump.

    Staging is kept, so ``publish --dump-id <id>`` can finish the job.
    """

    def __init__(self, published: list[str], failed: str, cause: Exception):
        self.published = published
        super().__init__(
            f"Publish failed on {failed} after replacing {len(published)} prod table(s) "
            f"{published}: {cause}. Staging kept; re-run `publish --dump-id` to finish."
        )


class ValidationError(RefreshError):
    """The dump's own data failed validation; prod tables were not modified.

    Raise it only for a verdict on the dump alone. A check that can fail because
    of our own data or an outage raises a plain RefreshError.

    Unlike a download or BigQuery error, running the same dump again gives the
    same verdict, so the run log records it as ``invalid`` and jobs can wait
    for a newer dump instead of retrying (see ``RunLog.validation_failed_on``).
    """


# Run log statuses. ``failed`` = may work on a retry; ``invalid`` = the dump
# itself is bad; ``stale_alert`` = not a run, marks that the stale ERROR was
# logged (see ``RunLog.warn_if_stale``).
STATUS_SUCCESS = "success"
STATUS_FAILED = "failed"
STATUS_INVALID = "invalid"
STATUS_PARTIAL_PUBLISH = "partial_publish"
STATUS_STALE_ALERT = "stale_alert"
# Every validation error starts with this. Rows written before ``invalid``
# existed are ``failed`` rows whose error starts with it.
VALIDATION_ERROR_PREFIX = "Validation failed"


def log_status(error: Exception) -> str:
    if isinstance(error, PartialPublishError):
        return STATUS_PARTIAL_PUBLISH
    if isinstance(error, ValidationError):
        return STATUS_INVALID
    return STATUS_FAILED


@dataclass
class RunState:
    dump_id: str
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    schema_sequence: str | None = None
    row_counts: dict[str, int] = field(default_factory=dict)


# --------------------------------------------------------------------------
# Resumable download + GCS archive cache
# --------------------------------------------------------------------------


def _retryable(error: Exception) -> bool:
    if isinstance(error, httpx.TransportError):  # timeouts, resets, protocol errors
        return True
    if isinstance(error, httpx.HTTPStatusError):
        code = error.response.status_code
        return code >= 500 or code in (408, 429)
    return False


def resumable_chunks(
    http: httpx.Client,
    url: str,
    chunk_size: int = CHUNK,
    max_resumes: int = MAX_RESUMES,
    backoff_s: float = RESUME_BACKOFF_S,
    read_timeout_s: float = READ_TIMEOUT_S,
    sleep: Callable[[float], None] = time.sleep,
) -> Iterator[bytes]:
    """Yield the body of ``url``; after a stall/disconnect, resume where it stopped.

    Resumes use ``Range: bytes=<received>-`` with ``If-Range`` set to the first
    response's ETag (or Last-Modified). If the server answers anything but a
    206 starting at exactly ``received`` (e.g. the file was replaced), we stop
    rather than splice two different files. Callers still verify the SHA256.
    """
    received = 0
    validator: str | None = None
    total: int | None = None
    resumes = 0
    timeout = httpx.Timeout(60.0, read=read_timeout_s)
    while True:
        headers = {}
        if received:
            headers["Range"] = f"bytes={received}-"
            if validator:
                headers["If-Range"] = validator
        try:
            with http.stream("GET", url, headers=headers, timeout=timeout, follow_redirects=True) as resp:
                resp.raise_for_status()
                if received:
                    expected = f"bytes {received}-"
                    if resp.status_code != 206 or not resp.headers.get("content-range", "").startswith(expected):
                        raise RefreshError(
                            f"Cannot resume {url} at byte {received}: HTTP {resp.status_code} "
                            f"content-range={resp.headers.get('content-range')!r} (file changed or Range unsupported)"
                        )
                else:
                    etag = resp.headers.get("etag")
                    validator = etag if etag and not etag.startswith("W/") else resp.headers.get("last-modified")
                    length = resp.headers.get("content-length")
                    total = int(length) if length and length.isdigit() else None
                for part in resp.iter_bytes(chunk_size):
                    received += len(part)
                    yield part
            if total is None or received >= total:
                return
            error: Exception = RefreshError(f"connection closed at byte {received:,} of {total:,}")
        except Exception as e:  # noqa: BLE001 - classified below
            if not _retryable(e):
                raise
            error = e
        resumes += 1
        if resumes > max_resumes:
            raise RefreshError(f"Download of {url} failed after {max_resumes} resumes: {error!r}") from error
        wait = backoff_s * resumes
        logger.warning(
            f"Download of {url} interrupted at {received / GIB:.2f} GiB ({error!r}); "
            f"resuming in {wait:.0f}s ({resumes}/{max_resumes})"
        )
        sleep(wait)


def cache_archive(
    http: httpx.Client,
    bucket: Any,
    url: str,
    blob_name: str,
    expected_sha256: str,
    sleep: Callable[[float], None] = time.sleep,
) -> Any:
    """Ensure a SHA256-verified copy of ``url`` exists at ``blob_name``; return the blob.

    A copy verified by an earlier run (``sha256`` in its metadata) is reused
    without contacting the origin at all.
    """
    expected = expected_sha256.lower()
    blob = bucket.blob(blob_name)
    if blob.exists():
        blob.reload()
        if (blob.metadata or {}).get("sha256") == expected:
            logger.info(f"Reusing cached archive gs://{bucket.name}/{blob_name} (no download)")
            return blob
    logger.info(f"Downloading {url} -> gs://{bucket.name}/{blob_name}")
    hasher = hashlib.sha256()
    start = time.monotonic()
    size = 0
    with blob.open("wb", chunk_size=ARCHIVE_UPLOAD_CHUNK, content_type="application/octet-stream") as out:
        for part in resumable_chunks(http, url, sleep=sleep):
            hasher.update(part)
            out.write(part)
            size += len(part)
    actual = hasher.hexdigest()
    if actual != expected:
        blob.delete()
        raise RefreshError(f"SHA256 mismatch for {url}: expected {expected}, got {actual}")
    blob.metadata = {"sha256": expected, "source_url": url}
    blob.patch()
    secs = max(time.monotonic() - start, 1e-9)
    logger.info(f"Cached {size / GIB:.2f} GiB in {secs:.0f}s ({size / secs / 1024**2:.0f} MiB/s), SHA256 verified")
    return blob


def gcs_chunks(blob: Any, chunk_size: int = CHUNK) -> Iterator[bytes]:
    """Stream a GCS object's bytes (same region as the jobs: no egress cost)."""
    with blob.open("rb", chunk_size=ARCHIVE_UPLOAD_CHUNK) as f:
        while part := f.read(chunk_size):
            yield part


# --------------------------------------------------------------------------
# Streaming extract
# --------------------------------------------------------------------------


def _feed(chunks: Iterable[bytes], hasher: Any, dst: IO[bytes], errors: list[BaseException]) -> None:
    """Hash the compressed stream while piping it into the decompressor."""
    try:
        for chunk in chunks:
            hasher.update(chunk)
            dst.write(chunk)
    except BaseException as e:  # noqa: BLE001 - re-raised by the main thread
        errors.append(e)
    finally:
        try:
            dst.close()
        except OSError:
            pass


def extract_members(
    compressed_chunks: Iterable[bytes],
    wanted: set[str],
    on_member: Any,
    expected_sha256: str,
    decompress_cmd: list[str],
    table_of: Callable[[str], str | None],
    meta_files: Iterable[str] = (),
    required: set[str] | None = None,
) -> dict[str, str]:
    """Stream a compressed tar and call ``on_member(table, fileobj)`` for wanted members.

    ``table_of`` maps a member path to a table name (or None to skip it).
    Small metadata members whose basename is in ``meta_files`` are returned as
    ``{basename: text}``. Raises RefreshError on a checksum mismatch or if any
    ``required`` member (default: all of ``wanted``) is missing; other missing
    wanted members are only logged.
    """
    meta_names = set(meta_files)
    proc = subprocess.Popen(decompress_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert proc.stdin is not None and proc.stdout is not None
    hasher = hashlib.sha256()
    errors: list[BaseException] = []
    feeder = threading.Thread(target=_feed, args=(compressed_chunks, hasher, proc.stdin, errors), daemon=True)
    feeder.start()

    meta: dict[str, str] = {}
    found: set[str] = set()
    read_error: Exception | None = None
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
            for member in tar:
                if not member.isfile():
                    continue
                table = table_of(member.name)
                if table is None:
                    basename = member.name.rsplit("/", 1)[-1]
                    if basename in meta_names:
                        f = tar.extractfile(member)
                        if f is not None:
                            meta[basename] = f.read().decode().strip()
                    continue
                if table in wanted:
                    f = tar.extractfile(member)
                    if f is None:
                        raise RefreshError(f"Could not read {member.name}")
                    logger.info(f"Extracting {member.name} ({member.size / GIB:.2f} GiB)")
                    on_member(table, f)
                    found.add(table)
        # Drain trailing padding so the decompressor and feeder can finish.
        while proc.stdout.read(CHUNK):
            pass
    except Exception as e:  # noqa: BLE001 - classified below
        read_error = e
        # Stop the decompressor so the feeder can't block writing into a full pipe.
        proc.kill()
    finally:
        feeder.join()
        rc = proc.wait()

    # A truncated download surfaces as a tar read error; report the root cause.
    # A BrokenPipe in the feeder is just a consequence of killing the decompressor.
    download_error = errors[0] if errors and not isinstance(errors[0], BrokenPipeError) else None
    if download_error is not None:
        raise RefreshError(f"Download failed: {download_error!r}") from download_error
    if read_error is not None:
        if isinstance(read_error, RefreshError):
            raise read_error
        raise RefreshError(f"Reading archive failed: {read_error!r}") from read_error
    if rc != 0:
        raise RefreshError(f"{decompress_cmd[0]} exited with {rc}")
    actual = hasher.hexdigest()
    if actual != expected_sha256.lower():
        raise RefreshError(f"SHA256 mismatch: expected {expected_sha256}, got {actual}")
    missing = (wanted if required is None else required) - found
    if missing:
        raise RefreshError(f"Archive is missing tables: {sorted(missing)}")
    optional_missing = wanted - found - missing
    if optional_missing:
        # Expected: MusicBrainz leaves empty tables out of its dumps.
        logger.info(f"Archive has no member for optional tables: {sorted(optional_missing)}")
    return meta


# --------------------------------------------------------------------------
# Validate + publish
# --------------------------------------------------------------------------


def num_rows(bq: bigquery.Client, table_id: str) -> int | None:
    try:
        rows = bq.get_table(table_id).num_rows
    except Exception:  # noqa: BLE001 - NotFound or transient; treated as "no baseline"
        return None
    return int(rows) if rows is not None else None


def row_count(bq: bigquery.Client, table_id: str) -> int | None:
    """Rows in ``table_id``, or None if it doesn't exist. Any other BigQuery error propagates.

    For validation: there a None reads as "table missing", which must not be
    confused with a metadata request that failed.
    """
    try:
        rows = bq.get_table(table_id).num_rows
    except NotFound:
        return None
    return int(rows) if rows is not None else None


def check_row_counts(
    bounds_by_table: dict[str, tuple[float, float] | None],
    staging: dict[str, int | None],
    prod: dict[str, int | None],
) -> list[str]:
    """Compare staging row counts with prod. ``None`` bounds = no ratio check."""
    failures = []
    for name, bounds in bounds_by_table.items():
        new = staging.get(name)
        if not new:
            failures.append(f"{name}: staging table empty or missing")
            continue
        old = prod.get(name)
        if bounds is None or not old:
            continue
        lo, hi = bounds
        ratio = new / old
        if not lo <= ratio <= hi:
            failures.append(f"{name}: {new:,} rows vs prod {old:,} (ratio {ratio:.3f} outside [{lo}, {hi}])")
    return failures


def run_canaries(bq: bigquery.Client, checks: dict[str, str], max_bytes: int) -> list[str]:
    """Run each check (one row: BOOL ``ok`` + optional ``detail``); return failures."""
    failures = []
    cfg = bigquery.QueryJobConfig(maximum_bytes_billed=max_bytes)
    for name, query in checks.items():
        row = next(iter(bq.query(query, job_config=cfg).result()))
        detail = row.get("detail")
        if row["ok"]:
            logger.info(f"Check {name}: ok ({detail})")
        else:
            failures.append(f"{name}: {detail}")
    return failures


def publish_tables(
    bq: bigquery.Client,
    names: list[str],
    staging_dataset: str,
    prod_dataset: str,
    label_key: str,
    label_value: str,
    attempts: int = PUBLISH_ATTEMPTS,
) -> None:
    """Copy every staging table over prod, in order.

    Each copy is atomic per table and idempotent, so it's retried; if one still
    fails, the tables already replaced are reported via PartialPublishError.
    """
    cfg = bigquery.CopyJobConfig(write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE)
    published: list[str] = []
    for name in names:
        dest = f"{prod_dataset}.{name}"
        for attempt in range(1, attempts + 1):
            try:
                bq.copy_table(f"{staging_dataset}.{name}", dest, job_config=cfg).result()
                break
            except Exception as e:  # noqa: BLE001 - retried, then reported
                if attempt == attempts:
                    raise PartialPublishError(published, name, e) from e
                logger.warning(f"Copy to {dest} failed (attempt {attempt}/{attempts}): {e}")
        published.append(name)
        # Labels are informational only; never fail a publish over them.
        try:
            table = bq.get_table(dest)
            table.labels = {**(table.labels or {}), label_key: label_value.lower()}
            bq.update_table(table, ["labels"])
            logger.info(f"Published {dest} ({table.num_rows:,} rows)")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Published {dest} but failed to set {label_key} label: {e}")


# --------------------------------------------------------------------------
# Run log
# --------------------------------------------------------------------------


VALIDATION_FAILURE_SQL = (
    f"status = '{STATUS_INVALID}' "
    f"OR (status = '{STATUS_FAILED}' AND STARTS_WITH(error, '{VALIDATION_ERROR_PREFIX}'))"
)


class RunLog:
    """One row per refresh run in ``table`` (dump, status, row counts, error).

    Plus at most one ``stale_alert`` row per stale episode (``warn_if_stale``).
    """

    def __init__(self, bq: bigquery.Client, table: str):
        self.bq = bq
        self.table = table

    def ensure(self) -> None:
        self.bq.query(
            f"""
            CREATE TABLE IF NOT EXISTS `{self.table}` (
                dump_id STRING NOT NULL,
                status STRING NOT NULL,
                schema_sequence STRING,
                started_at TIMESTAMP NOT NULL,
                finished_at TIMESTAMP NOT NULL,
                row_counts JSON,
                error STRING
            )
            """
        ).result()

    def write(self, state: RunState, status: str, error: str | None = None) -> None:
        params = [
            bigquery.ScalarQueryParameter("dump_id", "STRING", state.dump_id),
            bigquery.ScalarQueryParameter("status", "STRING", status),
            bigquery.ScalarQueryParameter("schema_sequence", "STRING", state.schema_sequence),
            bigquery.ScalarQueryParameter("started_at", "TIMESTAMP", state.started_at),
            bigquery.ScalarQueryParameter("row_counts", "STRING", json.dumps(state.row_counts)),
            bigquery.ScalarQueryParameter("error", "STRING", (error or "")[:10000] or None),
        ]
        self.bq.query(
            f"""
            INSERT INTO `{self.table}` (dump_id, status, schema_sequence, started_at, finished_at, row_counts, error)
            VALUES (@dump_id, @status, @schema_sequence, @started_at, CURRENT_TIMESTAMP(),
                    PARSE_JSON(@row_counts), @error)
            """,
            job_config=bigquery.QueryJobConfig(query_parameters=params),
        ).result()

    def last_success(self) -> tuple[str, datetime] | None:
        rows = list(
            self.bq.query(
                f"SELECT dump_id, finished_at FROM `{self.table}` WHERE status = 'success' "
                "ORDER BY finished_at DESC LIMIT 1"
            ).result()
        )
        return (rows[0]["dump_id"], rows[0]["finished_at"]) if rows else None

    def already_published(self, dump_id: str) -> bool:
        cfg = bigquery.QueryJobConfig(query_parameters=[bigquery.ScalarQueryParameter("d", "STRING", dump_id)])
        rows = list(
            self.bq.query(
                f"SELECT 1 FROM `{self.table}` WHERE status = 'success' AND dump_id = @d LIMIT 1", job_config=cfg
            ).result()
        )
        return bool(rows)

    def validation_failed_on(self, dump_id: str) -> datetime | None:
        """When ``dump_id`` first failed validation, or None if it never did.

        Download, load and publish failures don't count: those may work next time.
        """
        cfg = bigquery.QueryJobConfig(query_parameters=[bigquery.ScalarQueryParameter("d", "STRING", dump_id)])
        rows = list(
            self.bq.query(
                f"SELECT finished_at FROM `{self.table}` WHERE dump_id = @d AND ({VALIDATION_FAILURE_SQL}) "
                "ORDER BY finished_at LIMIT 1",
                job_config=cfg,
            ).result()
        )
        return rows[0]["finished_at"] if rows else None

    def _stale_alerted(self, dump_id: str, since: datetime) -> bool:
        """True if this episode (last success = ``dump_id``, finished ``since``) already alerted."""
        cfg = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("d", "STRING", dump_id),
                bigquery.ScalarQueryParameter("since", "TIMESTAMP", since),
            ]
        )
        rows = list(
            self.bq.query(
                f"SELECT 1 FROM `{self.table}` WHERE status = '{STATUS_STALE_ALERT}' AND dump_id = @d "
                "AND finished_at > @since LIMIT 1",
                job_config=cfg,
            ).result()
        )
        return bool(rows)

    def warn_if_stale(self, what: str, stale_after_days: int, reason: str | None = None) -> None:
        """Log one ERROR per stale episode (picked up by the error monitor) if data is getting old.

        An episode runs from the last successful refresh until the next one. The
        first run that finds the data stale logs the ERROR and records a
        ``stale_alert`` row under the last successful dump's id; later runs in the same episode log the same text at
        WARNING. Only a Cloud Run execution records the row: a run from someone's
        terminal logs where the error monitor can't see it, so it must not use up
        the episode's alert. The error monitor can't be relied on for this grouping: it can
        resolve a pattern after 48 quiet hours and then alerts again when the
        pattern comes back, and these jobs run days apart.

        The message has no day count, so it is also one pattern for the monitor.
        ``reason`` says why the data is stuck, when the caller knows.
        """
        last = self.last_success()
        if last is None:
            return
        dump_id, finished_at = last
        age_days = (datetime.now(UTC) - finished_at).days
        if age_days <= stale_after_days:
            return
        message = f"{what} data is stale: no successful refresh in over {stale_after_days} days (last: {dump_id})"
        if reason:
            message += f"; {reason}"
        logger.info(f"{what} last successful refresh {dump_id} finished {finished_at:%Y-%m-%d}, {age_days} days ago")
        try:
            if self._stale_alerted(dump_id, finished_at):
                logger.warning(f"{message} [already alerted]")
                return
        except Exception as e:  # noqa: BLE001 - when unsure, alert
            logger.warning(f"Could not check for an earlier stale alert: {e}")
        logger.error(message)
        if not os.environ.get("CLOUD_RUN_JOB"):
            return
        try:
            self.write(RunState(dump_id=dump_id), STATUS_STALE_ALERT, message)
        except Exception as e:  # noqa: BLE001 - the next run alerts again, which is the safe side
            logger.warning(f"Could not record the stale alert, so the next run will repeat it: {e}")

    def print_recent(self, limit: int = 10) -> None:
        for row in self.bq.query(f"SELECT * FROM `{self.table}` ORDER BY finished_at DESC LIMIT {limit}").result():
            print(
                f"{row['finished_at']:%Y-%m-%d %H:%M} {row['status']:11} {row['dump_id']} {(row['error'] or '')[:120]}"
            )


# --------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------


def configure_logging() -> None:
    handler = logging.StreamHandler(sys.stdout)
    if os.environ.get("CLOUD_RUN_JOB"):
        handler.setFormatter(CloudLoggingFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
