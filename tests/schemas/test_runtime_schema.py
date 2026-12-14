import math

import pytest
from pydantic import ValidationError

from app.schemas.runtime import AuthoredThesisReview


def review(**prices: float | None) -> dict[str, object]:
    return {
        "episode_id": "live:acct:NVDA:2026-06-01",
        "ticker": "NVDA",
        "state": "intact",
        **prices,
    }


@pytest.mark.parametrize(
    ("prices", "message"),
    [
        ({"realization_price_low": 200.0}, "recorded together"),
        (
            {"realization_price_low": 260.0, "realization_price_high": 240.0},
            "cannot exceed",
        ),
        (
            {
                "realization_price_low": 240.0,
                "realization_price_high": 260.0,
                "invalidation_price": 240.0,
            },
            "must sit below",
        ),
        ({"invalidation_price": math.inf}, "finite"),
        ({"realization_price_low": math.nan, "realization_price_high": 260.0}, "finite"),
    ],
)
def test_an_authored_review_with_a_malformed_range_fails_before_submission(
    prices: dict[str, float], message: str
) -> None:
    data = review(**prices)

    with pytest.raises(ValidationError, match=message):
        AuthoredThesisReview.model_validate(data)


def test_an_authored_review_with_an_ordered_range_is_accepted() -> None:
    data = review(
        realization_price_low=240.0, realization_price_high=260.0, invalidation_price=180.0
    )

    authored = AuthoredThesisReview.model_validate(data)

    assert authored.invalidation_price == 180.0
