def test_a_guests_words_hide_a_short_value_in_a_header_and_a_code_in_other_letters():
    """A short stored value echoed inside a header's format, and a pairing code
    written with a letter Unicode's upper() folds to ASCII, which redeems."""
    from hostbox.api.pair import digest
    from hostbox.engine.reasons import guest_said

    live = digest("S1234567")
    said = guest_said("header=Xabc123Y code=ſ1234567 ok".encode(), ["abc123"],
                      lambda typed: digest(typed) == live)  # fmt: skip
    assert "abc123" not in said and "ſ" not in said, said
    assert digest("?1234567") != live and said.startswith("'header=X[redacted]Y")
