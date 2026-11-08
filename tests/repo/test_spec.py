import pytest
from repo_docs import ROOT

API = "docs/spec/api.md"
SECURITY = "docs/spec/security.md"
BOTH_PAGES = (
    "A pairing code is not a credential at `POST /mcp`.",
    "Every call at `POST /mcp` that passes the token check is logged with the "
    "token's id and the request id, whatever its answer.",
    "An `all` token must have an expiry.",
)
ONE_PAGE = {
    API: (
        "`expiresInDays` is 1 to 365, or `null` for no expiry on `own` and `machine`.",
        "`null` with `all` is `400 bad_request`.",
    ),
    SECURITY: ("The line never holds the token's value.",),
}
TOKENS = "tests/api/test_agent_tokens.py"
CLI = "tests/cli/test_tokens.py"
LIMITS = "tests/api/test_limits.py"
REMOTE = "tests/mcp/test_remote.py"
NAMED = {
    SECURITY: (
        f"{TOKENS}::test_every_route_has_the_scope_rule_the_spec_gives_it",
        f"{TOKENS}::test_an_own_token_cannot_tell_another_machine_exists",
        f"{TOKENS}::test_a_revoked_token_is_refused_on_the_very_next_request",
        f"{TOKENS}::test_an_expired_token_is_refused",
        f"{TOKENS}::test_a_route_with_no_tool_is_refused_even_at_scope_all",
        f"{TOKENS}::test_an_all_token_must_have_an_expiry",
        f"{TOKENS}::test_a_machine_token_cannot_change_egress_or_secrets",
        "tests/mcp/test_scoped.py::test_the_scoped_update_takes_no_egress_or_secrets",
        f"{CLI}::test_create_prints_the_value_once",
        f"{CLI}::test_ls_never_shows_the_value",
        f"{CLI}::test_rotate_owner_leaves_agent_tokens_working",
        f"{CLI}::test_connect_saves_no_owner_token",
        "tests/api/test_pair.py::test_pairing_answers_an_agent_token",
        f"{LIMITS}::test_a_token_past_600_requests_a_minute_is_refused",
        f"{LIMITS}::test_a_ninth_call_in_flight_is_refused",
        f"{LIMITS}::test_failed_checks_are_counted_per_address",
        f"{LIMITS}::test_a_good_token_is_never_refused_by_the_failure_count",
    ),
    API: (
        f"{REMOTE}::test_an_owner_token_is_refused",
        f"{REMOTE}::test_no_token_is_asked_for_one",
        f"{REMOTE}::test_a_pairing_code_is_not_a_credential",
        f"{REMOTE}::test_a_cross_origin_request_is_refused",
        f"{REMOTE}::test_a_wrong_host_is_refused",
        f"{REMOTE}::test_the_token_is_checked_before_the_body_is_read",
        f"{REMOTE}::test_a_body_over_2_mib_is_refused",
        f"{REMOTE}::test_get_and_delete_are_405",
        f"{REMOTE}::test_it_offers_the_same_tools_as_stdio",
        f"{REMOTE}::test_a_token_sees_only_the_tools_it_may_call",
        f"{REMOTE}::test_a_token_reaches_only_its_machine",
        f"{REMOTE}::test_calls_are_rate_limited_per_token",
        f"{REMOTE}::test_every_call_is_logged_with_the_token_id",
        f"{REMOTE}::test_a_plain_http_client_creates_execs_and_deletes",
    ),
}


def unsaid(text, sentences):
    return [sentence for sentence in sentences if sentence not in text]


def unnamed(text, tests):
    return [test for test in tests if f"`{test}`" not in text]


@pytest.mark.parametrize("page", [API, SECURITY])
def test_remote_mcp_rules_are_in_the_spec(page):
    text = (ROOT / page).read_text()
    assert unsaid(text, BOTH_PAGES + ONE_PAGE[page]) == []


@pytest.mark.parametrize("page", [API, SECURITY])
def test_the_spec_names_the_tests_the_rules_must_pass(page):
    assert unnamed((ROOT / page).read_text(), NAMED[page]) == []


def test_a_dropped_rule_and_a_dropped_test_are_found():
    assert unsaid("An `all` token may run forever.", BOTH_PAGES[2:]) == list(
        BOTH_PAGES[2:]
    )
    assert unnamed("test_an_owner_token_is_refused", NAMED[API][:1]) == [NAMED[API][0]]
