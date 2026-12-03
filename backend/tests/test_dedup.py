from app.services.dedup import compute_content_hash as h, normalize_text


def test_same_lead_same_hash():
    assert h("email", "Hello there") == h("email", "Hello there")


def test_hash_is_sha256_hex():
    assert len(h("email", "x")) == 64 and int(h("email", "x"), 16) >= 0


def test_case_and_whitespace_differences_are_the_same_lead():
    assert h("email", "  Hello   THERE\n") == h("email", "hello there")
    assert h("email", "a\tb\r\nc") == h("email", "a b c")


def test_source_is_case_insensitive_and_trimmed():
    assert h(" EMAIL ", "x") == h("email", "x")


def test_different_source_is_a_different_lead():
    assert h("email", "hello") != h("dm", "hello")


def test_different_text_is_a_different_lead():
    assert h("email", "hello") != h("email", "hello!")


def test_unicode_normalisation():
    assert h("form", "ｈｅｌｌｏ") == h("form", "hello")  # full-width characters
    assert h("form", "café") == h("form", "café")  # composed vs decomposed


def test_external_id_wins_over_text():
    assert h("email", "first wording", "LEAD-1") == h("email", "edited wording", "LEAD-1")


def test_external_id_scoped_by_source_and_case_sensitive():
    assert h("email", "x", "A1") != h("dm", "x", "A1")
    assert h("email", "x", "A1") != h("email", "x", "a1")


def test_blank_external_id_falls_back_to_text():
    assert h("email", "x", "") == h("email", "x", None) == h("email", "x", "   ")


def test_external_id_hash_differs_from_text_hash():
    assert h("email", "x", "x") != h("email", "x")


def test_normalize_text():
    assert normalize_text("  A  B  ") == "a b"
