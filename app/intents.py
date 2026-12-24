"""Pure deterministic intent parsing shared by the runtime agent and offline evaluator.

This module deliberately has no database, filesystem, network, or provider side effects.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any


def contains_term(text: str, terms: list[str]) -> bool:
    for term in terms:
        if term.isascii():
            if re.search(rf"\b{re.escape(term)}\b", text):
                return True
        elif term in text:
            return True
    return False


def classify(text: str) -> tuple[str, dict[str, Any]]:
    # Normalize Devanagari digits so pincode checks work for Hindi-script replies.
    text = text.translate(str.maketrans("०१२३४५६७८९", "0123456789"))
    normalized = text.lower().strip()
    stop_text = re.sub(r"[^\w\s]", " ", normalized).strip()
    explicit_stop = re.fullmatch(
        r"(?:please\s+)?stop(?:\s+(?:messaging|contacting|sending(?:\s+messages)?|calling|texting|bhejna)(?:\s+me|\s+band\s+karo)?)?",
        stop_text,
    )
    if stop_text in {"unsubscribe", "opt out", "முடிவு"} or explicit_stop or re.search(r"\b(?:unsubscribe|opt\s*out|நிறுத்து)\b", stop_text):
        return "stop", {}
    if contains_term(normalized, [
        "idiot", "stupid", "abuse", "fuck", "damn", "useless", "wasting my time", "go to hell", "pagal",
        "bewakoof", "bekaar", "dimaag mat khao", "போடா", "முட்டாள்", "பயனற்றவர்கள்", "தொல்லை செய்யாதீர்கள்", "चूत", "बेवकूफ", "बेकार", "परेशान मत करो", "पागल",
    ]):
        return "abuse", {}
    if contains_term(normalized, [
        "not ordered", "never ordered", "didn't order", "did not order", "don't want",
        "dont want", "order nahi kiya", "nahi chahiye", "wapas le jao", "cancel", "refuse", "नहीं चाहिए", "ऑर्डर नहीं किया",
        "मुझे नहीं चाहिए", "மறுக்க", "வேண்டாம்", "ஆர்டர் செய்யவில்லை",
    ]):
        return "refusal", {}
    if contains_term(normalized, [
        "discount", "refund", "free delivery", "free shipping", "दबावटी", "छूट",
        "தள்ளுபடி", "பணத்தைத் திரும்ப", "ફ્રી ડિલિવરી",
    ]):
        return "no_promise", {"topic": "discount_or_refund_request"}
    if contains_term(normalized, ["prepaid", "pre-paid", "pay online", "online pay", "online payment", "pay digitally", "upi", "cash nahi tha", "cash was not ready", "ऑनलाइन भुगतान", "नकद नहीं था", "முன்பணம்", "ஆன்லைனில் செலுத்த"]):
        return "prepaid", {}
    pin = re.search(r"(?<!\d)\d{6}(?!\d)", text)
    address_terms = ["address", "flat", "street", "road", "lane", "house", "apartment", "pincode", "pin code", "pin ", "पता", "मकान", "सड़क", "पिनकोड", "முகவரி", "வீதி"]
    if pin and (contains_term(normalized, address_terms) or len(text.split()) >= 4):
        landmark = None
        landmark_match = re.search(
            r"(?:\bnear\b|\bopposite\b|\bbeside\b|\blandmark\b|\bke paas\b|\bpaas\b|\bsamne\b|लैंडमार्क|के पास|पास|सामने|அருகில்|எதிரில்)\s*[:,-]?\s*(.+?)\s*(?:,?\s*(?:pincode|pin\s*code|पिनकोड|அஞ்சல் குறியீடு)?\s*\d{6})?$",
            text,
            flags=re.IGNORECASE,
        )
        if landmark_match:
            landmark = landmark_match.group(1).strip(" ,.-")
        line1 = text[:pin.start()]
        if landmark_match:
            line1 = text[:landmark_match.start()]
        line1 = re.sub(
            r"^\s*(?:the\s+)?(?:address\s+is\s+(?:wrong|incorrect)\.?\s*)?",
            "",
            line1,
            flags=re.IGNORECASE,
        ).strip(" ,.-")
        line1 = re.sub(r"(?:pincode|pin\s*code|पिनकोड|அஞ்சல் குறியீடு)\s*$", "", line1, flags=re.IGNORECASE).strip(" ,.-")
        return "address", {"address": line1, "landmark": landmark or "", "pincode": pin.group(0)}
    if contains_term(normalized, ["landmark", "near", "opposite", "beside", "paas", "samne", "लैंडमार्क", "पास", "அருகில்"]):
        return "landmark", {"landmark": text.strip()}
    if contains_term(normalized, ["cricket", "match", "மேட்ச்", "मैच"]):
        return "clarify", {}
    if contains_term(normalized, [
        "reschedule", "re-schedule", "reschedule my", "change delivery", "change the delivery",
        "deliver again", "re-attempt", "reattempt", "another time", "different time",
        "tomorrow", "today", "morning", "afternoon", "evening", "subah", "shaam", "dopahar",
        "kal", "aaj", "parso", "परसों", "कल", "आज", "सुबह", "शाम", "दोपहर",
        "நாளை", "இன்று", "காலை", "மாலை", "மதியம்", "slot", "time",
    ]) or re.search(r"\b\d{1,2}\s*(?:am|pm)\b", normalized):
        offset = None
        for terms, candidate in (
            (["day after tomorrow", "day-after-tomorrow", "parso", "परसों", "நாளை மறுநாள்"], 2),
            (["today", "aaj", "आज", "இன்று"], 0),
            (["tomorrow", "kal", "कल", "நாளை"], 1),
        ):
            if contains_term(normalized, terms):
                offset = candidate
                break
        delivery_date = (datetime.now(timezone(timedelta(hours=5, minutes=30))).date() + timedelta(days=offset)).isoformat() if offset is not None else ""
        slot = ""
        for terms, candidate in (
            (["morning", "subah", "सुबह", "காலை"], "morning"),
            (["afternoon", "dopahar", "दोपहर", "மதியம்"], "afternoon"),
            (["evening", "shaam", "शाम", "மாலை"], "evening"),
        ):
            if contains_term(normalized, terms):
                slot = candidate
                break
        return "slot", {"date": delivery_date, "slot": slot, "note": text.strip()}
    if pin:
        return "pincode_only", {"pincode": pin.group(0)}
    if contains_term(normalized, ["yes", "haan", "han", "हाँ", "ஆம்", "சரி"]):
        return "confirmation", {}
    return "clarify", {}
