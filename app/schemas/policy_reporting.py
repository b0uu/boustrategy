from datetime import date
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue


class PolicyModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PortfolioInputs(PolicyModel):
    holdings_count: int = Field(ge=0)
    buy_add_trades_today: int = Field(ge=0)
    # Of those, buys funded by a sale in the same review (a swap). They don't raise exposure, so
    # the ordinary daily limit doesn't count them; the circuit breaker still does.
    swap_buy_trades_today: int = Field(default=0, ge=0)
    # The decision being evaluated is such a swap buy.
    funded_by_same_review_sale: bool = False
    # That sale closes a whole holding, so the buy takes the slot it frees.
    holding_freed_by_same_review_sale: bool = False
    # Market stress: buys need the extraordinary-opportunity escalation, as in RED.
    crisis_mode: bool = False
    sell_trim_trades_today: int = Field(ge=0)
    primary_theme_weights: dict[str, float] = Field(default_factory=dict)
    # None means the caller supplied no short-watchlist facts, not an empty list.
    short_watchlist_tickers: list[str] | None = None
    # Open watchlist tickers mapped to the entry bound of their latest statement. None means the
    # caller supplied no watchlist facts; a None value means that entry carries no upper bound.
    watchlist_entries: dict[str, float | None] | None = None
    # Capacity already spoken for but not yet in the bound snapshot, kept apart from the observed
    # facts above so the snapshot binding still checks those exactly. Other tickers with a
    # same-session buy order still open that the snapshot doesn't hold yet:
    pending_buy_tickers: list[str] = Field(default_factory=list)
    # Of the snapshot's holdings, those an open buy among them is paired to sell outright: each
    # earlier swap's slot is already on its way out.
    pending_freed_holdings: int = Field(default=0, ge=0)
    # The weight those open buys and adds will add, by primary theme:
    pending_primary_theme_weights: dict[str, float] = Field(default_factory=dict)
    # The weight a same-review swap sale frees, by the theme of the holding it sells:
    swap_sold_theme_weights: dict[str, float] = Field(default_factory=dict)
    # Tickers the snapshot holds; None means the caller supplied no holdings list.
    held_tickers: list[str] | None = None


class PolicyInputIdentity(PolicyModel):
    portfolio_snapshot_id: str | None = None
    regime_snapshot_id: str | None = None
    regime_snapshot_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    current_weight: float | None = Field(default=None, ge=0, le=1)


class RecordedRegime(PolicyModel):
    snapshot_date: date
    state: Literal["GREEN", "YELLOW", "RED"]
    raw_state: Literal["GREEN", "YELLOW", "RED"]
    score: int
    computed_at: AwareDatetime
    components: dict[str, JsonValue]


class RuleDefinition(PolicyModel):
    rule_id: str
    name: str
    failure_explanation: str
    threshold: float | int | bool | str | None
    comparator: Literal["eq", "lt", "lte", "gte"]
    unit: Literal["fraction", "count", "boolean", "regime"]
    scope: Literal["decision", "proposal", "portfolio"] = "decision"


class RuleCheck(PolicyModel):
    name: str | None = None
    failure_explanation: str | None = None
    rule_id: str
    version: str
    category: Literal["decision_policy", "posture", "execution_control"] = "decision_policy"
    scope: Literal["decision", "proposal", "portfolio"]
    result: Literal["passed", "failed", "not_applicable", "missing_input"]
    observed: float | int | bool | str | None
    threshold: float | int | bool | str | None
    comparator: Literal["eq", "lt", "lte", "gte"]
    unit: Literal["fraction", "count", "boolean", "regime"]
    headroom: float | None = None


class PolicyEvaluationRecord(PolicyModel):
    decision_id: str
    execution_mode: Literal["PAPER", "LIVE"]
    execution_profile_id: str
    evaluated_at: AwareDatetime
    policy_version: str
    validator_version: str
    validator_schema_sha256: str
    authored_schema_version: str | None = None
    approved: bool
    reasons: list[str]
    checks: list[RuleCheck]
    portfolio: PortfolioInputs | None
    true_regime_state: str | None
    input_identity: PolicyInputIdentity
    regime_snapshot: RecordedRegime | None = None
    portfolio_snapshot: dict[str, JsonValue] | None = None
