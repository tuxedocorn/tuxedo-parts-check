"""Review pass over Parts on Hand and the Vehicle Maintenance Log.

Parts on Hand, rows not yet Processed:
  read the photo, check it against the typed part #, resolve the part #,
  flag missing info, set Match Status.

Vehicle Maintenance Log, rows not yet Processed with a Part # Used:
  1. resolve the part # first (exact -> near-match -> web lookup)
  2. Taken From check (did the shelf count actually go down?)
  3. spec check: confirm / settle candidates / flag mismatch / create spec

Flags go in the "Review Flag" column. A row whose part # can't be resolved is
parked ("UNRESOLVED [...]") and left unprocessed; it's retried only once its
part # changes or someone adds that number to Cross Reference.

Usage: python check_parts.py [--dry-run]
"""
import argparse
import datetime as dt
import difflib
import os
import re

import lookup
from smartsheet import Client, text

PARTS_ID = int(os.environ.get("PARTS_SHEET_ID", "7657426452172676"))
LOG_ID = int(os.environ.get("LOG_SHEET_ID", "939005105360772"))
SPECS_ID = int(os.environ.get("SPECS_SHEET_ID", "4796196548988804"))
XREF_ID = int(os.environ.get("XREF_SHEET_ID", "302690094763908"))
MAX_LOOKUPS = int(os.environ.get("MAX_LOOKUPS", "25"))  # web lookups per run (cost cap)

FLAG, PROCESSED = "Review Flag", "Processed"
PARKED = re.compile(r"^UNRESOLVED \[(.*?)\]")

# New interchange groups are only auto-created for simple wear parts. Motors,
# gearboxes, bearings etc. use spec-based groups (MOTOR-1.5HP-...) set by hand.
GROUP_PREFIX = {
    "Oil Filter": "OIL", "Air Filter": "AIR", "Fuel Filter": "FUEL", "Cabin Filter": "CABIN",
    "Hydraulic Filter": "HYD", "Brake Pads - Front": "PADF", "Brake Pads - Rear": "PADR",
    "Brake Shoes": "SHOE", "Rotor": "ROTOR", "Alternator": "ALT", "Starter": "START",
    "Battery": "BATT", "Belt": "BELT", "Carburetor": "CARB"}

TODAY = dt.date.today().isoformat()
report = []


def say(line):
    print(line)
    report.append(line)


def norm(s):
    """Same as the sheets' Part # Normalized formula."""
    return text(s).upper().replace("-", "").replace(" ", "").replace(".", "")


def parked_on(row, part_norm):
    """True if this row was parked on this same part # and nothing has changed."""
    m = PARKED.match(row.t(FLAG))
    return bool(m) and m.group(1) == part_norm


def park(updates, part_norm, reason):
    updates[FLAG] = f"UNRESOLVED [{part_norm}]: {reason}"
    updates[PROCESSED] = False


# ---------------------------------------------------------------- Cross Reference

class Xref:
    def __init__(self, client, sheet):
        self.client, self.sheet = client, sheet
        self.by_norm = {}
        self.new_rows, self.updates = [], {}
        for r in sheet.rows:
            n = norm(r["Part #"])
            if n and r.t("Interchange Group"):
                self.by_norm[n] = {"part": r.t("Part #"), "brand": r.t("Brand"),
                                   "group": r.t("Interchange Group"),
                                   "type": r.t("Component Type"),
                                   "confidence": r.t("Confidence"), "row_id": r.id}

    def type_of(self, group):
        return next((x["type"] for x in self.by_norm.values() if x["group"] == group), "")

    def similar(self, n):
        """Near-matches: suffix added/dropped (FL1995 vs FL1995A) or one character off."""
        out = []
        for k, x in self.by_norm.items():
            short, long_ = sorted((n, k), key=len)
            if len(short) >= 4 and long_.startswith(short) and len(long_) - len(short) <= 2:
                out.append(x)
            elif len(n) == len(k) and len(n) >= 4 and \
                    difflib.SequenceMatcher(None, n, k).ratio() >= 0.85:
                out.append(x)
        return out[:5]

    def next_group(self, prefix):
        nums = [int(m.group(1)) for x in self.by_norm.values()
                if (m := re.fullmatch(rf"{prefix}-(\d+)", x["group"]))]
        return f"{prefix}-{(max(nums) + 1 if nums else 1):02d}"

    def add(self, part, brand, group, ctype, relationship, confidence, source, notes=""):
        self.new_rows.append({"Part #": part, "Brand": brand, "Interchange Group": group,
                              "Component Type": ctype, "Relationship": relationship,
                              "Confidence": confidence, "Source": source, "Notes": notes})
        self.by_norm[norm(part)] = {"part": part, "brand": brand, "group": group,
                                    "type": ctype, "confidence": confidence, "row_id": None}

    def mark_confirmed(self, n, where):
        x = self.by_norm.get(n)
        if not x or x["confidence"] == "Confirmed On Vehicle":
            return
        x["confidence"] = "Confirmed On Vehicle"
        if x["row_id"]:
            self.updates[x["row_id"]] = {"Confidence": "Confirmed On Vehicle",
                                         "Source": f"Maintenance log {TODAY}: {where}"}
        else:  # added this run, not written yet
            for r in self.new_rows:
                if norm(r["Part #"]) == n:
                    r["Confidence"] = "Confirmed On Vehicle"

    def flush(self):
        self.client.add_rows(self.sheet, self.new_rows)
        self.client.update_rows(self.sheet, self.updates)
        self.new_rows, self.updates = [], {}


class Resolver:
    """Part # -> (group, type). Exact match, then near-match + web lookup, then new group."""

    def __init__(self, xref):
        self.xref = xref
        self.lookups = 0
        self.cache = {}

    def resolve(self, part, brand="", type_hint="", context=""):
        """Returns (result, problem). result = {"group","type","note"} or None."""
        n = norm(part)
        if n in self.xref.by_norm:
            x = self.xref.by_norm[n]
            return {"group": x["group"], "type": x["type"], "note": ""}, None
        if n in self.cache:
            return self.cache[n]
        if self.lookups >= MAX_LOOKUPS:
            return None, "lookup limit reached this run; will retry next run"
        self.lookups += 1

        similar = self.xref.similar(n)
        info = lookup.identify(part, brand, type_hint, context, similar)
        brand = brand or info.get("brand") or ""
        source = info.get("source") or "web lookup"
        res = self._place(part, n, brand, type_hint, similar, info, source)
        self.cache[n] = res
        return res

    def _place(self, part, n, brand, type_hint, similar, info, source):
        if not info.get("found"):
            return None, f"couldn't identify {part} online; add it to Cross Reference by hand"

        # 1. lookup says it's one of the near-matches
        same = norm(info.get("same_as") or "")
        if same and same in self.xref.by_norm and any(norm(s["part"]) == same for s in similar):
            x = self.xref.by_norm[same]
            self.xref.add(part, brand, x["group"], x["type"], info["relationship"],
                          info["confidence"], source, f"Same part as {x['part']}")
            say(f"  Cross Reference: added {part} to {x['group']} (same as {x['part']})")
            return {"group": x["group"], "type": x["type"],
                    "note": f"{part} added to {x['group']} as same part as {x['part']}"}, None

        # 2. an equivalent it lists is already in a group
        groups = {}
        for e in info.get("equivalents") or []:
            x = self.xref.by_norm.get(norm(e))
            if x:
                groups.setdefault(x["group"], x)
        if len(groups) > 1:
            return None, (f"lookup lists {part} as equivalent to parts in "
                          f"{', '.join(groups)}; those groups may need merging. Decide by hand")
        if len(groups) == 1:
            g, x = next(iter(groups.items()))
            self.xref.add(part, brand, g, x["type"], info["relationship"], info["confidence"],
                          source, f"Listed as equivalent to {x['part']}")
            say(f"  Cross Reference: added {part} to {g} (equivalent to {x['part']})")
            return {"group": g, "type": x["type"],
                    "note": f"{part} added to {g} as equivalent to {x['part']}"}, None

        # 3. new group
        ctype = info.get("component_type") or type_hint
        prefix = GROUP_PREFIX.get(ctype)
        if not prefix:
            return None, (f"{part} looks like a {ctype or 'part of unknown type'}; that needs "
                          f"a spec-based group set by hand")
        g = self.xref.next_group(prefix)
        eq = ", ".join(info.get("equivalents") or [])
        self.xref.add(part, brand, g, ctype, info["relationship"], info["confidence"], source,
                      (f"Listed equivalents: {eq}. " if eq else "") + (info.get("notes") or ""))
        say(f"  Cross Reference: new group {g} for {part}")
        note = f"new group {g} for {part}"
        if similar:
            note = (f"CHECK: {part} looks like {', '.join(s['part'] for s in similar)} but the "
                    f"lookup didn't confirm they're the same part, so it got its own group {g}")
        return {"group": g, "type": ctype, "note": note}, None


# ---------------------------------------------------------------- Parts on Hand

def check_parts(client, parts, specs, resolver):
    spec_groups = {r.t("Interchange Group") for r in specs.rows}
    updates = {}
    for row in parts.rows:
        if row[PROCESSED] or not any(row.t(c) for c in ("Description", "Part #", "Location")):
            continue
        part, n = row.t("Part #"), norm(row["Part #"])
        if parked_on(row, n) and n not in resolver.xref.by_norm:
            continue
        say(f"Parts on Hand: {part or '(no part #)'} at {row.t('Location') or '?'}")
        u, flags = {}, []

        try:
            images = client.row_images(parts, row.id)
        except Exception as e:  # a bad attachment shouldn't stop the run
            images = []
            say(f"  couldn't load photos: {e}")
        if images:
            label = lookup.read_label(images)
            read = text(label.get("part_number"))
            if not part and read:
                part, n = read, norm(read)
                u["Part #"] = read
                for col, key in (("Brand", "brand"), ("Component Type", "component_type"),
                                 ("Description", "description")):
                    if not row.t(col) and label.get(key):
                        u[col] = label[key]
                say(f"  read part # off the photo: {read}")
            elif part and read and norm(read) != n:
                flags.append(f"Photo shows {read} but Part # says {part}. Check which is right")

        if not part:
            park(u, "", "no part # entered and none readable in the photo")
            u["Match Status"] = "Needs Info"
            updates[row.id] = u
            continue

        res, problem = resolver.resolve(part, row.t("Brand") or u.get("Brand", ""),
                                        row.t("Component Type"),
                                        row.t("Description") or row.t("Specs"))
        if not res:
            park(u, n, problem)
            say(f"  parked: {problem}")
            updates[row.id] = u
            continue
        if res["note"].startswith("CHECK"):
            flags.append(res["note"])
        if not row.t("Component Type") and not u.get("Component Type"):
            u["Component Type"] = res["type"]

        missing = [c for c in ("Location", "Qty Received") if not row.t(c)]
        if missing:
            flags.append(f"Missing {' and '.join(missing)}")
        status = row.t("Match Status")
        if missing:
            u["Match Status"] = "Needs Info"
        elif status != "Unconfirmed":  # mechanic's own "not sure" stays
            u["Match Status"] = "Matched" if res["group"] in spec_groups else "No Match Yet"

        u[FLAG] = "; ".join(flags)
        u[PROCESSED] = True
        updates[row.id] = u
        row.cells.update(u)  # so the log pass sees part #s read off photos this run
        for f in flags:
            say(f"  FLAG: {f}")
    resolver.xref.flush()
    client.update_rows(parts, updates)


# ---------------------------------------------------------------- Maintenance Log

def asset_id(v):
    m = re.match(r"\s*#?(\d+)", text(v))
    return m.group(1) if m else ""


def spec_title(asset, ctype):
    return f"#{asset} {ctype[0]}{ctype[1:].lower()}"


def candidate_refs(notes):
    """Groups (OIL-02) and normalized part numbers mentioned in a Candidates row's notes."""
    up = notes.upper()
    groups = set(re.findall(r"\b([A-Z]{2,6}-\d{2})\b", up))
    parts = {norm(t) for t in re.findall(r"[A-Z0-9][A-Z0-9.\-]{2,}[A-Z0-9]", up)}
    return groups, parts


def taken_from_problem(part, n, group, taken, shelf):
    """shelf: list of {"part","norm","group","loc","on_hand"} from Parts on Hand."""
    if not taken:
        return "Taken From is blank, so no shelf count went down (fine if it was bought for this job)"
    here = [p for p in shelf if p["loc"].casefold() == taken.strip().casefold()]
    exact = [p for p in here if p["norm"] == n]
    if exact:
        neg = [p for p in exact if isinstance(p["on_hand"], (int, float)) and p["on_hand"] < 0]
        if neg:
            return (f"{part} at {taken} is now at {neg[0]['on_hand']:g}. More logged as used "
                    f"than was received; check the counts")
        return None
    twin = [p for p in here if group and p["group"] == group]
    if twin:
        return (f"The shelf row at {taken} is {twin[0]['part']}, not {part} (same part, {group}), "
                f"so the count didn't go down. The log and shelf part #s have to match "
                f"exactly; change one of them")
    elsewhere = sorted({p["loc"] for p in shelf if p["norm"] == n and p["loc"]})
    if elsewhere:
        return (f"No {part} at '{taken}'. It's shelved at {', '.join(elsewhere)}. Count didn't "
                f"go down; probably a typo in Taken From")
    return f"No {part} at '{taken}' in Parts on Hand (typo, or never shelved). Count didn't go down"


def check_log(client, log, parts, specs, resolver):
    xref = resolver.xref
    shelf = [{"part": r.t("Part #"), "norm": norm(r["Part #"]), "loc": r.t("Location"),
              "group": (xref.by_norm.get(norm(r["Part #"])) or {}).get("group", ""),
              "on_hand": r["On Hand"]} for r in parts.rows if r.t("Part #")]
    spec_rows = [{"row": r, "asset": asset_id(r["Asset ID"]), "type": r.t("Component Type"),
                  "group": r.t("Interchange Group"), "status": r.t("Status"),
                  "oem": r.t("OEM Part #"), "notes": r.t("Notes")} for r in specs.rows]
    log_updates, spec_updates, new_specs = {}, {}, []

    for row in log.rows:
        part = row.t("Part # Used / Parte #")
        if row[PROCESSED] or not part:
            continue
        n = norm(part)
        if parked_on(row, n) and n not in xref.by_norm:
            continue
        asset = asset_id(row["Vehicle Number"])
        date = row.t("Date / Fecha") or TODAY
        say(f"Log: {part} on #{asset or '?'} ({date})")
        u, flags = {}, []

        if not asset:
            park(u, n, f"can't read a vehicle number from '{row.t('Vehicle Number')}'")
            log_updates[row.id] = u
            continue

        # Step 1: resolve the part # before judging anything against the spec.
        known = "; ".join(f"{s['type']}: {s['oem']}" for s in spec_rows
                          if s["asset"] == asset and s["oem"])
        res, problem = resolver.resolve(
            part, context=f"Installed on vehicle #{asset}, job: {row.t('Task / Trabajo')}. "
                          f"Known parts for this vehicle: {known or 'none'}")
        if not res:
            park(u, n, problem)
            say(f"  parked: {problem}")
            log_updates[row.id] = u
            continue
        if res["note"].startswith("CHECK"):
            flags.append(res["note"])
        group, ctype = res["group"], res["type"]

        # Step 2: did the shelf count go down?
        p = taken_from_problem(part, n, group, row.t("Taken From / Ubicación"), shelf)
        if p:
            flags.append(p)

        # Step 3: spec check
        mine = [s for s in spec_rows if s["asset"] == asset and s["type"] == ctype]
        hits = [s for s in mine if s["group"] == group]
        where = f"#{asset} {part}"
        if not mine:
            new = {"Spec": spec_title(asset, ctype), "Asset ID": asset, "Component Type": ctype,
                   "Interchange Group": group, "OEM Part #": part, "Status": "Confirmed",
                   "Source": f"Maintenance log {date}"}
            new_specs.append(new)
            spec_rows.append({"row": None, "asset": asset, "type": ctype, "group": group,
                              "status": "Confirmed", "oem": part, "notes": ""})
            xref.mark_confirmed(n, where)
            say(f"  new spec: {new['Spec']} = {group} ({part}), Confirmed")
        elif hits:
            for s in hits:
                if s["status"] != "Confirmed" and s["row"]:
                    spec_updates[s["row"].id] = {
                        "Status": "Confirmed",
                        "Notes": f"Confirmed {date} by maintenance log ({part}). {s['notes']}".strip()}
                    s["status"] = "Confirmed"
                    say(f"  {spec_title(asset, ctype)}: {group} -> Confirmed")
            xref.mark_confirmed(n, where)
        else:
            settled = []
            for s in mine:
                if s["status"].startswith("Candidates") and s["row"]:
                    groups, nums = candidate_refs(s["notes"])
                    if group in groups or n in nums:
                        settled.append(s)
            if len(settled) == 1:
                s = settled[0]
                spec_updates[s["row"].id] = {
                    "Interchange Group": group, "OEM Part #": part, "Status": "Confirmed",
                    "Notes": f"Confirmed {date} by maintenance log ({part}). "
                             f"Was candidate {s['oem']} ({s['group']}). {s['notes']}".strip()}
                s.update(group=group, oem=part, status="Confirmed")
                xref.mark_confirmed(n, where)
                say(f"  {spec_title(asset, ctype)}: candidates settled -> {group} ({part})")
            else:
                for s in mine:
                    if s["status"] == "Confirmed":
                        flags.append(
                            f"MISMATCH: #{asset} {ctype.lower()} spec is Confirmed as "
                            f"{s['oem']} ({s['group']}), but {part} ({group}) was logged. "
                            f"Wrong part on the vehicle, or a typo in the log")
                    else:
                        flags.append(
                            f"MISMATCH: #{asset} {ctype.lower()} spec says {s['oem']} "
                            f"({s['group']}, {s['status'] or 'no status'}), but {part} ({group}) "
                            f"was logged. Either the spec is wrong or the wrong part went on")

        u[FLAG] = "; ".join(flags)
        u[PROCESSED] = True
        log_updates[row.id] = u
        for f in flags:
            say(f"  FLAG: {f}")

    xref.flush()
    client.add_rows(specs, new_specs)
    client.update_rows(specs, spec_updates)
    client.update_rows(log, log_updates)


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="print changes, write nothing")
    args = ap.parse_args()

    client = Client(os.environ["SMARTSHEET_TOKEN"], dry_run=args.dry_run)
    parts, log = client.sheet(PARTS_ID), client.sheet(LOG_ID)
    specs, xsheet = client.sheet(SPECS_ID), client.sheet(XREF_ID)
    client.ensure_column(parts, FLAG, "TEXT_NUMBER")
    client.ensure_column(log, PROCESSED, "CHECKBOX")
    client.ensure_column(log, FLAG, "TEXT_NUMBER")

    resolver = Resolver(Xref(client, xsheet))
    check_parts(client, parts, specs, resolver)
    check_log(client, log, parts, specs, resolver)

    if not report:
        say("Nothing new to check.")
    say(f"Web lookups used: {resolver.lookups}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write("## Parts check" + (" (dry run)" if args.dry_run else "") + "\n\n```\n"
                    + "\n".join(report) + "\n```\n")


if __name__ == "__main__":
    main()
