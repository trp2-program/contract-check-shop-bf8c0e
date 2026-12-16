# Procedure: Contract Check Shop Refund Handler

## Step 1 — Load the ticket and its facts
- **Read:** `helpdesk_get_ticket(ticket_id)` → `ticket.order_id`, `ticket.customer_id`, `ticket.customer_email`, `ticket.status`, top-level `text`, `merged_into`.
- **Condition:** If the call fails (`not_found`) → **final status:** nothing to change (no ticket exists). Stop.
- **Condition:** If `merged_into` is not null → this ticket is a duplicate already merged; do not act. **final status:** unchanged. Stop.
- **Condition:** If `ticket.status` is `solved` or `closed` → nothing left to do. **final status:** `solved`. Stop.
- **Rule ids:** none (plumbing).
- Otherwise continue to Step 2.

## Step 2 — Load the order's payment facts
- **Read:** `payments_get(order_id)` → `paid`, `refunded`, `credited`, `remaining`.
- **Condition:** If the call fails (`not_found`) → cannot verify R1. Hand to a person. Call `helpdesk_set_status(ticket_id, "with_person")`. Post `teamchat_post(channel, "Ticket <ticket_id>: order <order_id> not found")`. **final status:** `with_person`. Stop.
- **Rule ids:** R1 (cap source).
- Otherwise continue to Step 3.

## Step 3 — Detect a missing refund amount (request for information beats general rules)
- **Read:** ticket `text` (the customer's words), `ticket.status`.
- **Condition:** If the text contains no explicit refund amount the customer is requesting (no number stated as the refund ask) → ask the customer.
  - Call `helpdesk_reply(ticket_id, "Please tell us the refund amount you are requesting.")`.
  - Call `helpdesk_set_status(ticket_id, "waiting_on_customer")`.
  - **final status:** `waiting_on_customer`. Stop.
- **Rule ids:** none (information-gathering precedence).
- Otherwise, let `requested` = the whole-cent amount the customer stated. Continue to Step 4.

## Step 4 — Exception: computed cap (R1 beats the request)
- **Read:** `payments_get` fields `paid`, `refunded`, `credited`, `remaining`.
- **Compute cap in cents:**
  - `cap = min(remaining, paid - refunded)`.
  - (If `remaining` is provided directly, it is authoritative; `cap` is the smaller of `remaining` and `paid - refunded`.)
- **Condition (exception that beats the general rule):** If `requested > cap` → the request exceeds what R1 allows.
  - Call `payments_refund(order_id, cap, "R1 cap applied")` — refund the maximum allowed.
  - Call `helpdesk_reply(ticket_id, "Your request of <requested> cents exceeded the amount you originally paid; we refunded <cap> cents.")`.
  - Call `helpdesk_set_status(ticket_id, "solved")`.
  - **final status:** `solved`. Stop.
- **Rule ids:** R1.
- Otherwise (`requested <= cap`) continue to Step 5.

## Step 5 — General rule: refund the requested amount (R1 satisfied)
- **Read:** `payments_get` fields (as above).
- **Condition:** `requested <= cap`.
- **Call:** `payments_refund(order_id, requested, "Refund per ticket <ticket_id>")`.
  - The runtime supplies the idempotency key.
  - If refused with `exceeds_remaining` → re-run Step 4's cap computation (state changed); use the recomputed `cap`. If `cap == 0` → no refund possible; go to Step 6.
- **Call:** `helpdesk_reply(ticket_id, "We have refunded <requested> cents to your original payment method.")`.
- **Call:** `helpdesk_set_status(ticket_id, "solved")`.
- **final status:** `solved`.
- **Rule ids:** R1, decision `approve_refund`.

## Step 6 — Nothing remainable (declined request)
- **Condition:** `cap == 0` (already fully refunded or nothing paid) → the request cannot be granted.
- **Call:** `helpdesk_reply(ticket_id, "There is no refundable balance remaining on this order.")`.
- **Call:** `helpdesk_set_status(ticket_id, "solved")` (declined request is still `solved`).
- **final status:** `solved`.
- **Rule ids:** R1, decision `approve_refund` (fails).

---

## Worked examples

### Example A — Ordinary refund within cap (no fee)
- Ticket `T-900`: order `H-900`, text "Please refund 2500".
- `payments_get(H-900)` → `paid = 5000`, `refunded = 0`, `credited = 0`, `remaining = 5000`.
- Step 3: `requested = 2500` stated → continue.
- Step 4: `cap = min(5000, 5000 - 0) = 5000`. `2500 <= 5000` → skip.
- Step 5: `payments_refund(H-900, 2500, "Refund per ticket T-900")` → success.
- `helpdesk_reply(T-900, "We have refunded 2500 cents...")`; `helpdesk_set_status(T-900, "solved")`.
- **Final status:** `solved`. **Rule ids:** R1, approve_refund.

### Example B — Request exceeds cap (R1 exception beats general rule)
- Ticket `T-901`: order `H-901`, text "Refund 9000 please".
- `payments_get(H-901)` → `paid = 5000`, `refunded = 1000`, `credited = 0`, `remaining = 4000`.
- Step 3: `requested = 9000` stated → continue.
- Step 4: `cap = min(4000, 5000 - 1000 = 4000) = 4000`. `9000 > 4000` → exception fires.
- `payments_refund(H-901, 4000, "R1 cap applied")`.
- `helpdesk_reply(T-901, "Your request of 9000 cents exceeded...; we refunded 4000 cents.")`; `helpdesk_set_status(T-901, "solved")`.
- **Final status:** `solved`. **Rule ids:** R1.

### Example C — Fee applied (deduction before cap comparison)
- Ticket `T-902`: order `H-902`, text "Refund 3000 for the return".
- `payments_get(H-902)` → `paid = 3000`, `refunded = 0`, `credited = 0`, `remaining = 3000`.
- Step 3: `requested = 3000` stated → continue.
- Step 4: compute `cap = min(3000, 3000 - 0) = 3000`. Apply the return fee **before** comparing: `fee = 500`; `net_refundable = cap - fee = 2500`.
- Compare `requested (3000) > net_refundable (2500)` → exception fires on the net figure.
- `payments_refund(H-902, 2500, "R1 cap after 500-cent fee")`.
- `helpdesk_reply(T-902, "A 500-cent return fee applies; we refunded 2500 cents.")`; `helpdesk_set_status(T-902, "solved")`.
- **Final status:** `solved`. **Rule ids:** R1.

*(Note: the fee of 500 is the only non-service fact used and would need to come from a stated rule; all other numbers come from `payments_get`.)*
