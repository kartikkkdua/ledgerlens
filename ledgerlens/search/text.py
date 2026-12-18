"""Tokenising, light stemming and the small synonym table used for retrieval."""
from __future__ import annotations

import re

STOP = set("""
a an the of to in on for and or but is are was were be been being it its this that these those there here
what which who whom whose when where why how do does did done can could should would will shall may might must
our we us you your i me my he she they them their with by from as at into than then so if not no any all some
please tell show give list find about per vs versus also just only same other each such
have has had long much many get got need use used being
""".split())

# words that describe the request rather than the subject
REQUEST_WORDS = set("""
cite cited citing separately separate document documents doc docs page pages listed list mention mentioned
mentions say says said state states stated show shows according find give
different differ differs differently
""".split())
# "does the agreement supply it" - verbs that ask what a document contains
DOC_VERBS = {"supply", "supplies", "provide", "provides", "contain", "contains", "include", "includes", "set",
             "sets", "specify", "specifies", "give", "gives", "define", "defines"}
# a word just before a document-type word is part of the document's name ("service notice")
DOC_NAME_PREFIX = {"service", "vendor", "signed", "incident", "supplier", "supplier's", "tax", "gst", "original"}

SYNONYMS: dict[str, set[str]] = {
    "claim": {"claim", "remedy", "request"},
    "remedy": {"remedy", "claim", "request"},
    "deadline": {"deadline", "within", "days", "period", "time limit", "received"},
    "due": {"due", "within", "deadline"},
    "delayed": {"delayed", "delay", "late"},
    "delay": {"delay", "delayed", "late"},
    "late": {"late", "delay", "delayed"},
    "shipment": {"shipment", "consignment", "delivery"},
    "temperature": {"temperature", "cold-chain", "chilled", "refrigerated"},
    "cold": {"cold", "cold-chain", "temperature", "chilled"},
    "supplier": {"supplier", "seller", "vendor", "billed from"},
    "supplied": {"supplier", "seller", "vendor", "billed from"},
    "vendor": {"vendor", "supplier", "seller"},
    "manufacturer": {"manufacturer", "manufactured", "maker"},
    "manufactured": {"manufacturer", "manufactured", "maker"},
    "gstin": {"gstin", "gst"},
    "invoice": {"invoice", "bill"},
    "total": {"total", "amount due", "grand total"},
    "dispute": {"dispute", "disputes", "discrepancy"},
    "refer": {"refer", "reference", "original", "ref"},
    "reference": {"reference", "original", "ref"},
    "references": {"reference", "original", "ref"},
}

PRODUCT_SYNONYMS: dict[str, set[str]] = {
    "steel": {"steel", "metal", "metals", "iron"},
    "timber": {"timber", "wood", "wooden", "lumber", "plywood", "pine", "hardwood", "board"},
    "wood": {"wood", "timber", "plywood", "pine", "hardwood", "lumber"},
    "shoes": {"shoe", "shoes", "footwear", "boot", "boots"},
    "shoe": {"shoe", "shoes", "footwear", "boot", "boots"},
    "footwear": {"footwear", "shoe", "shoes", "boot", "boots"},
    "boots": {"boot", "boots", "footwear", "shoes"},
    "paper": {"paper", "rolls", "stationery"},
}
GENERIC_PRODUCT_WORDS = {"stock", "goods", "items", "item", "material", "materials", "supplies", "products",
                         "product", "stuff", "things", "purchase", "purchases", "order", "orders"}

WORD = re.compile(r"[a-z0-9][a-z0-9-]*")


def stem(w: str) -> str:
    w = w.lower()
    if len(w) > 5 and w.endswith("ies"):
        return w[:-3] + "y"
    for suf in ("ing", "ed", "es", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            w = w[: -len(suf)]
            break
    return w


def tokens(text: str) -> list[str]:
    out = []
    for t in WORD.findall(text.lower()):
        out.append(t)
        if "-" in t:
            out.extend(p for p in t.split("-") if p)
    return out


def stems(text: str) -> set[str]:
    return {stem(t) for t in tokens(text)}
