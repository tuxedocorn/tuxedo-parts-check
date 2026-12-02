"""The Claude side: read part labels from photos, identify unknown part numbers."""
import base64
import json
import os
import re

import anthropic

client = anthropic.Anthropic()
MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")

COMPONENT_TYPES = [
    "Oil Filter", "Air Filter", "Fuel Filter", "Cabin Filter", "Hydraulic Filter",
    "Brake Pads - Front", "Brake Pads - Rear", "Brake Shoes", "Rotor", "Alternator",
    "Starter", "Battery", "Belt", "Electric Motor", "Gearbox", "VFD", "Bearing", "Chain",
    "Sprocket", "Pump", "Hydraulic Cylinder", "Carburetor", "Other"]
RELATIONSHIPS = ["OEM", "OEM Service #", "Aftermarket Equivalent",
                 "Superseded (old #)", "Supersedes (new #)"]
CONFIDENCE = ["Manufacturer Catalog", "Retailer Listing", "Forum / Unverified"]


def _json(text):
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return {}
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return {}


def _text(resp):
    return "".join(b.text for b in resp.content if b.type == "text")


def read_label(images):
    """images: [(bytes, media_type)] -> {part_number, brand, component_type, description}"""
    content = [{"type": "image", "source": {"type": "base64", "media_type": mt,
                                            "data": base64.b64encode(b).decode()}}
               for b, mt in images]
    content.append({"type": "text", "text": (
        "These photos show one spare part or its box at a farm shop. Read the label.\n"
        "Return ONLY JSON: {\"part_number\": str|null, \"brand\": str|null, "
        f"\"component_type\": one of {COMPONENT_TYPES} or null, \"description\": str|null}}\n"
        "Copy the part number exactly as printed, including suffix letters (A, S, E...) and "
        "dashes. If it isn't clearly legible, use null. Never guess.")})
    resp = client.messages.create(model=MODEL, max_tokens=400,
                                  messages=[{"role": "user", "content": content}])
    return _json(_text(resp))


def identify(part, brand="", type_hint="", context="", similar=()):
    """Look up an unknown part number with web search.
    similar: [{"part","brand","group","type"}] near-matches already in Cross Reference."""
    sim = "\n".join(f"- {s['part']} ({s['brand']}, {s['type']}, group {s['group']})"
                    for s in similar) or "(none)"
    prompt = f"""Identify this vehicle/equipment part number for a farm's parts inventory.

Part number: {part}
Brand (if known): {brand or "unknown"}
Component type (if known): {type_hint or "unknown"}
Context: {context or "none"}

Similar numbers already in our cross-reference list:
{sim}

Search the web (manufacturer catalogs first, then retailer listings). Then reply with ONLY JSON:
{{
  "found": true/false,
  "brand": str|null,
  "component_type": one of {COMPONENT_TYPES} or null,
  "description": short str|null,
  "same_as": one of the similar numbers above, exactly as written, or null,
  "relationship": one of {RELATIONSHIPS},
  "equivalents": [other part numbers sources list as direct interchanges],
  "confidence": one of {CONFIDENCE},
  "source": short str (where you found it),
  "notes": short str|null
}}

Rules:
- "same_as" only when sources show the two are interchangeable (a supersession, a revised \
suffix of the same filter). A one-letter difference can be a different part, so don't assume.
- "relationship" describes {part} itself: e.g. "Supersedes (new #)" if it replaced the \
similar number, "Aftermarket Equivalent" for a non-OEM brand.
- Only list equivalents you actually saw in a source. If you can't identify the part, \
return found: false."""
    messages = [{"role": "user", "content": prompt}]
    tools = [{"type": "web_search_20250305", "name": "web_search", "max_uses": 5}]
    for _ in range(4):
        resp = client.messages.create(model=MODEL, max_tokens=2000, tools=tools,
                                      messages=messages)
        if resp.stop_reason != "pause_turn":
            break
        messages.append({"role": "assistant", "content": resp.content})
    out = _json(_text(resp))
    if out.get("relationship") not in RELATIONSHIPS:
        out["relationship"] = "Aftermarket Equivalent"
    if out.get("confidence") not in CONFIDENCE:
        out["confidence"] = "Forum / Unverified"
    if out.get("component_type") not in COMPONENT_TYPES:
        out["component_type"] = None
    return out
