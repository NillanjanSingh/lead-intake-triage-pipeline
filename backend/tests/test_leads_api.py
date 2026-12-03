import csv
import io
from datetime import datetime, timezone

import pytest

from app.api.leads import (EDITABLE, apply_edits, csv_safe, export_csv, lead_detail, lead_summary, parse_status,
                           read_int)
from app.db.models import Event, Lead, WebhookDelivery

BASE = {"contact_name": "Aarav", "email": "aarav@gmail.com", "company_name": "Northstar", "company_domain": None,
        "intent": "SALES", "urgency": "MEDIUM", "budget": None, "summary": "s", "confidence_score": 0.9,
        "missing_fields": ["company_domain", "budget"]}


def make_lead(**kw):
    base = dict(id="L1", source="email", raw_text="hello", status="NEEDS_REVIEW", routing_reason="why",
                extracted=dict(BASE), created_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
                updated_at=datetime(2026, 1, 3, tzinfo=timezone.utc),
                enrichment={"domain_valid": True, "is_free_email": True, "website_live": False,
                            "website_status_code": None, "website_title": None, "enrichment_errors": []})
    base.update(kw)
    lead = Lead(**base)
    lead.events, lead.deliveries = [], []
    return lead


# --- status filter ------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    (None, None), ("", None), ("ALL", None), ("all", None), ("needs_review", "NEEDS_REVIEW"),
    ("Needs Review", "NEEDS_REVIEW"), ("auto-qualified", "AUTO_QUALIFIED"), ("APPROVED", "APPROVED"),
    ("rejected", "REJECTED"),
])
def test_parse_status(raw, expected):
    assert parse_status(raw) == expected


@pytest.mark.parametrize("bad", ["WON", "'; drop table leads;--", "NEEDS REVIEW;", "null"])
def test_parse_status_rejects_unknown(bad):
    with pytest.raises(ValueError):
        parse_status(bad)


def test_read_int_clamps_and_validates():
    assert read_int({}, "limit", 100, 1, 500) == 100
    assert read_int({"limit": "9999"}, "limit", 100, 1, 500) == 500
    assert read_int({"limit": "-5"}, "limit", 100, 1, 500) == 1
    with pytest.raises(ValueError):
        read_int({"limit": "abc"}, "limit", 100, 1, 500)


# --- CSV export safety ---------------------------------------------------------------

@pytest.mark.parametrize("value", ["=1+1", "+cmd|' /C calc'!A0", "-2+3", "@SUM(A1)", "\t=1", "\r=1"])
def test_formula_injection_is_neutralised(value):
    assert csv_safe(value).startswith("'")


def test_normal_values_untouched():
    assert csv_safe("hello") == "hello" and csv_safe(None) == "" and csv_safe(0.9) == "0.9" and csv_safe(True) == "True"
    assert csv_safe("a=b") == "a=b" and csv_safe("") == ""


def test_export_roundtrips_hostile_content_safely():
    lead = make_lead(raw_text='=HYPERLINK("http://evil","x"), "quoted", multi\nline',
                     extracted={**BASE, "contact_name": "=cmd()", "summary": "@evil"})
    text = export_csv([lead])
    assert text.startswith("﻿")
    rows = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
    header, row = rows[0], dict(zip(rows[0], rows[1]))
    assert len(rows) == 2 and len(rows[1]) == len(header)  # embedded newline/comma/quote kept in ONE cell
    assert row["raw_text"].startswith("'=HYPERLINK") and row["contact_name"] == "'=cmd()" and row["summary"] == "'@evil"
    assert row["missing_fields"] == "company_domain; budget" and row["status"] == "NEEDS_REVIEW"


def test_export_empty_has_header_only():
    rows = list(csv.reader(io.StringIO(export_csv([]).lstrip("﻿"))))
    assert len(rows) == 1 and "lead_id" in rows[0]


def test_export_handles_lead_without_extraction():
    rows = list(csv.reader(io.StringIO(export_csv([make_lead(extracted=None, enrichment=None)]).lstrip("﻿"))))
    assert len(rows) == 2


# --- serialisation -------------------------------------------------------------------------

def test_summary_and_detail_shapes():
    s = lead_summary(make_lead(raw_text="x" * 500))
    assert len(s["preview"]) == 140 and s["company_name"] == "Northstar" and s["status"] == "NEEDS_REVIEW"
    assert lead_summary(make_lead(extracted=None))["email"] is None

    lead = make_lead()
    lead.events = [Event(step="received", detail={"a": 1}, created_at=datetime(2026, 1, 2, tzinfo=timezone.utc))]
    lead.deliveries = [WebhookDelivery(attempt=1, status_code=500, error="HTTP 500", url="https://h/…",
                                       created_at=datetime(2026, 1, 2, tzinfo=timezone.utc))]
    d = lead_detail(lead)
    assert d["raw_text"] == "hello" and d["events"][0]["step"] == "received"
    assert d["webhook_deliveries"][0]["ok"] is False and d["webhook_deliveries"][0]["destination"] == "https://h/…"
    assert d["extracted"]["email"] == "aarav@gmail.com" and d["created_at"].startswith("2026-01-02")


# --- reviewer edits -----------------------------------------------------------------------------

def test_edit_changes_fields_and_recomputes_missing():
    new, diff = apply_edits(BASE, {"company_domain": "https://www.Northstar.ai/about", "budget": "$12k"})
    assert new["company_domain"] == "www.northstar.ai" and new["budget"] == "$12k"
    assert new["missing_fields"] == []
    assert diff["budget"] == {"from": None, "to": "$12k"} and "email" not in diff


def test_edit_blank_clears_a_field_and_marks_it_missing():
    new, diff = apply_edits(BASE, {"email": "  "})
    assert new["email"] is None and "email" in new["missing_fields"] and diff["email"]["to"] is None


def test_no_op_edit_has_empty_diff():
    assert apply_edits(BASE, {"contact_name": "Aarav"})[1] == {}
    assert apply_edits(BASE, {})[1] == {}


def test_edit_works_when_there_was_no_extraction():
    new, _ = apply_edits(None, {"email": "a@acme.io", "intent": "SALES"})
    assert new["email"] == "a@acme.io" and new["intent"] == "SALES" and new["confidence_score"] == 0


@pytest.mark.parametrize("edits,field", [
    ({"email": "not-an-email"}, "email"), ({"email": "a@b"}, "email"),
    ({"intent": "BUYER"}, "intent"), ({"urgency": "NOW"}, "urgency"),
    ({"confidence_score": 7}, "confidence_score"), ({"confidence_score": "high"}, "confidence_score"),
    ({"company_domain": "not a domain"}, "company_domain"), ({"company_domain": "localhost"}, "company_domain"),
    ({"summary": None}, "summary"), ({"contact_name": 5}, "contact_name"),
    ({"status": "APPROVED"}, "status"), ({"lead_id": "x"}, "lead_id"), ({"missing_fields": []}, "missing_fields"),
])
def test_invalid_or_forbidden_edits_rejected(edits, field):
    with pytest.raises(ValueError) as e:
        apply_edits(BASE, edits)
    assert str(e.value).split("|")[0] == field


def test_status_cannot_be_smuggled_in_through_edits():
    assert "status" not in EDITABLE and "missing_fields" not in EDITABLE
