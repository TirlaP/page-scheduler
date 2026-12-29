import pytest

from app import meta


USER_TOKEN = "TESTTOKEN-user"
NEXT = "https://example.invalid/accounts"


def _expect_accounts(fake_meta, body, *, after=None, status=200):
    fields = {
        "limit": 100,
        "fields": "id,name,access_token,instagram_business_account{id,username}",
    }
    if after is not None:
        fields["after"] = after
    fake_meta.expect_graph(
        "GET", "me/accounts", USER_TOKEN, fields=fields, body=body, status=status
    )


def test_list_pages_keeps_order_across_three_responses(fake_meta):
    _expect_accounts(fake_meta, {
        "data": [
            {"id": "30", "name": "Zulu", "access_token": "TESTTOKEN-zulu",
             "instagram_business_account": {"id": "31", "username": "zulu"}},
            {"id": "10", "name": "Alpha", "access_token": "TESTTOKEN-alpha"},
        ],
        "paging": {"next": NEXT, "cursors": {"after": "cursor+1="}},
    })
    _expect_accounts(fake_meta, {
        "data": [
            {"id": "21", "name": "Missing"},
            {"id": "22", "name": "Empty", "access_token": ""},
            {"id": "23", "name": "Null", "access_token": None},
        ],
        "paging": {"next": NEXT, "cursors": {"after": "cursor/2="}},
    }, after="cursor+1=")
    _expect_accounts(fake_meta, {
        "data": [
            {"id": "20", "name": "Beta", "access_token": "TESTTOKEN-beta",
             "instagram_business_account": None},
        ],
        "paging": {"cursors": {"after": "unused"}},
    }, after="cursor/2=")

    assert meta.list_pages(USER_TOKEN) == [
        {"page_id": "30", "name": "Zulu", "page_token": "TESTTOKEN-zulu",
         "ig_id": "31", "ig_name": "zulu"},
        {"page_id": "10", "name": "Alpha", "page_token": "TESTTOKEN-alpha",
         "ig_id": None, "ig_name": None},
        {"page_id": "20", "name": "Beta", "page_token": "TESTTOKEN-beta",
         "ig_id": None, "ig_name": None},
    ]


@pytest.mark.parametrize("paging", [
    {},
    {"next": NEXT},
    {"next": NEXT, "cursors": {"after": ""}},
    {"cursors": {"after": "orphan"}},
])
def test_list_pages_stops_without_both_next_and_cursor(fake_meta, paging):
    _expect_accounts(fake_meta, {"data": [], "paging": paging})
    assert meta.list_pages(USER_TOKEN) == []


def test_list_pages_raises_instead_of_returning_partial_results(fake_meta):
    _expect_accounts(fake_meta, {
        "data": [{"id": "1", "name": "One", "access_token": "TESTTOKEN-one"}],
        "paging": {"next": NEXT, "cursors": {"after": "second"}},
    })
    _expect_accounts(
        fake_meta, {"error": {"message": "Token expired", "code": 190}},
        after="second", status=400,
    )

    with pytest.raises(meta.MetaError, match="Token expired"):
        meta.list_pages(USER_TOKEN)
