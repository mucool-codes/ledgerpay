import re

from libs.common.ids import new_id, new_ulid

CROCKFORD = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")


def test_ulid_shape() -> None:
    assert CROCKFORD.match(new_ulid())


def test_ids_sort_by_creation_time_even_within_one_millisecond() -> None:
    ids = [new_ulid(now_ms=1_700_000_000_000) for _ in range(500)]
    assert ids == sorted(ids)
    assert len(set(ids)) == 500


def test_later_millisecond_sorts_later() -> None:
    a = new_ulid(now_ms=1_800_000_000_000)
    b = new_ulid(now_ms=1_800_000_000_001)
    assert a < b


def test_prefixes() -> None:
    assert new_id("payment").startswith("pay_")
    assert new_id("merchant").startswith("mer_")
    assert new_id("refund").startswith("ref_")
