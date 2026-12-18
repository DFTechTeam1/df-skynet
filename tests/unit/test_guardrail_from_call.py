from decimal import Decimal
from services.mysql.model.df_engine_guardrail_validations import DfEngineGuardrailValidations as G

ok = G.from_call(
    {"m": 1},
    {"usage": {"total_tokens": 10, "completion_tokens": 6, "cost": 0.5, "prompt_tokens_details": {"cached_tokens": 4}}},
    created_by=1,
)
assert (ok.total_tokens, ok.cached_tokens, ok.cost, ok.message) == (10, 4, Decimal("0.5"), "Success")

bad = G.from_call({}, {"error": {"message": "rate limited"}}, status_code=429, created_by=1)
assert (bad.total_tokens, bad.cost, bad.message, bad.status_code) == (0, Decimal("0"), "rate limited", 429)

assert G.from_call(None, None, status_code=500, created_by=1).message == "Failed"
assert G.from_call({}, {"usage": None}, created_by=1).total_tokens == 0
assert ok.completion_tokens == 6 and bad.completion_tokens == 0
