"""The keyword table (Rule Language §2) as data.

Single source of truth for:
  * which event fields, built-in facts and features exist (the evaluator treats
    anything else as *missing*),
  * the human descriptions fed to the LLM rule compiler.
"""
from __future__ import annotations

EVENT_TYPES: dict[str, str] = {
    "LOGIN": "login — the customer tried to log in, on a device, from a place; success says whether it worked",
    "DEVICE_CHANGE": "device change — the customer moved the account from an old device to a new one",
    "SIM_SWAP": "SIM swap — the customer's SIM card was replaced",
    "PASSWORD_RESET": "password reset — by a method such as SMS_OTP or CALL_CENTER",
    "BENEFICIARY_ADD": "beneficiary add — the customer saved a new payee (beneficiary)",
    "TRANSFER": "transfer — money sent from the customer's account to a payee account over a rail",
    "MFS_CASHOUT": "MFS cash-out — cash taken out through a mobile financial services agent",
    "CARD_TXN": "card payment — a payment with the customer's card at a merchant, online or POS",
    "BILL_PAY": "bill payment — a bill paid from the customer's account (electricity, gas, ...)",
    "SALARY_CREDIT": "salary credit — salary paid into the customer's account",
    "REMITTANCE_IN": "incoming remittance — money sent into the customer's account from abroad",
    "ANALYST_VERDICT": "analyst verdict — the analysts' verdict (FRAUD or LEGIT) on an earlier event",
    "RULES_UPDATE": "rules update",
    "SESSION_START": "session start",
    "SESSION_END": "session end",
}

MONEY_OUT_TYPES = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})
MONEY_IN_TYPES = frozenset({"SALARY_CREDIT", "REMITTANCE_IN"})
MONEY_TYPES = MONEY_OUT_TYPES | MONEY_IN_TYPES

# Event fields a rule may read (event.<path>).
EVENT_FIELDS: dict[str, str] = {
    "event.type": "the event type (LOGIN, TRANSFER, ...)",
    "event.amount": "the amount in whole Taka (money events)",
    "event.account_id": "the customer's own account at the bank (money events)",
    "event.customer.id": "the customer",
    "event.customer.segment": "segment: STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY or GENERAL",
    "event.customer.age_band": "age band: 18-25, 26-35, 36-45, 46-59 or 60+",
    "event.customer.account_age_days": "days since the customer's account was opened",
    "event.customer.last_active_days": "days since the customer was last active before tonight",
    "event.customer.avg_monthly_out": "the customer's average monthly outgoing amount in Taka",
    "event.customer.home_geo": "the customer's usual city or district",
    "event.geo": "where this event was made (transfer, MFS cash-out, login)",
    "event.device_id": "the device used (transfer, login, password reset)",
    "event.rail": "the transfer rail: NPSB, BEFTN, RTGS or INTERNAL",
    "event.memo": "free text the customer wrote on a transfer or MFS cash-out; may be absent or null",
    "event.counterparty.account_id": "the payee's account (transfer)",
    "event.counterparty.bank": "the payee's bank (transfer)",
    "event.counterparty.name": "the payee's name (transfer)",
    "event.counterparty.first_seen": "the date this customer first paid this payee, or null if never (transfer)",
    "event.agent_id": "the MFS agent who paid the cash out",
    "event.card_id": "the card used (card payment)",
    "event.merchant.id": "the merchant (card payment)",
    "event.merchant.category": "what the merchant sells, e.g. GROCERY (card payment)",
    "event.merchant.country": "the merchant's country, e.g. BD (card payment)",
    "event.entry_mode": "how the card was used: ONLINE or POS",
    "event.biller_category": "what kind of bill, e.g. ELECTRICITY (bill payment)",
    "event.source": "who paid the salary (salary credit)",
    "event.source_country": "where the remittance came from (incoming remittance)",
    "event.success": "whether the login worked (login), boolean",
    "event.old_device_id": "the device before the change (device change)",
    "event.new_device_id": "the device after the change (device change)",
    "event.method": "how the password was reset, e.g. SMS_OTP or CALL_CENTER (password reset)",
    "event.beneficiary.account_id": "the account saved as a payee (beneficiary add)",
    "event.beneficiary.bank": "the saved payee's bank (beneficiary add)",
    "event.beneficiary.name": "the saved payee's name (beneficiary add)",
    "event.ref_seq": "the seq of the earlier event the verdict is about (analyst verdict)",
    "event.verdict": "FRAUD or LEGIT (analyst verdict)",
}

BUILTIN_FACTS: dict[str, str] = {
    "account.balance": "integer. What the customer could still spend from account_id just before this event (available balance). Money-out events only.",
    "txn.hour": "integer 0-23. The hour a clock in Dhaka showed when the event happened. Money-out events only.",
    "txn.geo_is_home": "boolean. Whether geo is exactly customer.home_geo (the event was made in the customer's home city). Money-out events that carry a geo.",
    "txn.amount_pct_of_monthly_avg": "integer. floor(amount x 100 / max(1, avg_monthly_out)) — the amount as a percentage of the customer's average monthly outgoing amount. Money-out events only.",
    "counterparty.is_new": "boolean. Whether this is a transfer to a payee this customer has never paid before (first_seen is null). Transfers only.",
    "counterparty.first_seen_days": "integer. How many days ago (Dhaka calendar) the customer first paid this payee. Missing if never paid. Transfers only.",
    "counterparty.confirmed_fraud": "boolean. Whether the bank's analysts have confirmed this payee as a fraudster (a FRAUD verdict on an earlier transfer to it). Transfers only.",
    "counterparty.mins_since_beneficiary_add": "integer. Full minutes since this customer last added this payee as a beneficiary. Missing if never. Transfers only.",
}

OUT4 = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")
OUT4_WORDS = "outgoing payments (transfers, MFS cash-outs, card payments or bill payments)"

# ---------------------------------------------------------------------------
# Feature specifications.  Each entry fully describes how a feature is computed
# from the night's history (Rule Language §1.6 + §2 "Features").
#   kind:   count | distinct | sum | max | last | mins_since
#   types:  event types that count
#   key:    dotted path shared with the current event
#   window: minutes (None for "latest earlier" kinds)
#   inc:    the current event also counts if it qualifies
#   field:  value read (distinct/sum/max/last)
#   filt:   extra filter (path, op, value)
# ---------------------------------------------------------------------------
FEATURE_SPECS: dict[str, dict] = {}


def _f(name: str, desc: str, **spec) -> None:
    spec.setdefault("inc", False)
    spec.setdefault("filt", None)
    spec.setdefault("field", None)
    spec.setdefault("window", None)
    spec["desc"] = desc
    FEATURE_SPECS[name] = spec


_f("f.agents_90m", "Number of different MFS agents (agent_id) among the MFS cash-outs of the same account in the 90 minutes before this event; the current event also counts if it qualifies. 0 if none.",
   kind="distinct", types=("MFS_CASHOUT",), key="account_id", window=90, inc=True, field="agent_id")
_f("f.bills_20m", "Number of earlier bill payments of the same account in the 20 minutes before this event. Current not counted. 0 if none.",
   kind="count", types=("BILL_PAY",), key="account_id", window=20)
_f("f.card_30m", "Number of earlier card payments of the same card (card_id) in the 30 minutes before this event. Current not counted. 0 if none.",
   kind="count", types=("CARD_TXN",), key="card_id", window=30)
_f("f.card_cnt_5m", "Number of earlier card payments of the same card in the 5 minutes before this event. Current not counted. 0 if none.",
   kind="count", types=("CARD_TXN",), key="card_id", window=5)
_f("f.card_count_10m", "Number of earlier card payments of the same card in the 10 minutes before this event. Current not counted. 0 if none.",
   kind="count", types=("CARD_TXN",), key="card_id", window=10)
_f("f.card_max_120m", "Largest amount among the card payments of the same card in the 120 minutes before this event; the current event also counts. Missing if none.",
   kind="max", types=("CARD_TXN",), key="card_id", window=120, inc=True, field="amount")
_f("f.card_max_30m", "Largest amount among the earlier card payments of the same card in the 30 minutes before this event. Current not counted. Missing if none.",
   kind="max", types=("CARD_TXN",), key="card_id", window=30, field="amount")
_f("f.card_txn_15m", "Number of earlier card payments of the same card in the 15 minutes before this event. Current not counted. 0 if none.",
   kind="count", types=("CARD_TXN",), key="card_id", window=15)
_f("f.cash_count_60m", "Number of earlier MFS cash-outs of the same CUSTOMER (customer.id) in the 60 minutes before this event. Current not counted. 0 if none.",
   kind="count", types=("MFS_CASHOUT",), key="customer.id", window=60)
_f("f.cash_max_45m", "Largest amount among the earlier MFS cash-outs of the same account in the 45 minutes before this event. Current not counted. Missing if none.",
   kind="max", types=("MFS_CASHOUT",), key="account_id", window=45, field="amount")
_f("f.cashouts_10m", "Number of earlier MFS cash-outs of the same ACCOUNT in the 10 minutes before this event. Current not counted. 0 if none.",
   kind="count", types=("MFS_CASHOUT",), key="account_id", window=10)
_f("f.cp_senders_30m", "Number of different sending accounts (account_id) among the transfers to the same payee account (counterparty.account_id) in the 30 minutes before this event; the current event also counts. 0 if none.",
   kind="distinct", types=("TRANSFER",), key="counterparty.account_id", window=30, inc=True, field="account_id")
_f("f.cust_amt_60m", "Sum of amount over the earlier transfers or logins of the same customer in the 60 minutes before this event (logins have no amount and are skipped). Current not counted. 0 if none.",
   kind="sum", types=("TRANSFER", "LOGIN"), key="customer.id", window=60, field="amount")
_f("f.dev_big_60m", "Number of earlier transfers or MFS cash-outs of the same device (device_id) whose amount is at least 10000, in the 60 minutes before this event. Current not counted. 0 if none.",
   kind="count", types=("TRANSFER", "MFS_CASHOUT"), key="device_id", window=60, filt=("amount", "gte", 10000))
_f("f.dev_fail_30m", "Number of earlier failed logins (success false) of the same device in the 30 minutes before this event. Current not counted. 0 if none.",
   kind="count", types=("LOGIN",), key="device_id", window=30, filt=("success", "eq", False))
_f("f.dev_people_60m", "Number of different customers (customer.id) among the earlier logins or transfers of the same device in the 60 minutes before this event. Current not counted. 0 if none.",
   kind="distinct", types=("LOGIN", "TRANSFER"), key="device_id", window=60, field="customer.id")
_f("f.devices_60m", "Number of different devices (device_id) among the earlier logins of the same customer in the 60 minutes before this event. Current not counted. 0 if none.",
   kind="distinct", types=("LOGIN",), key="customer.id", window=60, field="device_id")
_f("f.failed_25m", "Number of earlier failed logins of the same customer in the 25 minutes before this event. Current not counted. 0 if none.",
   kind="count", types=("LOGIN",), key="customer.id", window=25, filt=("success", "eq", False))
for _n in (20, 30, 45, 60):
    _f(f"f.failed_logins_{_n}m", f"Number of earlier failed logins of the same customer in the {_n} minutes before this event. Current not counted. 0 if none.",
       kind="count", types=("LOGIN",), key="customer.id", window=_n, filt=("success", "eq", False))
_f("f.last_memo", "The memo of the latest earlier TRANSFER of the same account. Missing if none or if that transfer has no memo.",
   kind="last", types=("TRANSFER",), key="account_id", field="memo")
_f("f.last_out_memo", "The memo of the latest earlier transfer or MFS cash-out of the same account. Missing if none or if that event has no memo.",
   kind="last", types=("TRANSFER", "MFS_CASHOUT"), key="account_id", field="memo")
_f("f.last_reset_method", "The method of the latest earlier password reset of the same customer. Missing if none.",
   kind="last", types=("PASSWORD_RESET",), key="customer.id", field="method")
_f("f.mins_since_device_change", "Whole minutes since the latest earlier device change of the same customer. Missing if none.",
   kind="mins_since", types=("DEVICE_CHANGE",), key="customer.id")
_f("f.mins_since_fail", "Whole minutes since the latest earlier FAILED login of the same customer. Missing if none.",
   kind="mins_since", types=("LOGIN",), key="customer.id", filt=("success", "eq", False))
_f("f.mins_since_login", "Whole minutes since the latest earlier SUCCESSFUL login of the same customer. Missing if none.",
   kind="mins_since", types=("LOGIN",), key="customer.id", filt=("success", "eq", True))
_f("f.mins_since_out", f"Whole minutes since the latest earlier outgoing payment (transfer, MFS cash-out, card payment or bill payment) of the same account. Missing if none.",
   kind="mins_since", types=OUT4, key="account_id")
_f("f.mins_since_reset", "Whole minutes since the latest earlier password reset of the same customer. Missing if none.",
   kind="mins_since", types=("PASSWORD_RESET",), key="customer.id")
_f("f.mins_since_sim_swap", "Whole minutes since the latest earlier SIM swap of the same customer (\"SIM swapped N minutes ago\"). Missing if none.",
   kind="mins_since", types=("SIM_SWAP",), key="customer.id")
_f("f.new_device", "The new_device_id of the latest earlier device change of the same customer. Missing if none.",
   kind="last", types=("DEVICE_CHANGE",), key="customer.id", field="new_device_id")
_f("f.out_cnt_60m", f"Number of earlier {OUT4_WORDS} of the same account in the 60 minutes before this event. Current not counted. 0 if none.",
   kind="count", types=OUT4, key="account_id", window=60)
for _n in (10, 15, 20, 25, 30):
    _f(f"f.out_count_{_n}m", f"Number of earlier {OUT4_WORDS} of the same account in the {_n} minutes before this event. Current not counted. 0 if none.",
       kind="count", types=OUT4, key="account_id", window=_n)
_f("f.out_new_sum_90m", "Sum of amount over the earlier transfers of the same account to NEW payees (counterparty.first_seen missing or null) in the 90 minutes before this event. Current not counted. 0 if none.",
   kind="sum", types=("TRANSFER",), key="account_id", window=90, field="amount", filt=("counterparty.first_seen", "is_missing", None))
_f("f.out_sum_30m_inc", f"Sum of amount over the {OUT4_WORDS} of the same account in the 30 minutes before this event, INCLUDING the current event. 0 if none.",
   kind="sum", types=OUT4, key="account_id", window=30, inc=True, field="amount")
for _n in (15, 30, 60, 90):
    _f(f"f.out_sum_{_n}m", f"Sum of amount over the earlier {OUT4_WORDS} of the same account in the {_n} minutes before this event. Current not counted. 0 if none.",
       kind="sum", types=OUT4, key="account_id", window=_n, field="amount")
_f("f.payers_60m", "Number of different sending accounts among the EARLIER transfers to the same payee account in the 60 minutes before this event. Current NOT counted. 0 if none.",
   kind="distinct", types=("TRANSFER",), key="counterparty.account_id", window=60, field="account_id")
_f("f.senders_15m", "Number of different sending accounts among the transfers to the same payee account in the 15 minutes before this event; the current event also counts. 0 if none.",
   kind="distinct", types=("TRANSFER",), key="counterparty.account_id", window=15, inc=True, field="account_id")
_f("f.senders_to_cp_60m", "Number of different sending accounts among the transfers to the same payee account in the 60 minutes before this event; the current event also counts. 0 if none.",
   kind="distinct", types=("TRANSFER",), key="counterparty.account_id", window=60, inc=True, field="account_id")
_f("f.small_card_10m", "Number of earlier card payments of the same card whose amount is at most 100, in the 10 minutes before this event. Current not counted. 0 if none.",
   kind="count", types=("CARD_TXN",), key="card_id", window=10, filt=("amount", "lte", 100))
_f("f.tr_max_60m", "Largest amount among the earlier TRANSFERS of the same account in the 60 minutes before this event. Current not counted. Missing if none.",
   kind="max", types=("TRANSFER",), key="account_id", window=60, field="amount")

FEATURES = frozenset(FEATURE_SPECS)
GRADED_FACTS = frozenset(BUILTIN_FACTS) | FEATURES  # echoed in "facts"
KNOWN_FACTS = GRADED_FACTS | frozenset(EVENT_FIELDS)

DECISIONS = ("APPROVE", "HOLD", "DECLINE")
REASONS = ("ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING", "DORMANT_REACTIVATION", "NONE")
OPERATORS = ("eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing")
