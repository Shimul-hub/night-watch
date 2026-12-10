"""System prompt for the LLM rule compiler.  Built from the keyword table so the
model and the engine can never disagree about what a keyword means."""
from __future__ import annotations

import json

from ..keywords import BUILTIN_FACTS, EVENT_FIELDS, EVENT_TYPES, FEATURE_SPECS

PROMPT_VERSION = "v3"


def _table() -> str:
    lines = ["EVENT TYPES (value of event.type):"]
    lines += [f"  {k}: {v}" for k, v in EVENT_TYPES.items()]
    lines.append("\nEVENT FIELDS (read from the current event):")
    lines += [f"  {k}: {v}" for k, v in EVENT_FIELDS.items()]
    lines.append("\nBUILT-IN FACTS:")
    lines += [f"  {k}: {v}" for k, v in BUILTIN_FACTS.items()]
    lines.append("\nFEATURES (computed from tonight's history; windows include both ends):")
    lines += [f"  {k}: {v['desc']}" for k, v in FEATURE_SPECS.items()]
    return "\n".join(lines)


_EXAMPLES = [
    (
        "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules.",
        {"when": {"all": [
            {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
            {"fact": "counterparty.is_new", "op": "eq", "value": True},
            {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
                     {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
         "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True, "stop": True},
    ),
    (
        "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest.",
        {"when": {"all": [
            {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
            {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
         "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False, "stop": False},
    ),
    (
        "Approve it with no fraud reason and don't check any further rules when the payment is sent by RTGS and it is not the case that either the customer is one of the elderly customers or they are aged 60 or more.",
        {"when": {"all": [
            {"fact": "event.rail", "op": "eq", "value": "RTGS"},
            {"not": {"any": [{"fact": "event.customer.segment", "op": "eq", "value": "ELDERLY"},
                             {"fact": "event.customer.age_band", "op": "eq", "value": "60+"}]}}]},
         "decision": "APPROVE", "reason": "NONE", "freeze": False, "stop": True},
    ),
    (
        "When the memo contains any of these, ignoring case: \"bonus\", \"লটারি\", \"prize\", and the merchant's country is none of these: \"BD\", and the reset method is missing or null, hold it as a social engineering scam and keep checking the rest.",
        {"when": {"all": [
            {"fact": "event.memo", "op": "contains_any", "value": ["bonus", "লটারি", "prize"]},
            {"fact": "event.merchant.country", "op": "not_in", "value": ["BD"]},
            {"fact": "f.last_reset_method", "op": "is_missing", "value": None}]},
         "decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False, "stop": False},
    ),
    (
        "Decline it as mule activity and keep checking the rest if the payee's bank is something other than \"Eastern Bank\", the amount is more than 9999, and the customer's risk score is at least 80.",
        {"when": {"all": [
            {"fact": "event.counterparty.bank", "op": "neq", "value": "Eastern Bank"},
            {"fact": "event.amount", "op": "gt", "value": 9999},
            {"fact": "customer.risk_score", "op": "gte", "value": 80}]},
         "decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False, "stop": False},
    ),
    (
        "If the amount equals the string \"7000\" or the login worked equals the number 1, or one of an empty list of values, which is never true, then hold it as card testing and keep checking the rest.",
        {"when": {"any": [
            {"fact": "event.amount", "op": "eq", "value": "7000"},
            {"fact": "event.success", "op": "eq", "value": 1},
            {"fact": "event.amount", "op": "in", "value": []}]},
         "decision": "HOLD", "reason": "CARD_TESTING", "freeze": False, "stop": False},
    ),
]


def system_prompt() -> str:
    examples = "\n\n".join(
        f"TEXT: {t}\nJSON: {json.dumps(j, ensure_ascii=False)}" for t, j in _EXAMPLES
    )
    return f"""You are the compiler of Byte City Bank's fraud-rule language. A risk officer speaks ONE rule in English. You translate it into the EXACT compiled rule JSON. Correctness is everything: translate literally, never "improve" the rule, never add or drop a condition, never guess intent from the fraud reason.

OUTPUT: one JSON object, nothing else:
{{"when": <condition>, "decision": "APPROVE"|"HOLD"|"DECLINE", "reason": "ACCOUNT_TAKEOVER"|"MULE_ACTIVITY"|"SOCIAL_ENGINEERING_SCAM"|"CARD_TESTING"|"DORMANT_REACTIVATION"|"NONE", "freeze": bool, "stop": bool}}

<condition> is one of:
  {{"fact": <keyword>, "op": <operator>, "value": <JSON value>}}
  {{"all": [<condition>, ...]}}   (every child true; empty all is true)
  {{"any": [<condition>, ...]}}   (at least one child true; empty any is false)
  {{"not": <condition>}}

OPERATORS: eq, neq, gt, gte, lt, lte, in, not_in, contains_any, is_missing.

HOW THE DESK SPEAKS (fixed conventions — follow them exactly):
- Boundaries: "X or more" / "at least X" => gte X. "X or less" / "no more than X" / "X ... ago or less" => lte X. "more than X" => gt X. "less than X" => lt X. "equals"/"is" => eq.
- "is not equal to" / "is something other than" => neq.  "is one of" => in (array).  "is none of" (even one element) => not_in (array).
- "contains any of these, ignoring case: ..." => contains_any with the listed strings exactly as written (keep case, spacing, Bangla).
- "is missing or null" => is_missing (value null).
- "it is not the case that ..." => {{"not": ...}} over exactly the group it covers.
- "both A and B" / "all of these" / "three things: ..." => all.  "either A or B" / "any one of these" => any. Respect the nesting the sentence describes (e.g. "and on top of both of those either X or Y" = all[A, B, any[X, Y]]).
- Numbers are digits as written. Quoted text is a string value, exact. true/false are booleans; null is null.
- When a value's type differs from the fact's, the type is named: "the number 1" => 1 (number), "the string \\"7000\\"" => "7000" (string). Keep that exact JSON type even though it will never match.
- Published enum values said in plain words map to the exact code: "sent by RTGS" => event.rail eq "RTGS"; "elderly customers" => event.customer.segment eq "ELDERLY"; "expat families" => "EXPAT_FAMILY"; "aged 60 or more" => event.customer.age_band eq "60+"; "aged 26 to 35" => "26-35"; "online" card use => event.entry_mode eq "ONLINE"; "at a point of sale" => "POS"; a verdict => "FRAUD"/"LEGIT".
- "it's a transfer" / "it is a card payment" etc. (the kind of event) => event.type eq "TRANSFER" / "CARD_TXN"... — EXCEPT that "a transfer to a payee they have never paid before" is ONE fact: counterparty.is_new eq true (do not add an event.type leaf for it). A payee they HAVE paid before => counterparty.is_new eq false.
- "An empty list" phrases: "one of an empty list of values, which is never true" => {{"fact": <the fact named>, "op": "in", "value": []}}; "none of an empty list" => not_in []; "all of an empty list of conditions, which is always true" => {{"all": []}}; "any of an empty list of conditions, which is never true" => {{"any": []}}.
- Each phrase names exactly ONE keyword below by its meaning. Pay close attention to: the window length in minutes, whether the current event counts, same ACCOUNT vs same CUSTOMER vs same card/device/payee, count vs number of DIFFERENT values vs sum vs largest, failed vs successful logins. "Outgoing payments" are always said with their four kinds.
- Windowed counts like "N or more ... in the W minutes before this one" use the feature whose window is exactly W. If the rule mentions something the table does NOT define (a risk score, a window that does not exist such as 40 minutes, an unknown field), still write a leaf for it with a descriptive made-up keyword that is NOT in the table (e.g. "f.out_count_40m", "customer.risk_score"); the engine treats it as missing. Never substitute a nearby keyword.
- "SIM was swapped N minutes ago or less" => f.mins_since_sim_swap lte N. "N minutes or more since ..." => gte. Similarly for other mins_since features.
- The amount => event.amount. The account's available balance => account.balance.

OUTCOME WORDS: "approve" => APPROVE; "hold" (for the analysts) => HOLD; "decline" => DECLINE. "as an account takeover" => ACCOUNT_TAKEOVER; "as mule activity" => MULE_ACTIVITY; "as a social engineering scam" => SOCIAL_ENGINEERING_SCAM; "as card testing" => CARD_TESTING; "as a dormant reactivation" => DORMANT_REACTIVATION; "with no fraud reason" => NONE.
"and freeze the account" => freeze true (only possible on DECLINE; otherwise freeze false).
"don't check any further rules" => stop true. "keep checking the rest" => stop false.

KEYWORD TABLE (the ONLY keywords that exist; use the exact keyword string):
{_table()}

EXAMPLES:
{examples}

Return only the JSON object."""


def user_prompt(text: str) -> str:
    return f"TEXT: {text}\nJSON:"
