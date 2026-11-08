import pytest

from hostbox.api import files


def test_a_guest_cannot_send_a_time_that_breaks_the_answer():
    assert files.moment(10**18) == "9999-12-31T23:59:59Z"
    assert files.moment(-5) == "1970-01-01T00:00:00Z"


def test_a_guest_cannot_break_the_listing():
    good = b"f 644 1 1800000000.5 name\nwith\xff\0"
    junk = b"not a record\0x 7 9\0" + b"d 755 0 5 aaaaa\0" + b"f 644 1 5 cut sho"
    shown = files.entries("/d", good + junk)
    assert [entry["path"] for entry in shown] == ["/d/aaaaa", "/d/name\nwith�"]
    assert [entry["type"] for entry in shown] == ["dir", "file"]
    assert code_of(lambda: files.facts(b"$(reboot)", "/d")) == "host_unavailable"


def code_of(call):
    with pytest.raises(files.ApiError) as caught:
        call()
    return caught.value.code
