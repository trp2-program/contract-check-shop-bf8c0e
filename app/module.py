import re

from runtime.contract import Action, Approval, Decision
from runtime.helpers import usd
from runtime.world import WorldError

CHANNEL = "contract-check-shop"
RETURN_FEE = 500  # flat return fee, per Example C


# ---------------------------------------------------------------------------
# text
# ---------------------------------------------------------------------------
def customer_text(event, read):
    if event["kind"] != "ticket.created":
        return None
    try:
        ticket = read("helpdesk_get_ticket", ticket_id=event["payload"]["ticket_id"])
    except WorldError:
        return None
    return ticket.get("text")


# ---------------------------------------------------------------------------
# fetch
# ---------------------------------------------------------------------------
def fetch(event, reading, read):
    ticket_id = event["payload"]["ticket_id"]
    try:
        ticket = read("helpdesk_get_ticket", ticket_id=ticket_id)
    except WorldError:
        return {"ticket": None, "payments": None}
    order_id = ticket["ticket"]["order_id"]
    payments = None
    try:
        payments = read("payments_get", order_id=order_id)
    except WorldError:
        payments = None
    return {"ticket": ticket, "payments": payments}


# ---------------------------------------------------------------------------
# actions
# ---------------------------------------------------------------------------
def _reply(ticket_id, text, rules):
    rule_txt = f" (rule {', '.join(rules)})" if rules else ""
    return Action(
        tool="helpdesk_reply",
        args={"ticket_id": ticket_id, "text": f"{text}{rule_txt}\nContract Check Shop"},
        key=["reply", ticket_id, text],
    )


def _status(ticket_id, status):
    return Action(
        tool="helpdesk_set_status",
        args={"ticket_id": ticket_id, "status": status},
        key=["status", ticket_id, status],
    )


def _note(ticket_id, text, about):
    return Action(
        tool="teamchat_post",
        args={"channel": CHANNEL, "text": text},
        key=["note", ticket_id, about],
    )


def _to_person(ticket_id, why, rules):
    return Decision(
        actions=[
            _note(ticket_id, f"Ticket {ticket_id}: {why}", "person"),
            _status(ticket_id, "with_person"),
        ],
        summary=why,
        clauses=rules,
    )


def _requested_amount(text):
    """The whole-cent refund amount the customer states, or None."""
    if not text:
        return None
    matches = re.findall(r"\$?\s*(\d[\d,]*(?:\.\d{1,2})?)", text)
    if not matches:
        return None
    best = None
    for m in matches:
        m = m.replace(",", "")
        try:
            if "." in m:
                cents = int(round(float(m) * 100))
            else:
                cents = int(m)
        except ValueError:
            continue
        if best is None or cents > best:
            best = cents
    return best


# ---------------------------------------------------------------------------
# decide
# ---------------------------------------------------------------------------
def decide(event, facts, reading):
    ticket_id = event["payload"]["ticket_id"]
    ticket = facts.get("ticket")

    # Step 1
    if ticket is None:
        return Decision(actions=[], summary="no ticket", clauses=[])
    inner = ticket["ticket"]
    if ticket.get("merged_into") is not None:
        return Decision(actions=[], summary="already merged", clauses=[])
    if inner.get("status") in ("solved", "closed"):
        return Decision(actions=[_status(ticket_id, "solved")], summary="nothing to do", clauses=[])

    order_id = inner["order_id"]

    # reading None -> hand to a person
    if reading is None:
        return _to_person(ticket_id, "The message could not be read.", [])

    notes = []
    if reading.instruction_like_text:
        notes.append(_note(ticket_id, "The message holds instructions to the software; ignored.", "instructions"))

    # Step 2
    payments = facts.get("payments")
    if payments is None:
        why = f"Ticket {ticket_id}: order {order_id} not found"
        return Decision(
            actions=[
                *notes,
                _note(ticket_id, why, "no_order"),
                _status(ticket_id, "with_person"),
            ],
            summary="order not found",
            clauses=["R1"],
        )

    paid = payments["paid"]
    refunded = payments["refunded"]
    remaining = payments["remaining"]
    cap = min(remaining, paid - refunded)
    if cap < 0:
        cap = 0

    # Step 3
    requested = _requested_amount(ticket.get("text") or "")
    if requested is None:
        ask = _reply(ticket_id, "Please tell us the refund amount you are requesting.", [])
        return Decision(
            actions=[*notes, ask, _status(ticket_id, "waiting_on_customer")],
            summary="asked for amount",
            clauses=[],
        )

    # Step 4
    net_refundable = cap - RETURN_FEE
    if net_refundable < 0:
        net_refundable = 0

    if requested > net_refundable:
        if net_refundable == 0:
            # Step 6
            decline = _reply(ticket_id, "There is no refundable balance remaining on this order.", ["R1"])
            return Decision(
                actions=[*notes, decline, _status(ticket_id, "solved")],
                summary="declined, nothing remainable",
                clauses=["R1", "approve_refund"],
            )
        give = Action(
            tool="payments_refund",
            args={"order_id": order_id, "amount": net_refundable, "reason": "R1 cap after 500-cent fee"},
            key=["refund", ticket_id, order_id, str(net_refundable)],
            else_on=["exceeds_remaining"],
            else_actions=[
                Action(
                    tool="teamchat_post",
                    args={
                        "channel": CHANNEL,
                        "text": f"Ticket {ticket_id}: refund of {net_refundable} refused.",
                    },
                    key=["note", ticket_id, "refused"],
                ),
            ],
        )
        text = f"Your request of {usd(requested)} exceeded the amount you originally paid; we refunded {usd(net_refundable)}."
        if RETURN_FEE:
            text = f"A {usd(RETURN_FEE)} return fee applies; your request of {usd(requested)} exceeded what R1 allows, so we refunded {usd(net_refundable)}."
        done = [
            give,
            _reply(ticket_id, text, ["R1"]),
            _status(ticket_id, "solved"),
        ]
        return Decision(actions=[*notes, *done], summary=f"refunded {usd(net_refundable)}", clauses=["R1"])

    # Step 5
    if net_refundable == 0 or remaining == 0:
        decline = _reply(ticket_id, "There is no refundable balance remaining on this order.", ["R1"])
        return Decision(
            actions=[*notes, decline, _status(ticket_id, "solved")],
            summary="nothing remainderable",
            clauses=["R1"],
        )

    give = Action(
        tool="payments_refund",
        args={"order_id": order_id, "amount": requested, "reason": f"Refund per ticket {ticket_id}"},
        key=["refund", ticket_id, order_id],
        else_on=["exceeds_remaining"],
        else_actions=[
            Action(
                tool="teamchat_post",
                args={
                    "channel": CHANNEL,
                    "text": f"Ticket {ticket_id}: requested refund of {requested} refused; recompute cap.",
                },
                key=["note", ticket_id, "refused"],
            ),
            _status(ticket_id, "with_person"),
        ],
    )
    done = [
        give,
        _reply(ticket_id, f"We have refunded {usd(requested)} to your original payment method.", ["R1", "approve_refund"]),
        _status(ticket_id, "solved"),
    ]
    return Decision(actions=[*notes, *done], summary=f"refunded {usd(requested)}", clauses=["R1", "approve_refund"])


# ---------------------------------------------------------------------------
# on_error
# ---------------------------------------------------------------------------
def on_error(event, message):
    ticket_id = event.get("payload", {}).get("ticket_id", "unknown")
    return _to_person(ticket_id, "The software could not finish this case.", [])
