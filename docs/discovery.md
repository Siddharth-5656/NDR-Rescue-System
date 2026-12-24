# Discovery and pilot scope

## Users and current workflow
- **Recipients** need a clear way to resolve a failed COD delivery in their preferred language without a phone call.
- **Dellivery operations** review NDRs, call customers manually, negotiate a new slot/address/prepaid option, and update the transport system.
- **Brand operations** need fewer RTOs, reliable shipment state, and an audit trail.

Today, NDRs enter a spreadsheet-driven desk process handled by a 40-person Gurugram team. The brief reports a 35% reach rate, and the desk may contact customers after a return has already begun. Outcomes can be recorded inconsistently or lost between the call and TMS update. The kickoff confirms a paginated 50-record NDR feed, a 30-request/minute tenant limit, flaky reads, idempotency-key-supported writes, pincode serviceability, and one reminder before human escalation.

## Success measures
Baseline from the pilot's 2,000 events before launch, then compare by brand, failure reason, and language:
- Client goals in four weeks: reduce pilot-brand RTO rate from 31% to below 24%, achieve re-attempt success above 70%, and keep median resolution below 2 hours.
- RTO rate = RTO shipments / eligible NDR shipments; re-attempt success = successful deliveries after rescue / scheduled re-attempts.
- Contact rate, response rate, confirmed rescue rate, median time to resolution.
- TMS write success, duplicate action count (target: zero), opt-out rate, and human escalation rate.

A rescue counts only when a customer-confirmed action is written to TMS and does not become an RTO; a message reply alone is not a rescue.

## Pilot scope
- Inbound NDR-to-conversation flow for unreachable, address issue, not ordered, and refusal.
- English, Hindi, Hinglish, and Tamil templates; collect slot, corrected address with pincode validation, landmark, prepaid switch, refusal, or handoff.
- One reminder after no reply, timeline, STOP opt-out, abuse-safe closure, operator takeover, and idempotent write-back.
- Actual TMS records are ingested through the authenticated sync endpoint after the published route, pagination, auth, field, write, and serviceability contracts are configured.
- Re-attempt requests are limited to today through three days ahead (IST), excluding Sundays, and use morning/afternoon/evening slots; corrected addresses require a house/address line, landmark, pincode, and a positive serviceability response.
- The sandbox provides a WhatsApp-style in-app chat simulation; live WhatsApp/SMS delivery requires a separately provisioned customer-channel provider and is not claimed by this pilot code.

## Out of scope
- Real payment collection, refunds/discounts, autonomous policy exceptions, unsupported courier mutations, and production WhatsApp delivery.
- Automated outbound voice in the first five-day pilot.

## Risks and mitigations
- **Ambiguous TMS write response:** do not retry an uncertain write; hold for operations until TMS state is reconciled. Use a server idempotency key only if the sandbox documents support.
- **PII exposure:** minimize fields, mask logs, and do not send raw phone/address to any model. Current flow uses deterministic templates.
- **Wrong interpretation/language:** ask a clarification question; only write a structured action after explicit confirmation.
- **Customer abuse or opt-out:** de-escalate and close; STOP prevents further automated contact.
- **Invalid address/pincode:** require authoritative serviceability data; reject unserviceable codes and escalate when verification is unavailable.
- **Customer channel availability:** this app does not have a WhatsApp/SMS provider credential or delivery gateway; do not report messages as externally delivered until a channel is integrated and receipts are captured.
- **Unverified brand policy:** validate customer contact permissions and action eligibility per brand before sending outreach or enabling prepaid.
