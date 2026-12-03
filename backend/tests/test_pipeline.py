import pytest

from app.db.models import Lead
from app.services.pipeline import InputError, lead_response, validate_input


# --- validation of untrusted input ------------------------------------------

@pytest.mark.parametrize("bad", [None, 123, 4.5, ["a"], {"a": 1}, True, b"bytes"])
def test_raw_text_must_be_a_string(bad):
    with pytest.raises(InputError) as e:
        validate_input("email", bad)
    assert e.value.field == "raw_text"


@pytest.mark.parametrize("empty", ["", "   ", "\n\t ", "\x00\x00"])
def test_raw_text_must_not_be_empty(empty):
    with pytest.raises(InputError, match="empty"):
        validate_input("email", empty)


def test_raw_text_too_long():
    with pytest.raises(InputError, match="too long"):
        validate_input("email", "x" * 20_001)
    validate_input("email", "x" * 20_000)


def test_nul_bytes_stripped_not_rejected():
    assert validate_input("email", "he\x00llo")[1] == "hello"


def test_source_normalised_and_validated():
    assert validate_input(" EMAIL ", "x")[0] == "email"
    for ok in ("email", "form", "dm", "transcript"):
        assert validate_input(ok, "x")[0] == ok
    for bad in ("whatsapp", 5, ["email"], "email; drop table"):
        with pytest.raises(InputError) as e:
            validate_input(bad, "x")
        assert e.value.field == "source" and "email" in e.value.message


def test_missing_source_defaults_to_form():
    assert validate_input(None, "x")[0] == "form" and validate_input("  ", "x")[0] == "form"


def test_external_id_handling():
    assert validate_input("email", "x", None)[2] is None
    assert validate_input("email", "x", "")[2] is None
    assert validate_input("email", "x", "  A-1 ")[2] == "A-1"
    assert validate_input("email", "x", 42)[2] == "42"
    for bad in (True, 1.5, ["a"], {"a": 1}):
        with pytest.raises(InputError):
            validate_input("email", "x", bad)
    with pytest.raises(InputError, match="too long"):
        validate_input("email", "x", "a" * 256)


def test_text_is_stripped():
    assert validate_input("email", "  hi  \n")[1] == "hi"


# --- response shape ----------------------------------------------------------

def test_response_matches_contract_and_drops_extra_keys():
    lead = Lead(id="L1", status="AUTO_QUALIFIED", routing_reason="ok",
                extracted={"contact_name": "N", "email": "n@x.io", "company_name": None, "company_domain": None,
                           "intent": "SALES", "urgency": "HIGH", "budget": None, "summary": "s",
                           "confidence_score": 0.9, "missing_fields": ["budget"], "extra_internal": 1},
                enrichment={"domain_valid": True, "is_free_email": False, "website_live": True,
                            "website_status_code": 200, "website_title": "T", "enrichment_errors": []})
    r = lead_response(lead)
    assert set(r) == {"lead_id", "status", "duplicate", "extracted", "enrichment", "routing_reason"}
    assert "extra_internal" not in r["extracted"] and r["extracted"]["intent"] == "SALES"
    assert r["enrichment"]["website_status_code"] == 200 and r["duplicate"] is False
    assert lead_response(lead, duplicate=True)["duplicate"] is True


def test_response_for_unprocessed_lead_has_null_sections():
    r = lead_response(Lead(id="L2", status="PENDING"))
    assert r["extracted"] is None and r["enrichment"] is None
