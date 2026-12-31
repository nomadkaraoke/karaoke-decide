"""Tests for the ListenBrainz refresh pipeline (karaoke_decide.etl)."""

import hashlib
import io
import json
import logging
import re
import sys
import tarfile
import zlib
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import httpx
import pytest

from karaoke_decide.etl import listenbrainz_refresh as lr
from karaoke_decide.etl import listenbrainz_sql as sql
from karaoke_decide.etl import refresh_common as common
from karaoke_decide.etl.refresh_common import PUBLISH_ATTEMPTS, PartialPublishError, RefreshError, ValidationError
from tests.unit.fake_gcs import FakeBucket

# Portable stand-in for `zstd -dc` so tests don't need zstd installed: the
# test archives are zlib-compressed instead.
PY_UNZLIB = [
    sys.executable,
    "-c",
    "import sys,zlib; d=zlib.decompressobj(); "
    "[sys.stdout.buffer.write(d.decompress(c)) for c in iter(lambda: sys.stdin.buffer.read(65536), b'')]; "
    "sys.stdout.buffer.write(d.flush())",
]

ROOT = "listenbrainz-statistics-dump-20260915-000002"
DUMP_ID = "2663-20260915-000002"


def make_archive(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return zlib.compress(buf.getvalue())


def stats_line(user_id: int, items: list[dict]) -> bytes:
    return (
        json.dumps({"user_id": user_id, "count": len(items), "from_ts": 0, "to_ts": 1, "data": items}) + "\n"
    ).encode()


# --------------------------------------------------------------------------
# Dump discovery
# --------------------------------------------------------------------------

FULLEXPORT_HTML = """
<a href="../">../</a>
<a href="listenbrainz-dump-2647-20260901-000002-full/">listenbrainz-dump-2647-20260901-000002-full/</a>
<a href="listenbrainz-dump-2663-20260915-000002-full/">listenbrainz-dump-2663-20260915-000002-full/</a>
"""

STATS = "listenbrainz-statistics-dump-20260915-000002.tar.zst"
COMPLETE_DIR_HTML = f'<a href="{STATS}">x</a><a href="{STATS}.md5">x</a><a href="{STATS}.sha256">x</a>'
SHA = "be24cf7773f23c0fe32420ae27429547cd87aba55b5aad76724b216d1565b4e3"


def http_client(routes: dict[str, tuple[int, str]]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        status, body = routes.get(str(request.url), (404, "not found"))
        return httpx.Response(status, text=body)

    return httpx.Client(transport=httpx.MockTransport(handler))


def dir_url(dump_id: str) -> str:
    return f"{lr.dump_dir_url(dump_id)}/"


class TestDiscovery:
    def test_parse_dump_ids_newest_first(self):
        assert lr.parse_dump_ids(FULLEXPORT_HTML) == ["2663-20260915-000002", "2647-20260901-000002"]

    def test_parse_dump_ids_orders_numerically_not_lexically(self):
        html = (
            '<a href="listenbrainz-dump-999-20250101-000002-full/">'
            '<a href="listenbrainz-dump-1000-20250115-000002-full/">'
        )
        assert lr.parse_dump_ids(html)[0] == "1000-20250115-000002"

    def test_find_stats_dump_complete(self):
        http = http_client(
            {
                dir_url(DUMP_ID): (200, COMPLETE_DIR_HTML),
                f"{lr.dump_dir_url(DUMP_ID)}/{STATS}.sha256": (200, f"{SHA.upper()}  {STATS}\n"),
            }
        )
        dump = lr.find_stats_dump(http, DUMP_ID)
        assert dump == lr.StatsDump(DUMP_ID, f"{lr.dump_dir_url(DUMP_ID)}/{STATS}", SHA)

    def test_find_stats_dump_without_checksum_is_incomplete(self):
        http = http_client({dir_url(DUMP_ID): (200, f'<a href="{STATS}">x</a>')})
        assert lr.find_stats_dump(http, DUMP_ID) is None

    def test_find_stats_dump_bad_checksum_file_raises(self):
        http = http_client(
            {
                dir_url(DUMP_ID): (200, COMPLETE_DIR_HTML),
                f"{lr.dump_dir_url(DUMP_ID)}/{STATS}.sha256": (200, "<html>oops</html>"),
            }
        )
        with pytest.raises(RefreshError, match="Unparseable checksum"):
            lr.find_stats_dump(http, DUMP_ID)

    def test_resolve_dump_falls_back_to_previous_complete_export(self):
        older = "2647-20260901-000002"
        older_stats = "listenbrainz-statistics-dump-20260901-000002.tar.zst"
        http = http_client(
            {
                f"{lr.DUMP_BASE_URL}/": (200, FULLEXPORT_HTML),
                # Newest export still uploading: no statistics file yet.
                dir_url(DUMP_ID): (200, "<a href='x.tar'>"),
                dir_url(older): (200, f'<a href="{older_stats}"></a><a href="{older_stats}.sha256"></a>'),
                f"{lr.dump_dir_url(older)}/{older_stats}.sha256": (200, SHA),
            }
        )
        assert lr.resolve_dump(http).dump_id == older

    def test_resolve_dump_none_complete_raises(self):
        http = http_client({f"{lr.DUMP_BASE_URL}/": (200, FULLEXPORT_HTML)})
        with pytest.raises(RefreshError, match="No complete statistics dump"):
            lr.resolve_dump(http)

    def test_resolve_explicit_dump_id(self):
        http = http_client(
            {
                dir_url(DUMP_ID): (200, COMPLETE_DIR_HTML),
                f"{lr.dump_dir_url(DUMP_ID)}/{STATS}.sha256": (200, SHA),
            }
        )
        assert lr.resolve_dump(http, DUMP_ID).sha256 == SHA

    def test_resolve_explicit_missing_dump_id_raises(self):
        with pytest.raises(RefreshError):
            lr.resolve_dump(http_client({}), "1-20200101-000000")

    @pytest.mark.parametrize(
        "member,expected",
        [
            (f"{ROOT}/lbdump/statistics/artists_all_time.jsonl", "artists_all_time"),
            (f"{ROOT}/lbdump/statistics/recordings_this_week.jsonl", "recordings_this_week"),
            (f"{ROOT}/SCHEMA_SEQUENCE", None),
            (f"{ROOT}/COPYING", None),
            (f"{ROOT}/lbdump/statistics", None),
            (f"{ROOT}/lbdump/other/artists_all_time.jsonl", None),
            (f"{ROOT}/lbdump/statistics/sub/artists_all_time.jsonl", None),
        ],
    )
    def test_member_table_name(self, member, expected):
        assert lr.member_table_name(member) == expected

    def test_gcs_uri(self):
        assert lr.gcs_uri(DUMP_ID, "artists_all_time") == (
            f"gs://nomadkaraoke-musicbrainz-data/staging/listenbrainz/{DUMP_ID}/artists_all_time.jsonl"
        )


# --------------------------------------------------------------------------
# Streaming extract
# --------------------------------------------------------------------------


class TestExtract:
    def _archive(self, skip: str | None = None, blank: dict[str, bytes] | None = None) -> bytes:
        files = {f"{ROOT}/SCHEMA_SEQUENCE": b"8\n", f"{ROOT}/TIMESTAMP": b"2026-09-15\n"}
        for name in sql.RAW_FILES:
            if name != skip:
                files[f"{ROOT}/lbdump/statistics/{name}.jsonl"] = stats_line(1, [{"listen_count": 3}])
        for name, data in (blank or {}).items():
            files[f"{ROOT}/lbdump/statistics/{name}.jsonl"] = data
        files[f"{ROOT}/lbdump/statistics/releases_all_time.jsonl"] = b"not wanted\n"
        files[f"{ROOT}/lbdump/statistics/daily_activity_week.jsonl"] = b"not wanted\n"
        return make_archive(files)

    def _run(self, archive: bytes, sha: str):
        bucket = FakeBucket()
        gcs = MagicMock()
        gcs.bucket.return_value = bucket
        dump = lr.StatsDump(DUMP_ID, "https://example.test/stats.tar.zst", sha)
        http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=archive)))
        state = lr.RunState(dump_id=DUMP_ID)
        lr.extract_dump_to_gcs(http, gcs, state, dump, decompress_cmd=PY_UNZLIB)
        uploaded = {k: v for k, v in bucket.objects.items() if k != lr.archive_blob_name(dump)}
        return uploaded, state

    def test_uploads_only_artist_and_recording_files(self):
        archive = self._archive()
        uploaded, state = self._run(archive, hashlib.sha256(archive).hexdigest())
        assert set(uploaded) == {lr.gcs_blob_name(DUMP_ID, name) for name in sql.RAW_FILES}
        assert state.schema_sequence == "8"
        first = uploaded[lr.gcs_blob_name(DUMP_ID, "artists_all_time")]
        assert json.loads(first)["data"] == [{"listen_count": 3}]

    def test_checksum_mismatch_raises(self):
        with pytest.raises(RefreshError, match="SHA256 mismatch"):
            self._run(self._archive(), "0" * 64)

    def test_missing_range_file_raises(self):
        archive = self._archive(skip="recordings_this_week")
        with pytest.raises(RefreshError, match="recordings_this_week") as exc:
            self._run(archive, hashlib.sha256(archive).hexdigest())
        # Not a verdict on the data: a later run may find the file.
        assert common.log_status(exc.value) == "failed"

    def test_empty_stats_files_fail_validation_before_any_load(self):
        # Export 2852-20261215 shipped two 0-byte recordings files.
        archive = self._archive(blank={"recordings_half_yearly": b"", "recordings_quarter": b""})
        with pytest.raises(ValidationError) as exc:
            self._run(archive, hashlib.sha256(archive).hexdigest())
        message = str(exc.value)
        assert message.startswith(common.VALIDATION_ERROR_PREFIX)
        assert "['recordings_half_yearly', 'recordings_quarter']" in message
        assert DUMP_ID in message
        assert common.log_status(exc.value) == "invalid"

    def test_stats_file_with_no_rows_fails_validation(self):
        archive = self._archive(blank={"artists_week": b"\n \n"})
        with pytest.raises(ValidationError, match="artists_week"):
            self._run(archive, hashlib.sha256(archive).hexdigest())


# --------------------------------------------------------------------------
# SQL models
# --------------------------------------------------------------------------


class TestModels:
    def test_raw_files_cover_every_entity_and_range(self):
        assert len(sql.RAW_FILES) == len(sql.ENTITIES) * len(sql.STATS_RANGES) == 18

    def test_every_model_has_bounds(self):
        assert set(sql.ROW_COUNT_BOUNDS) == set(sql.MODELS)

    def test_models_write_to_staging_not_prod(self):
        for name, body in sql.MODELS.items():
            assert f"CREATE OR REPLACE TABLE `{sql.S}.{name}`" in body
            assert f"`{sql.P}.{name}`" not in body

    def test_models_only_read_loaded_raw_tables(self):
        loaded = {f"raw_{name}" for name in sql.RAW_FILES}
        for name, body in sql.MODELS.items():
            raws = set(re.findall(rf"`{re.escape(sql.S)}\.(raw_\w+)`", body))
            assert raws <= loaded, f"{name} reads unloaded {raws - loaded}"

    def test_popularity_models_read_every_range(self):
        for table, entity in [("lb_artist_popularity", "artists"), ("lb_recording_popularity", "recordings")]:
            raws = set(re.findall(rf"`{re.escape(sql.S)}\.raw_(\w+)`", sql.MODELS[table]))
            assert raws == {f"{entity}_{rng}" for rng in sql.STATS_RANGES}

    def test_popularity_models_resolve_redirects(self):
        assert f"`{sql.P}.mb_artist_redirects`" in sql.MODELS["lb_artist_popularity"]
        assert f"`{sql.P}.mb_recording_redirects`" in sql.MODELS["lb_recording_popularity"]
        assert f"`{sql.P}.mb_artist_redirects`" in sql.MODELS["lb_user_artist_listens"]

    def test_raw_schema_is_nested_and_minimal(self):
        schema = sql.raw_schema("recordings")
        data = next(f for f in schema if f.name == "data")
        assert data.mode == "REPEATED"
        assert [f.name for f in data.fields] == ["listen_count", "recording_mbid"]
        assert [f.name for f in sql.raw_schema("artists")][-1] == "data"

    def test_raw_load_config_ignores_unknown_fields(self):
        cfg = lr.raw_load_config("artists")
        assert cfg.source_format == "NEWLINE_DELIMITED_JSON"
        assert cfg.ignore_unknown_values is True
        assert cfg.max_bad_records == 0


# --------------------------------------------------------------------------
# Run orchestration
# --------------------------------------------------------------------------


def _log_row(dump_id, status, error=None, finished_at=None):
    return {"dump_id": dump_id, "status": status, "error": error, "finished_at": finished_at or datetime.now(UTC)}


def _is_validation_failure(row) -> bool:
    """What refresh_common.VALIDATION_FAILURE_SQL selects."""
    return row["status"] == "invalid" or (
        row["status"] == "failed" and (row["error"] or "").startswith("Validation failed")
    )


def _mock_bq(
    num_rows=1000,
    published=False,
    canary_ok=True,
    last_success=None,
    last_success_at=None,
    log_rows=None,
    failing_canaries=(),
):
    """BigQuery stand-in. ``bq.log_rows`` is the run log: seeded by ``log_rows``, appended to by INSERTs."""
    bq = MagicMock()
    bq.get_table.return_value = MagicMock(num_rows=num_rows, labels={})
    bq.log_rows = list(log_rows or [])

    def query(q, job_config=None):
        job = MagicMock()
        params = {p.name: p.value for p in (job_config.query_parameters if job_config else [])}
        if "INSERT INTO" in q:
            bq.log_rows.append(_log_row(params["dump_id"], params["status"], params["error"]))
            job.result.return_value = []
        elif common.VALIDATION_FAILURE_SQL in q:
            rows = [r for r in bq.log_rows if r["dump_id"] == params["d"] and _is_validation_failure(r)]
            job.result.return_value = sorted(rows, key=lambda r: r["finished_at"])[:1]
        elif "status = 'stale_alert'" in q:
            job.result.return_value = [
                r
                for r in bq.log_rows
                if r["status"] == "stale_alert" and r["dump_id"] == params["d"] and r["finished_at"] > params["since"]
            ][:1]
        elif "status = 'success' AND dump_id" in q:
            job.result.return_value = [{"x": 1}] if published else []
        elif "ORDER BY finished_at DESC LIMIT 1" in q:
            job.result.return_value = (
                [{"dump_id": last_success, "finished_at": last_success_at or datetime.now(UTC)}] if last_success else []
            )
        elif " AS ok" in q:
            failing = any(q == sql.CANARY_CHECKS[name] for name in failing_canaries)
            job.result.return_value = [{"ok": canary_ok and not failing, "detail": "d"}]
        else:
            job.result.return_value = []
        job.total_bytes_billed = 0
        return job

    bq.query.side_effect = query
    return bq


class TestRun:
    def _run(self, bq, monkeypatch, **kwargs):
        extract = MagicMock()
        load = MagicMock()
        monkeypatch.setattr(lr, "resolve_dump", MagicMock(return_value=lr.StatsDump(DUMP_ID, "u", SHA)))
        monkeypatch.setattr(lr, "extract_dump_to_gcs", extract)
        monkeypatch.setattr(lr, "load_raw_tables", load)
        rc = lr.run(bq, MagicMock(), MagicMock(), **kwargs)
        return rc, extract, load

    def _statuses(self, bq):
        return [
            c.kwargs["job_config"].query_parameters[1].value
            for c in bq.query.call_args_list
            if "INSERT INTO" in c.args[0]
        ]

    def test_skips_already_published_dump(self, monkeypatch):
        bq = _mock_bq(published=True)
        rc, extract, _ = self._run(bq, monkeypatch)
        assert rc == 0
        extract.assert_not_called()
        bq.copy_table.assert_not_called()

    def test_skips_export_older_than_last_published(self, monkeypatch):
        bq = _mock_bq(last_success="2700-20261015-000002")
        rc, extract, _ = self._run(bq, monkeypatch)
        assert rc == 0
        extract.assert_not_called()
        bq.copy_table.assert_not_called()

    def test_force_publishes_older_export(self, monkeypatch):
        bq = _mock_bq(last_success="2700-20261015-000002")
        rc, extract, _ = self._run(bq, monkeypatch, force=True)
        assert rc == 0
        extract.assert_called_once()

    def test_newer_export_than_last_published_runs(self, monkeypatch):
        bq = _mock_bq(last_success="2647-20260901-000002")
        _, extract, _ = self._run(bq, monkeypatch)
        extract.assert_called_once()

    def test_full_run_publishes_every_model_with_label(self, monkeypatch):
        bq = _mock_bq()
        rc, extract, load = self._run(bq, monkeypatch)
        assert rc == 0
        extract.assert_called_once()
        load.assert_called_once_with(bq, DUMP_ID)
        assert [c.args[1] for c in bq.copy_table.call_args_list] == [f"{sql.P}.{n}" for n in sql.MODEL_ORDER]
        assert bq.update_table.call_args_list[0].args[0].labels == {"lb_dump": DUMP_ID}
        assert self._statuses(bq) == ["success"]
        deleted = {c.args[0] for c in bq.delete_table.call_args_list}
        assert f"{sql.S}.raw_recordings_all_time" in deleted and f"{sql.S}.lb_stats_ranges" in deleted

    def test_models_use_log_table_in_prod(self, monkeypatch):
        bq = _mock_bq()
        self._run(bq, monkeypatch)
        assert any(lr.LOG_TABLE in c.args[0] for c in bq.query.call_args_list if "CREATE TABLE" in c.args[0])

    def test_failed_validation_never_touches_prod(self, monkeypatch):
        bq = _mock_bq(canary_ok=False)
        with pytest.raises(RefreshError, match="Validation failed"):
            self._run(bq, monkeypatch)
        bq.copy_table.assert_not_called()
        assert self._statuses(bq) == ["invalid"]

    # -- Which failures are a verdict on the export (invalid) and which are retried (failed) --

    def test_only_one_canary_reads_prod_data_other_than_the_export(self):
        reads_prod = {name for name, q in sql.CANARY_CHECKS.items() if f"`{sql.P}." in q}
        assert reads_prod == sql.CANARIES_USING_OTHER_PROD_DATA == {"recordings_join_musicbrainz"}

    def test_canary_on_other_prod_data_fails_the_run_but_not_the_export(self, monkeypatch):
        # e.g. a stale mb_recordings: our fault, so the same export must be retried.
        bq = _mock_bq(failing_canaries=["recordings_join_musicbrainz"])
        with pytest.raises(RefreshError, match="recordings_join_musicbrainz") as exc:
            self._run(bq, monkeypatch)
        assert not isinstance(exc.value, ValidationError)
        assert not str(exc.value).startswith(common.VALIDATION_ERROR_PREFIX)
        bq.copy_table.assert_not_called()
        assert self._statuses(bq) == ["failed"]
        assert common.RunLog(bq, "p.d.log").validation_failed_on(DUMP_ID) is None
        with pytest.raises(RefreshError):
            self._run(bq, monkeypatch)  # the next run tries the same export again
        assert self._statuses(bq) == ["failed", "failed"]

    @pytest.mark.parametrize("name", sorted(set(sql.CANARY_CHECKS) - sql.CANARIES_USING_OTHER_PROD_DATA))
    def test_canary_on_the_export_alone_marks_it_invalid(self, monkeypatch, name):
        bq = _mock_bq(failing_canaries=[name])
        with pytest.raises(ValidationError, match=name):
            self._run(bq, monkeypatch)
        assert self._statuses(bq) == ["invalid"]

    def test_both_kinds_of_failure_mark_the_export_invalid(self, monkeypatch):
        bq = _mock_bq(failing_canaries=["all_ranges_have_users", "recordings_join_musicbrainz"])
        with pytest.raises(ValidationError, match="all_ranges_have_users.*recordings_join_musicbrainz"):
            self._run(bq, monkeypatch)
        assert self._statuses(bq) == ["invalid"]

    def test_row_count_outside_bounds_marks_the_export_invalid(self, monkeypatch):
        # This is what caught export 2852 (ratio 0.795 outside [0.8, 1.4]).
        bq = _mock_bq()
        bq.get_table.side_effect = lambda t: MagicMock(num_rows=795 if t.startswith(sql.S) else 1000, labels={})
        with pytest.raises(ValidationError, match="ratio 0.795"):
            self._run(bq, monkeypatch)
        assert self._statuses(bq) == ["invalid"]

    def test_row_count_drop_fails_validation(self, monkeypatch):
        bq = _mock_bq()
        bq.get_table.side_effect = lambda t: MagicMock(num_rows=100 if t.startswith(sql.S) else 1000, labels={})
        with pytest.raises(ValidationError, match="ratio"):
            self._run(bq, monkeypatch)
        bq.copy_table.assert_not_called()

    # -- An export that failed validation is tried once, then waited out --

    def test_skips_export_that_already_failed_validation(self, monkeypatch, caplog):
        failed_at = datetime(2026, 12, 21, 12, 22, tzinfo=UTC)
        bq = _mock_bq(log_rows=[_log_row(DUMP_ID, "invalid", "Validation failed, prod untouched: x", failed_at)])
        with caplog.at_level(logging.WARNING):
            rc, extract, load = self._run(bq, monkeypatch)
        assert rc == 0
        extract.assert_not_called()
        load.assert_not_called()
        bq.copy_table.assert_not_called()
        assert self._statuses(bq) == []  # nothing ran, so nothing to record
        assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
            (
                "WARNING",
                f"Export {DUMP_ID} failed validation on 2026-12-21, waiting for a newer export; use --force to retry",
            )
        ]

    def test_skips_export_whose_validation_failure_predates_the_invalid_status(self, monkeypatch):
        # Rows written before `invalid` existed: status `failed`, error starts "Validation failed".
        legacy = "Validation failed, prod untouched: all_ranges_have_users: ranges=18 min_users=0\nTraceback ..."
        bq = _mock_bq(log_rows=[_log_row(DUMP_ID, "failed", legacy)])
        rc, extract, _ = self._run(bq, monkeypatch)
        assert rc == 0
        extract.assert_not_called()

    @pytest.mark.parametrize(
        "error",
        [
            "Load into listenbrainz_staging.raw_artists_week failed: 503 backend error",
            "Download of https://example.test/x failed after 10 resumes: ReadTimeout('')",
            "SHA256 mismatch: expected aa, got bb",
            None,
        ],
    )
    def test_transient_failure_is_retried_on_the_next_run(self, monkeypatch, error):
        bq = _mock_bq(log_rows=[_log_row(DUMP_ID, "failed", error), _log_row(DUMP_ID, "partial_publish", "x")])
        rc, extract, _ = self._run(bq, monkeypatch)
        assert rc == 0
        extract.assert_called_once()
        assert self._statuses(bq) == ["success"]

    def test_validation_failure_of_another_export_does_not_skip(self, monkeypatch):
        bq = _mock_bq(log_rows=[_log_row("2647-20260901-000002", "invalid", "Validation failed")])
        _, extract, _ = self._run(bq, monkeypatch)
        extract.assert_called_once()

    def test_force_retries_export_that_failed_validation(self, monkeypatch):
        bq = _mock_bq(log_rows=[_log_row(DUMP_ID, "invalid", "Validation failed")])
        rc, extract, _ = self._run(bq, monkeypatch, force=True)
        assert rc == 0
        extract.assert_called_once()
        assert self._statuses(bq) == ["success"]

    def test_no_publish_still_builds_an_export_that_failed_validation(self, monkeypatch):
        bq = _mock_bq(log_rows=[_log_row(DUMP_ID, "invalid", "Validation failed")])
        _, extract, _ = self._run(bq, monkeypatch, do_publish=False)
        extract.assert_called_once()

    def test_validation_failure_then_next_run_skips(self, monkeypatch):
        bq = _mock_bq(canary_ok=False)
        with pytest.raises(ValidationError):
            self._run(bq, monkeypatch)
        rc, extract, _ = self._run(bq, monkeypatch)
        assert rc == 0
        extract.assert_not_called()
        assert self._statuses(bq) == ["invalid"]

    def test_load_failure_then_next_run_retries(self, monkeypatch):
        bq = _mock_bq()
        monkeypatch.setattr(lr, "build_models", MagicMock(side_effect=RefreshError("Model x failed: 503")))
        with pytest.raises(RefreshError):
            self._run(bq, monkeypatch)
        monkeypatch.setattr(lr, "build_models", MagicMock())
        rc, extract, _ = self._run(bq, monkeypatch)
        assert rc == 0
        extract.assert_called_once()
        assert self._statuses(bq) == ["failed", "success"]

    def test_empty_file_found_at_extract_is_recorded_as_invalid_without_loading(self, monkeypatch):
        bq = _mock_bq()
        monkeypatch.setattr(lr, "resolve_dump", MagicMock(return_value=lr.StatsDump(DUMP_ID, "u", SHA)))
        monkeypatch.setattr(
            lr, "extract_dump_to_gcs", MagicMock(side_effect=ValidationError("Validation failed, prod untouched: e"))
        )
        load = MagicMock()
        monkeypatch.setattr(lr, "load_raw_tables", load)
        with pytest.raises(ValidationError):
            lr.run(bq, MagicMock(), MagicMock())
        load.assert_not_called()
        assert self._statuses(bq) == ["invalid"]
        assert lr.run(bq, MagicMock(), MagicMock()) == 0  # next run waits

    def test_validation_failure_query_tells_invalid_from_transient(self):
        assert common.VALIDATION_FAILURE_SQL == (
            "status = 'invalid' OR (status = 'failed' AND STARTS_WITH(error, 'Validation failed'))"
        )

    # -- Stale alert --

    def test_stale_alert_names_the_export_that_failed_validation(self, monkeypatch, caplog):
        bq = _mock_bq(
            last_success="2647-20260901-000002",
            last_success_at=datetime.now(UTC) - timedelta(days=46),
            log_rows=[_log_row(DUMP_ID, "invalid", "Validation failed")],
        )
        with caplog.at_level(logging.WARNING):
            self._run(bq, monkeypatch)
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert errors == [
            "ListenBrainz data is stale: no successful refresh in over 35 days (last: 2647-20260901-000002); "
            f"newest export {DUMP_ID} failed validation"
        ]

    def test_stale_alert_does_not_blame_an_export_that_was_published_after_all(self, monkeypatch, caplog):
        # X failed validation, then `--force` published it; no newer export for 5 weeks.
        bq = _mock_bq(
            published=True,
            last_success=DUMP_ID,
            last_success_at=datetime.now(UTC) - timedelta(days=46),
            log_rows=[_log_row(DUMP_ID, "invalid", "Validation failed")],
        )
        with caplog.at_level(logging.WARNING):
            rc, extract, _ = self._run(bq, monkeypatch)
        assert rc == 0
        extract.assert_not_called()
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == [
            f"ListenBrainz data is stale: no successful refresh in over 35 days (last: {DUMP_ID})"
        ]

    def test_bigquery_error_during_validation_is_not_a_verdict_on_the_export(self, monkeypatch):
        from google.api_core.exceptions import ServiceUnavailable

        bq = _mock_bq()
        bq.get_table.side_effect = ServiceUnavailable("backend error")
        monkeypatch.setattr(lr, "build_models", MagicMock())
        with pytest.raises(ServiceUnavailable):
            self._run(bq, monkeypatch)
        assert self._statuses(bq) == ["failed"]
        bq.get_table.side_effect = None
        rc, extract, _ = self._run(bq, monkeypatch)  # next run retries
        assert rc == 0
        assert extract.call_count == 1
        assert self._statuses(bq) == ["failed", "success"]

    def test_publish_with_no_staging_tables_does_not_mark_the_export_invalid(self):
        from google.api_core.exceptions import NotFound

        bq = _mock_bq()
        bq.get_table.side_effect = NotFound("no such table")
        with pytest.raises(RefreshError, match="staging tables not built") as exc:
            lr.publish_existing(bq, MagicMock(), DUMP_ID)
        assert not isinstance(exc.value, ValidationError)
        assert self._statuses(bq) == ["failed"]

    def test_stale_alert_gives_no_reason_for_a_healthy_export(self, monkeypatch, caplog):
        bq = _mock_bq(last_success="2647-20260901-000002", last_success_at=datetime.now(UTC) - timedelta(days=46))
        with caplog.at_level(logging.WARNING):
            self._run(bq, monkeypatch)
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert errors == [
            "ListenBrainz data is stale: no successful refresh in over 35 days (last: 2647-20260901-000002)"
        ]

    def test_stale_alert_still_fires_when_the_mirror_is_unreachable(self, monkeypatch, caplog):
        bq = _mock_bq(last_success="2647-20260901-000002", last_success_at=datetime.now(UTC) - timedelta(days=46))
        monkeypatch.setattr(lr, "resolve_dump", MagicMock(side_effect=httpx.ConnectError("down")))
        with caplog.at_level(logging.WARNING), pytest.raises(httpx.ConnectError):
            lr.run(bq, MagicMock(), MagicMock())
        assert [r.levelname for r in caplog.records] == ["ERROR"]

    def test_partial_publish_is_recorded_and_staging_kept(self, monkeypatch):
        bq = _mock_bq()

        def copy_table(src, dest, job_config=None):
            job = MagicMock()
            if dest.endswith(sql.MODEL_ORDER[1]):
                job.result.side_effect = RuntimeError("quota")
            return job

        bq.copy_table.side_effect = copy_table
        with pytest.raises(PartialPublishError) as exc:
            self._run(bq, monkeypatch)
        assert exc.value.published == sql.MODEL_ORDER[:1]
        assert bq.copy_table.call_count == 1 + PUBLISH_ATTEMPTS
        assert self._statuses(bq) == ["partial_publish"]
        bq.delete_table.assert_not_called()

    def test_no_publish_leaves_staging(self, monkeypatch):
        bq = _mock_bq()
        rc, _, _ = self._run(bq, monkeypatch, do_publish=False)
        assert rc == 0
        bq.copy_table.assert_not_called()
        bq.delete_table.assert_not_called()

    def test_skip_extract_needs_dump_id(self, monkeypatch):
        with pytest.raises(RefreshError, match="need --dump-id"):
            self._run(_mock_bq(), monkeypatch, skip_extract=True)

    def test_skip_extract_rebuilds_without_loading(self, monkeypatch):
        bq = _mock_bq()
        _, extract, load = self._run(bq, monkeypatch, dump_id=DUMP_ID, skip_extract=True, do_publish=False)
        extract.assert_not_called()
        load.assert_not_called()
        lr.resolve_dump.assert_not_called()  # type: ignore[attr-defined]

    def test_reuse_gcs_loads_without_downloading(self, monkeypatch):
        bq = _mock_bq()
        _, extract, load = self._run(bq, monkeypatch, dump_id=DUMP_ID, reuse_gcs=True, do_publish=False)
        extract.assert_not_called()
        load.assert_called_once_with(bq, DUMP_ID)

    def test_publish_existing(self, monkeypatch):
        bq = _mock_bq()
        assert lr.publish_existing(bq, MagicMock(), DUMP_ID) == 0
        assert len(bq.copy_table.call_args_list) == len(sql.MODEL_ORDER)
        assert self._statuses(bq) == ["success"]

    def test_load_raw_tables_loads_every_file(self):
        bq = _mock_bq()
        lr.load_raw_tables(bq, DUMP_ID)
        dests = [c.args[1] for c in bq.load_table_from_uri.call_args_list]
        assert dests == [f"{sql.S}.raw_{name}" for name in sql.RAW_FILES]

    def test_load_failure_raises_refresh_error(self):
        bq = _mock_bq()
        bq.load_table_from_uri.return_value.result.side_effect = RuntimeError("bad json")
        with pytest.raises(RefreshError, match="Load into"):
            lr.load_raw_tables(bq, DUMP_ID)

    def test_build_models_in_order(self):
        bq = _mock_bq()
        lr.build_models(bq)
        scripts = [c.args[0] for c in bq.query.call_args_list]
        assert scripts == [sql.MODELS[n] for n in sql.MODEL_ORDER]

    def test_main_returns_1_on_failure(self, monkeypatch):
        monkeypatch.setattr(lr.bigquery, "Client", MagicMock())
        monkeypatch.setattr(lr.storage, "Client", MagicMock())
        monkeypatch.setattr(lr, "run", MagicMock(side_effect=RefreshError("boom")))
        assert lr.main(["run"]) == 1

    def test_main_status(self, monkeypatch):
        monkeypatch.setattr(lr.bigquery, "Client", MagicMock(return_value=_mock_bq()))
        assert lr.main(["status"]) == 0


# --------------------------------------------------------------------------
# Stale alert (refresh_common.RunLog.warn_if_stale, shared with mb-refresh)
# --------------------------------------------------------------------------


class TestStaleAlert:
    LAST = "2789-20261115-000003"

    @pytest.fixture(autouse=True)
    def _in_cloud_run(self, monkeypatch):
        monkeypatch.setenv("CLOUD_RUN_JOB", "lb-refresh")

    def _warn(self, caplog, age_days, bq=None, reason=None):
        bq = bq or _mock_bq(last_success=self.LAST, last_success_at=datetime.now(UTC) - timedelta(days=age_days))
        caplog.clear()
        with caplog.at_level(logging.INFO):
            common.RunLog(bq, "p.d.log").warn_if_stale("ListenBrainz", 35, reason=reason)
        return bq, [(r.levelname, r.getMessage()) for r in caplog.records]

    def _errors(self, records):
        return [m for level, m in records if level == "ERROR"]

    def test_fresh_data_logs_nothing(self, caplog):
        bq, records = self._warn(caplog, 35)
        assert records == []
        assert bq.log_rows == []

    def test_no_successful_run_yet_logs_nothing(self, caplog):
        _, records = self._warn(caplog, 0, bq=_mock_bq())
        assert records == []

    def test_message_is_identical_whatever_the_age(self, caplog):
        # The error monitor groups by message, so the day count must stay out of the ERROR.
        messages = {tuple(self._errors(self._warn(caplog, age)[1])) for age in (36, 38, 45, 120)}
        assert messages == {
            ("ListenBrainz data is stale: no successful refresh in over 35 days (last: 2789-20261115-000003)",)
        }

    def test_exact_age_is_logged_at_info(self, caplog):
        _, records = self._warn(caplog, 45)
        assert [m for level, m in records if level == "INFO"] == [
            f"ListenBrainz last successful refresh {self.LAST} finished "
            f"{datetime.now(UTC) - timedelta(days=45):%Y-%m-%d}, 45 days ago"
        ]

    def test_one_error_per_stale_episode(self, caplog):
        bq, first = self._warn(caplog, 45)
        assert len(self._errors(first)) == 1
        assert [(r["status"], r["dump_id"]) for r in bq.log_rows] == [("stale_alert", self.LAST)]
        _, second = self._warn(caplog, 45, bq=bq, reason="newest export 2852-20261215-000003 failed validation")
        assert self._errors(second) == []
        assert (
            "WARNING",
            "ListenBrainz data is stale: no successful refresh in over 35 days (last: 2789-20261115-000003); "
            "newest export 2852-20261215-000003 failed validation [already alerted]",
        ) in second
        assert len(bq.log_rows) == 1

    def test_alert_from_an_earlier_episode_does_not_silence_this_one(self, caplog):
        earlier = _log_row("2647-20260901-000002", "stale_alert", "x", datetime.now(UTC) - timedelta(days=90))
        bq = _mock_bq(
            last_success=self.LAST, last_success_at=datetime.now(UTC) - timedelta(days=45), log_rows=[earlier]
        )
        _, records = self._warn(caplog, 45, bq=bq)
        assert len(self._errors(records)) == 1

    def test_marker_written_for_another_episode_after_this_success_does_not_silence_it(self, caplog):
        # A run read last success A, then B was published, then the run wrote A's marker:
        # the row is newer than B's success but belongs to A's episode.
        late = _log_row("2647-20260901-000002", "stale_alert", "x", datetime.now(UTC) - timedelta(days=44))
        bq = _mock_bq(last_success=self.LAST, last_success_at=datetime.now(UTC) - timedelta(days=45), log_rows=[late])
        _, records = self._warn(caplog, 45, bq=bq)
        assert len(self._errors(records)) == 1
        assert [(r["status"], r["dump_id"]) for r in bq.log_rows][-1] == ("stale_alert", self.LAST)

    def test_stale_marker_query_matches_the_episode(self):
        bq = _mock_bq(last_success=self.LAST, last_success_at=datetime.now(UTC) - timedelta(days=45))
        common.RunLog(bq, "p.d.log").warn_if_stale("ListenBrainz", 35)
        (call,) = [c for c in bq.query.call_args_list if "status = 'stale_alert'" in c.args[0]]
        assert "dump_id = @d AND finished_at > @since" in call.args[0]
        assert {p.name: p.value for p in call.kwargs["job_config"].query_parameters}["d"] == self.LAST

    def test_alert_repeats_if_it_could_not_be_recorded(self, caplog):
        bq = _mock_bq(last_success=self.LAST, last_success_at=datetime.now(UTC) - timedelta(days=45))
        inner = bq.query.side_effect

        def query(q, job_config=None):
            if "INSERT INTO" in q:
                raise RuntimeError("quota")
            return inner(q, job_config=job_config)

        bq.query.side_effect = query
        for _ in range(2):
            _, records = self._warn(caplog, 45, bq=bq)
            assert len(self._errors(records)) == 1

    def test_run_outside_cloud_run_does_not_use_up_the_alert(self, caplog, monkeypatch):
        # Its ERROR goes to a terminal, not to the error monitor.
        monkeypatch.delenv("CLOUD_RUN_JOB")
        bq, first = self._warn(caplog, 45)
        assert len(self._errors(first)) == 1
        assert bq.log_rows == []
        monkeypatch.setenv("CLOUD_RUN_JOB", "lb-refresh")
        _, second = self._warn(caplog, 45, bq=bq)
        assert len(self._errors(second)) == 1
