import asyncio
import time

import httpx
import pytest

from app.db.models import Lead
from app.main import app
from app.services import csv_batch, pipeline
from app.services.csv_batch import CSVError, create_batch, parse_csv, run_batch, summarize
from app.services.pipeline import IngestResult, InputError

SAMPLE = (
    b'source,raw_text\n'
    b'email,"Hi, I\'m Aarav from Northstar Robotics (northstar.ai). Need a custom workflow\n'
    b'    integration by next month, budget $12k. Reach me at aarav@northstar.ai"\n'
    b'form,"BUY CHEAP FOLLOWERS NOW CLICK HERE!!!"\n'
    b'dm,"looking for help with a billing bug on our account, no email attached"\n'
)


# --- parsing ---------------------------------------------------------------------------

def test_task_sample_csv_parses_including_multiline_quoted_cell():
    rows = parse_csv(SAMPLE)
    assert [r.row for r in rows] == [1, 2, 3] and [r.source for r in rows] == ["email", "form", "dm"]
    assert "Northstar" in rows[0].raw_text and "\n" in rows[0].raw_text and rows[0].external_id is None
    assert all(r.parse_error is None for r in rows)


def test_bom_crlf_header_case_whitespace_order_and_extra_columns():
    data = "﻿ Raw_Text , SOURCE,External_ID,notes\r\nhello,email,X-1,ignored\r\nworld,dm,,x\r\n".encode()
    rows = parse_csv(data)
    assert (rows[0].source, rows[0].raw_text, rows[0].external_id) == ("email", "hello", "X-1")
    assert rows[1].external_id == ""  # blank cell; the pipeline treats it as absent


def test_blank_lines_are_skipped_and_not_counted():
    rows = parse_csv(b"source,raw_text\n\nemail,one\n , \n\ndm,two\n")
    assert [(r.row, r.raw_text) for r in rows] == [(1, "one"), (2, "two")]


@pytest.mark.parametrize("data,fragment", [
    (b"", "empty"), (b"   \n\n", "empty"), (b"source,raw_text\n", "no data rows"),
    (b"source,text\nemail,hi\n", "raw_text"), (b"raw_text\nhi\n", "source"), (b"a,b,c\n1,2,3\n", "Missing required"),
    (b"source,raw_text,raw_text\nemail,a,b\n", "Duplicate"),
    (b"source,raw_text\n\xff\xfe\xfa,x\n", "UTF-8"),
])
def test_whole_file_problems_raise_csverror_with_a_clear_message(data, fragment):
    with pytest.raises(CSVError) as e:
        parse_csv(data)
    assert fragment in str(e.value)


def test_header_error_lists_what_was_found():
    with pytest.raises(CSVError) as e:
        parse_csv(b"name,message\nx,y\n")
    assert "name, message" in str(e.value) and "Expected: source, raw_text" in str(e.value)


def test_size_and_row_caps():
    with pytest.raises(CSVError, match="too large"):
        parse_csv(b"source,raw_text\n" + b"email,x\n" * 200_000)
    parse_csv(b"source,raw_text\n" + b"email,x\n" * csv_batch.MAX_ROWS)  # exactly the cap is fine
    with pytest.raises(CSVError, match="Too many rows"):
        parse_csv(b"source,raw_text\n" + b"email,x\n" * (csv_batch.MAX_ROWS + 1))


def test_unquoted_commas_flag_only_that_row():
    rows = parse_csv(b"source,raw_text\nemail,hello, I am Bob, bob@x.io\ndm,fine\n")
    assert rows[0].parse_error and "double quotes" in rows[0].parse_error and rows[0].raw_text is None
    assert rows[1].parse_error is None and rows[1].raw_text == "fine"


def test_short_rows_become_row_level_input_errors_later_not_file_errors():
    rows = parse_csv(b"source,raw_text\nemail\ndm,ok\n")
    assert rows[0].raw_text is None and rows[0].parse_error is None


def test_unterminated_quote_does_not_crash():
    rows = parse_csv(b'source,raw_text\nemail,"never closed\ndm,swallowed\n')
    assert len(rows) == 1  # everything after the open quote is one cell; the pipeline caps its length


def test_nul_bytes_are_stripped():
    assert parse_csv(b"source,raw_text\nemail,he\x00llo\n")[0].raw_text == "hello"


def test_hostile_cells_are_just_data():
    rows = parse_csv(b'source,raw_text\nemail,"=HYPERLINK(""http://evil"")"\ndm,"<script>alert(1)</script> \'; DROP TABLE leads;--"\n')
    assert rows[0].raw_text.startswith("=HYPERLINK") and "DROP TABLE" in rows[1].raw_text


# --- runner ---------------------------------------------------------------------------------

def fake_result(status="AUTO_QUALIFIED", duplicate=False, pending=False):
    return IngestResult(Lead(id="L" + str(time.monotonic_ns()), status=status), duplicate=duplicate, still_processing=pending)


def make_batch(n, extra=b""):
    data = b"source,raw_text\n" + b"".join(b"email,lead %d\n" % i for i in range(1, n + 1)) + extra
    return create_batch("t.csv", parse_csv(data))


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(csv_batch, "STAGGER", 0.02)
    csv_batch.store.clear()


def test_all_rows_processed_and_summarised():
    async def ingest(src, text, ext): return fake_result()
    b = make_batch(7)
    asyncio.run(run_batch(b, ingest))
    s = summarize(b)
    assert b.finished and s["status"] == "done" and s["total"] == 7 and s["succeeded"] == 7 and s["failed"] == 0
    assert s["by_lead_status"] == {"AUTO_QUALIFIED": 7} and all(r.status == "done" and r.lead_id for r in b.rows)


def test_concurrency_never_exceeds_three():
    live = {"now": 0, "max": 0}

    async def ingest(src, text, ext):
        live["now"] += 1; live["max"] = max(live["max"], live["now"])
        await asyncio.sleep(0.05)
        live["now"] -= 1
        return fake_result()
    asyncio.run(run_batch(make_batch(12), ingest))
    assert live["max"] == csv_batch.CONCURRENCY == 3


def test_row_starts_are_staggered():
    starts = []

    async def ingest(src, text, ext):
        starts.append(time.monotonic()); return fake_result()
    asyncio.run(run_batch(make_batch(6), ingest))
    gaps = [b - a for a, b in zip(sorted(starts), sorted(starts)[1:])]
    assert min(gaps) >= 0.015  # 20ms stagger in this test (350ms in production)


def test_failures_are_isolated_per_row():
    async def ingest(src, text, ext):
        if text == "lead 2": raise RuntimeError("boom")
        if text == "lead 3": raise InputError("raw_text", "must not be empty")
        if text == "lead 4": return fake_result("NEEDS_REVIEW", duplicate=True)
        if text == "lead 5": return fake_result("PENDING", duplicate=True, pending=True)
        return fake_result("REJECTED")
    b = make_batch(6)
    asyncio.run(run_batch(b, ingest))
    st = {r.row: r for r in b.rows}
    assert st[2].status == "failed" and "Internal error (RuntimeError)" in st[2].error and "boom" not in st[2].error
    assert st[3].status == "failed" and "raw_text must not be empty" in st[3].error
    assert st[4].duplicate and st[4].lead_status == "NEEDS_REVIEW"
    assert st[5].lead_status == "PROCESSING"
    assert [st[i].status for i in (1, 4, 5, 6)] == ["done"] * 4  # the rest of the file was unaffected
    s = summarize(b)
    assert s["succeeded"] == 4 and s["failed"] == 2 and s["duplicates"] == 2 and s["finished"] == 6


def test_malformed_rows_fail_without_reaching_the_pipeline():
    seen = []

    async def ingest(src, text, ext):
        seen.append(text); return fake_result()
    b = create_batch("t.csv", parse_csv(b"source,raw_text\nemail,a, b, c\ndm,ok\n"))
    asyncio.run(run_batch(b, ingest))
    assert seen == ["ok"] and b.rows[0].status == "failed" and b.rows[1].status == "done"


def test_a_hung_row_times_out_alone(monkeypatch):
    monkeypatch.setattr(csv_batch, "ROW_TIMEOUT", 0.1)

    async def ingest(src, text, ext):
        if text == "lead 2": await asyncio.sleep(5)
        return fake_result()
    b = make_batch(4)
    start = time.monotonic()
    asyncio.run(run_batch(b, ingest))
    assert time.monotonic() - start < 2 and b.rows[1].status == "failed" and "Timed out" in b.rows[1].error
    assert sum(r.status == "done" for r in b.rows) == 3


def test_interrupted_run_leaves_nothing_in_progress():
    async def go():
        b = make_batch(5)

        async def ingest(src, text, ext):
            await asyncio.sleep(10)
        t = asyncio.create_task(run_batch(b, ingest))
        await asyncio.sleep(0.1)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        return b
    b = asyncio.run(go())
    assert b.finished and all(r.status == "failed" and "interrupted" in r.error for r in b.rows)


def test_store_tracks_active_batches_and_evicts_oldest_finished():
    store = csv_batch.BatchStore()
    first = make_batch(1)
    store.add(first)
    assert store.active_count() == 1
    first.finished_at = first.created_at
    for _ in range(csv_batch.MAX_STORED_BATCHES + 3):
        b = make_batch(1); b.finished_at = b.created_at; store.add(b)
    assert store.get(first.id) is None and len(store._batches) == csv_batch.MAX_STORED_BATCHES
    live = make_batch(1)
    store.add(live)
    assert store.active_count() == 1 and store.get(live.id) is live  # unfinished batches are never evicted


# --- HTTP API ----------------------------------------------------------------------------------

def api(coro_fn):
    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            return await coro_fn(c)
    return asyncio.run(go())


async def wait_done(c, batch_id, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        d = (await c.get(f"/api/batches/{batch_id}")).json()
        if d["status"] == "done":
            return d
        await asyncio.sleep(0.05)
    raise AssertionError("batch did not finish")


@pytest.fixture
def fake_pipeline(monkeypatch):
    async def ingest(source, raw_text, external_id=None, **kw):
        return fake_result("REJECTED" if "CHEAP" in (raw_text or "") else "NEEDS_REVIEW")
    monkeypatch.setattr(pipeline, "ingest_lead", ingest)


def test_upload_multipart_then_poll_to_completion(fake_pipeline):
    async def scenario(c):
        r = await c.post("/api/batches", files={"file": ("leads.csv", SAMPLE, "text/csv")})
        assert r.status_code == 202
        body = r.json()
        assert body["total"] == 3 and body["status"] in ("running", "done") and body["poll_url"].endswith(body["batch_id"])
        return await wait_done(c, body["batch_id"])
    d = api(scenario)
    assert d["succeeded"] == 3 and d["failed"] == 0 and d["filename"] == "leads.csv"
    assert [r["lead_status"] for r in d["rows"]] == ["NEEDS_REVIEW", "REJECTED", "NEEDS_REVIEW"]
    assert d["by_lead_status"] == {"NEEDS_REVIEW": 2, "REJECTED": 1}


def test_upload_raw_csv_body_works_for_curl(fake_pipeline):
    async def scenario(c):
        r = await c.post("/api/batches", content=SAMPLE, headers={"content-type": "text/csv"})
        return r.status_code, (await wait_done(c, r.json()["batch_id"]))["succeeded"]
    assert api(scenario) == (202, 3)


def test_bad_files_get_clear_400s_and_no_batch_is_created():
    async def scenario(c):
        out = []
        out.append(await c.post("/api/batches", files={"file": ("x.csv", b"name,msg\na,b\n", "text/csv")}))
        out.append(await c.post("/api/batches", files={"file": ("x.csv", b"", "text/csv")}))
        out.append(await c.post("/api/batches", files={"other": ("x.csv", SAMPLE, "text/csv")}))
        out.append(await c.post("/api/batches", data={"file": "just a string"}, files={"z": ("z", b"1")}))
        out.append(await c.post("/api/batches", content=b"\xff\xfe", headers={"content-type": "text/csv"}))
        return out
    rs = api(scenario)
    assert [r.status_code for r in rs] == [400] * 5
    assert rs[0].json()["error"] == "invalid_csv" and "raw_text" in rs[0].json()["message"]
    assert rs[2].json()["error"] == "invalid_upload"
    assert csv_batch.store.active_count() == 0


def test_oversized_upload_is_refused_413():
    async def scenario(c):
        big = b"source,raw_text\n" + b"email,x\n" * 200_000
        return await c.post("/api/batches", files={"file": ("big.csv", big, "text/csv")})
    r = api(scenario)
    assert r.status_code == 413 and r.json()["error"] == "payload_too_large"


def test_malformed_rows_reported_per_row_over_http(monkeypatch):
    async def validating(source, raw_text, external_id=None, **kw):
        pipeline.validate_input(source, raw_text, external_id)  # the real input validation
        return fake_result("NEEDS_REVIEW")
    monkeypatch.setattr(pipeline, "ingest_lead", validating)
    data = b'source,raw_text\nemail,"ok lead"\nemail,too, many, commas\nfax,"bad source"\nemail,""\ndm,"also fine"\n'

    async def scenario(c):
        r = await c.post("/api/batches", content=data, headers={"content-type": "text/csv"})
        return await wait_done(c, r.json()["batch_id"])
    d = api(scenario)
    rows = d["rows"]
    assert [r["status"] for r in rows] == ["done", "failed", "failed", "failed", "done"]
    assert "double quotes" in rows[1]["error"] and "source must be one of" in rows[2]["error"] and "must not be empty" in rows[3]["error"]
    assert d["succeeded"] == 2 and d["failed"] == 3 and d["total"] == 5  # the file was never aborted


def test_unknown_batch_404():
    r = api(lambda c: c.get("/api/batches/nope"))
    assert r.status_code == 404 and r.json()["error"] == "not_found"


def test_too_many_concurrent_batches_get_429_with_retry_after(monkeypatch):
    async def slow(source, raw_text, external_id=None, **kw):
        await asyncio.sleep(0.5); return fake_result()
    monkeypatch.setattr(pipeline, "ingest_lead", slow)

    async def scenario(c):
        a = await c.post("/api/batches", content=SAMPLE, headers={"content-type": "text/csv"})
        b = await c.post("/api/batches", content=SAMPLE, headers={"content-type": "text/csv"})
        third = await c.post("/api/batches", content=SAMPLE, headers={"content-type": "text/csv"})
        for x in (a, b):
            await wait_done(c, x.json()["batch_id"])
        return a, b, third
    a, b, third = api(scenario)
    assert (a.status_code, b.status_code, third.status_code) == (202, 202, 429) and third.headers["retry-after"] == "30"
