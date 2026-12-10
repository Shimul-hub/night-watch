"""Compact system prompt for the LLM rule compiler (~2.5k tokens, so it fits
free-tier provider quotas).  Feature names come from the keyword table so the
model and the engine can never disagree about what exists."""
from __future__ import annotations

import json

from ..keywords import EVENT_FIELDS

PROMPT_VERSION = "v7"

_FEATURES = """FEATURES (tonight's history; "earlier" = before this event; window W = events in the W minutes before this event, both ends included; "same X" = shares X with this event). Count = how many; distinct = number of different values; sum/max over amount.
OUT4 = transfers, MFS cash-outs, card payments, bill payments ("outgoing payments", always said with these four kinds).
f.out_count_10m f.out_count_15m f.out_count_20m f.out_count_25m f.out_count_30m   count earlier OUT4, same account, W=10/15/20/25/30
f.out_cnt_60m                  count earlier OUT4, same account, W=60
f.out_sum_15m f.out_sum_30m f.out_sum_60m f.out_sum_90m   sum amount earlier OUT4, same account, W=15/30/60/90
f.out_sum_30m_inc              sum amount OUT4, same account, W=30, INCLUDING this event
f.out_new_sum_90m              sum amount earlier transfers to NEW payees (first_seen null), same account, W=90
f.tr_max_60m                   largest amount earlier transfers, same account, W=60 (missing if none)
f.mins_since_out               minutes since latest earlier OUT4, same account
f.bills_20m                    count earlier bill payments, same account, W=20
f.cashouts_10m                 count earlier MFS cash-outs, same ACCOUNT, W=10
f.cash_count_60m               count earlier MFS cash-outs, same CUSTOMER, W=60
f.cash_max_45m                 largest amount earlier MFS cash-outs, same account, W=45
f.agents_90m                   distinct agents among MFS cash-outs, same account, W=90, this event counts too
f.card_cnt_5m / f.card_count_10m / f.card_txn_15m / f.card_30m   count earlier card payments, same CARD, W=5/10/15/30
f.small_card_10m               count earlier card payments of 100 or less, same card, W=10
f.card_max_30m                 largest amount earlier card payments, same card, W=30
f.card_max_120m                largest amount card payments, same card, W=120, this event counts too
Distinct sending accounts among transfers to the same PAYEE account:
  f.senders_15m (W=15), f.cp_senders_30m (W=30), f.senders_to_cp_60m (W=60): this transfer IS counted too ("counting this one", "this transfer included")
  f.payers_60m (W=60): only EARLIER transfers, this transfer NOT counted ("not counting this one", "before this one")
f.cust_amt_60m                 sum amount earlier transfers (and logins), same customer, W=60
f.dev_big_60m                  count earlier transfers/MFS cash-outs of 10000 or more, same DEVICE, W=60
f.dev_fail_30m                 count earlier failed logins, same device, W=30
f.dev_people_60m               distinct customers among earlier logins/transfers, same device, W=60
f.devices_60m                  distinct devices among earlier logins, same customer, W=60
f.failed_25m                   count earlier FAILED logins, same customer, W=25
f.failed_logins_20m f.failed_logins_30m f.failed_logins_45m f.failed_logins_60m   count earlier FAILED logins, same customer, W=20/30/45/60
f.mins_since_fail / f.mins_since_login   minutes since latest earlier failed / successful login, same customer
f.mins_since_sim_swap / f.mins_since_reset / f.mins_since_device_change   minutes since latest SIM swap / password reset / device change, same customer
f.last_memo                    memo of latest earlier transfer, same account
f.last_out_memo                memo of latest earlier transfer OR MFS cash-out, same account (only when cash-outs are named too; "latest earlier transfer memo" = f.last_memo)
f.last_reset_method            method of latest earlier password reset, same customer
f.new_device                   new device id of latest earlier device change, same customer
BUILT-IN FACTS
account.balance                available balance just before this event
txn.hour                       Dhaka clock hour 0-23 of this event
txn.geo_is_home                boolean: event geo equals customer's home geo
txn.amount_pct_of_monthly_avg  amount as % of customer's average monthly outgoing (integer)
counterparty.is_new            boolean: payee never paid before ("a payee they have never paid before")
counterparty.first_seen_days   days since the customer first paid this payee
counterparty.confirmed_fraud   boolean: analysts confirmed this payee as a fraudster
counterparty.mins_since_beneficiary_add  minutes since the customer added this payee as a beneficiary"""


def _event_fields() -> str:
    return "EVENT FIELDS: " + ", ".join(EVENT_FIELDS) + \
        ".\n  enums: event.type in LOGIN, DEVICE_CHANGE, SIM_SWAP, PASSWORD_RESET, BENEFICIARY_ADD, TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY, SALARY_CREDIT, REMITTANCE_IN, ANALYST_VERDICT; rail NPSB|BEFTN|RTGS|INTERNAL; segment STUDENT|SALARIED|BUSINESS|ELDERLY|EXPAT_FAMILY|GENERAL; age_band 18-25|26-35|36-45|46-59|60+; entry_mode ONLINE|POS; verdict FRAUD|LEGIT."


_EX_TEXT = ("Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap "
            "was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at "
            "least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill "
            "payment) in the 10 minutes before this one. Once that matches, don't check any further rules.")
_EX_JSON = {"when": {"all": [
    {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
    {"fact": "counterparty.is_new", "op": "eq", "value": True},
    {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
             {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
    "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True, "stop": True}


def system_prompt() -> str:
    return f"""You compile Byte City Bank's spoken fraud rules into exact JSON. Translate literally: never add, drop or "improve" a condition; never infer from the fraud reason.

RULE JSON: {{"when": C, "decision": "APPROVE"|"HOLD"|"DECLINE", "reason": "ACCOUNT_TAKEOVER"|"MULE_ACTIVITY"|"SOCIAL_ENGINEERING_SCAM"|"CARD_TESTING"|"DORMANT_REACTIVATION"|"NONE", "freeze": bool, "stop": bool}}
C = {{"fact": K, "op": OP, "value": V}} | {{"all": [C,...]}} | {{"any": [C,...]}} | {{"not": C}}
OP: eq neq gt gte lt lte in not_in contains_any is_missing

CONVENTIONS
- "X or more"/"at least X" gte; "X or less"/"no more than X"/"N minutes ago or less" lte; "more than X" gt; "less than X" lt; "equals"/"is" eq.
- "is not equal to"/"is something other than" neq. "is one of" in [..]. "is none of" not_in [..] (even 1 element). "contains any of these, ignoring case: ..." contains_any with the strings exactly as written. "is missing or null" is_missing (value null).
- "it is not the case that ..." = not over exactly that group. "both/all of these/N things" = all. "either/any one of these" = any. Keep the nesting ("and on top of both of those either X or Y" = all[A,B,any[X,Y]]).
- Quoted text = exact string. Digits as written. true/false/null literal. A named type mismatch keeps its type: "the number 1" -> 1, "the string \\"7000\\"" -> "7000".
- Plain-word enums -> exact code: "sent by RTGS" event.rail eq "RTGS"; "elderly customers" segment "ELDERLY"; "aged 60 or more" age_band eq "60+"; "online" entry_mode "ONLINE".
- event.type: add it ONLY when the text makes this event's kind a condition ("it is an MFS cash-out", "when this is a card payment", "hold MFS cash-outs of 20000 or more"). Words that only describe history or another fact never add it: "the MFS cash-outs of this account went through 3 agents", "the transfer is sent by RTGS", "the amount of this transfer", "before this transfer". "a transfer to a payee they have never paid before" is ONLY counterparty.is_new eq true.
- "their latest/last password reset, SIM swap, login, device change, memo" = the f.* history keyword (f.last_reset_method, f.mins_since_sim_swap, f.last_memo, ...), never an event.* field of this event.
- "less than N minutes before/ago" lt; "N minutes ago or less"/"within N minutes" lte.
- Empty lists: "one of an empty list of values" -> in []; "none of an empty list" -> not_in []; "all of an empty list of conditions" -> {{"all": []}}; "any of an empty list" -> {{"any": []}}.
- Pick the keyword whose window, key (same account vs customer vs card/device/payee), kind (count/distinct/sum/largest/minutes since), and current-event inclusion match exactly. If the rule names something NOT defined (other window, risk score, unknown field), use an invented key such as "f.out_count_40m" or "customer.risk_score" (it reads as missing). Never substitute a nearby keyword.
- The amount = event.amount. Never output facts not stated.
OUTCOME: approve/hold/decline; "as an account takeover"/"as mule activity"/"as a social engineering scam"/"as card testing"/"as a dormant reactivation"/"with no fraud reason"=NONE. freeze true ONLY when the text says "freeze the account" (and only with DECLINE); otherwise freeze false. "don't check any further rules" stop true; "keep checking the rest" stop false.

{_event_fields()}
{_FEATURES}

EXAMPLE
TEXT: {_EX_TEXT}
JSON: {json.dumps(_EX_JSON)}"""


def user_prompt(text: str) -> str:
    return f"Compile this rule. Reply with the JSON object only.\nTEXT: {text}"


def batch_prompt(texts: dict[str, str]) -> str:
    lines = "\n".join(f"[{rid}] {t}" for rid, t in texts.items())
    ids = ", ".join(f'"{rid}"' for rid in texts)
    return ("Compile EACH rule independently. Reply with ONE JSON object whose keys are exactly the rule ids "
            f"({ids}) and whose values are the rule JSON objects, e.g. {{\"R-1\": {{\"when\": ..., \"decision\": ...}}}}. "
            "No other keys, no wrapper.\n" + lines)
