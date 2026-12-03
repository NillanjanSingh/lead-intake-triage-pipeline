from app.triage.rules import AUTO_QUALIFIED, NEEDS_REVIEW, REJECTED, triage


def lead(**kw):
    base = {
        "contact_name": None, "email": None, "company_name": None, "company_domain": None,
        "intent": "UNKNOWN", "urgency": "MEDIUM", "budget": None, "summary": "",
        "confidence_score": 0.9, "missing_fields": [],
    }
    base.update(kw)
    return base


def enrich(**kw):
    base = {"domain_valid": True, "is_free_email": False, "website_live": True,
            "website_status_code": 200, "website_title": "x", "enrichment_errors": []}
    base.update(kw)
    return base


# --- the task's sample inputs ---------------------------------------------

def test_sample_neha_freightpulse_auto_qualified():
    r = triage(lead(contact_name="Neha", email="neha@freightpulse.com", company_name="FreightPulse",
                    company_domain="freightpulse.com", intent="SALES", confidence_score=0.92), enrich())
    assert r.status == AUTO_QUALIFIED


def test_sample_rahul_gmail_needs_review():
    r = triage(lead(email="doc.rahul99@gmail.com", intent="SALES", confidence_score=0.8),
               enrich(is_free_email=True, website_live=False, website_status_code=None))
    assert r.status == NEEDS_REVIEW
    assert "Free email" in r.reason


def test_sample_aarav_northstar_auto_qualified():
    r = triage(lead(contact_name="Aarav", email="aarav@northstar.ai", company_name="Northstar Robotics",
                    company_domain="northstar.ai", intent="SALES", budget="$12k", confidence_score=0.95), enrich())
    assert r.status == AUTO_QUALIFIED


def test_sample_spam_rejected():
    r = triage(lead(intent="SPAM", confidence_score=0.99), enrich())
    assert r.status == REJECTED


def test_sample_billing_bug_no_email_needs_review():
    r = triage(lead(intent="SUPPORT", confidence_score=0.9), enrich(domain_valid=False, website_live=False))
    assert r.status == NEEDS_REVIEW


# --- boundaries and edge cases --------------------------------------------

def test_confidence_exactly_threshold_qualifies():
    assert triage(lead(email="a@acme.io", intent="PARTNERSHIP", confidence_score=0.75), enrich()).status == AUTO_QUALIFIED


def test_confidence_just_below_threshold_needs_review():
    r = triage(lead(email="a@acme.io", intent="SALES", confidence_score=0.74), enrich())
    assert r.status == NEEDS_REVIEW and "threshold" in r.reason


def test_free_email_but_live_website_qualifies():
    r = triage(lead(email="a@gmail.com", intent="SALES"), enrich(is_free_email=True, website_live=True))
    assert r.status == AUTO_QUALIFIED


def test_business_email_dead_domain_dead_website_needs_review():
    r = triage(lead(email="a@dead.example", intent="SALES"), enrich(domain_valid=False, website_live=False))
    assert r.status == NEEDS_REVIEW and "verify" in r.reason


def test_business_email_valid_domain_but_website_dead_still_qualifies():
    assert triage(lead(email="a@acme.io", intent="SALES"), enrich(website_live=False)).status == AUTO_QUALIFIED


def test_sales_without_email_needs_review():
    assert triage(lead(intent="SALES", company_name="Acme"), enrich()).status == NEEDS_REVIEW


def test_unknown_intent_with_nothing_actionable_rejected():
    assert triage(lead(intent="UNKNOWN", confidence_score=0.3), enrich()).status == REJECTED


def test_unknown_intent_with_email_needs_review():
    assert triage(lead(intent="UNKNOWN", email="a@acme.io"), enrich()).status == NEEDS_REVIEW


def test_llm_fallback_is_never_rejected():
    fallback = lead(intent="UNKNOWN", confidence_score=0)
    assert triage(fallback, None, extraction_failed=True).status == NEEDS_REVIEW


def test_missing_extracted_needs_review():
    assert triage(None, None).status == NEEDS_REVIEW


def test_missing_enrichment_does_not_crash_or_qualify():
    assert triage(lead(email="a@acme.io", intent="SALES"), None).status == NEEDS_REVIEW


def test_garbage_confidence_treated_as_zero():
    assert triage(lead(email="a@acme.io", intent="SALES", confidence_score="high"), enrich()).status == NEEDS_REVIEW


def test_confidence_above_one_is_clamped():
    assert triage(lead(email="a@acme.io", intent="SALES", confidence_score=5), enrich()).status == AUTO_QUALIFIED


def test_lowercase_intent_is_normalised():
    assert triage(lead(email="a@acme.io", intent="sales"), enrich()).status == AUTO_QUALIFIED


def test_spam_wins_even_with_good_enrichment():
    assert triage(lead(intent="SPAM", email="a@acme.io"), enrich()).status == REJECTED


def test_every_result_has_a_reason():
    for extracted in (lead(intent="SPAM"), lead(intent="SALES", email="a@acme.io"), lead(intent="SUPPORT"), None):
        assert triage(extracted, enrich()).reason
