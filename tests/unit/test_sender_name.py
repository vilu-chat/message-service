import pytest

from app.services.message_service import sender_name_from


@pytest.mark.parametrize(
    "claims, expected",
    [
        ({"name": "Anna Andersson", "preferred_username": "anna"}, "Anna Andersson"),
        ({"name": "  Anna  ", "preferred_username": "anna"}, "Anna"),
        ({"name": "A" * 100}, "A" * 64),
        ({"preferred_username": "anna"}, "anna"),  # no name claim
        ({"name": "", "preferred_username": "anna"}, "anna"),
        ({"name": "   ", "preferred_username": "anna"}, "anna"),
        ({"name": 42, "preferred_username": "anna"}, "anna"),  # not a string
        ({"name": None, "preferred_username": None}, None),
        ({}, None),
    ],
)
def test_sender_name_from_claims(claims, expected):
    assert sender_name_from(claims) == expected
