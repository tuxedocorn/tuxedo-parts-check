# Tuxedo parts check

The regular review pass over the parts inventory: what "run through the sheet" does, on a schedule.

## What it does

**Parts on Hand**, rows not yet Processed:
- Reads the photo and compares the part # on the box with what was typed. If they differ, it flags the row and doesn't overwrite. If Part # is blank, it fills it in from the photo.
- Resolves the part # (see below), fills Component Type if blank, flags missing Location or Qty, and sets Match Status: Matched, No Match Yet, or Needs Info. If the mechanic set Unconfirmed, it leaves that alone.

**Vehicle Maintenance Log**, rows not yet Processed that have a Part # Used:
1. **Resolve the part # first.** Nothing gets judged against a spec until the number has a group.
2. **Taken From:** flags it when no shelf row matches the exact part # and location, because the count didn't go down. It says *why*: same part under a different number (FL1995 on the shelf, FL1995A in the log), the part is shelved somewhere else, or the part isn't on the shelf at all. It also flags any shelf count that went negative.
3. **Spec check:**
   - **Matches the spec:** sets it to Confirmed.
   - **Candidates row:** if the logged part or its group is one of the alternates named in Notes, it switches the spec to that part and confirms it.
   - **Doesn't match:** flags it and says whether the spec was Confirmed or not.
   - **No spec yet:** creates one, marked Confirmed.

   Every confirmation also sets that part's Cross Reference Confidence to Confirmed On Vehicle.

**Resolving a part #:**
1. **Exact match** in Cross Reference after normalizing. No API call.
2. **Near-match + lookup:** if Cross Reference has something close, like a suffix added or dropped (FL1995 / FL1995A) or one character off, Claude searches the web to check whether they're the same part. Close isn't enough by itself, since a suffix can mean a different filter.
3. **Equivalent:** if the lookup lists a cross-reference already in a group, the number joins that group.
4. **New group:** otherwise it starts the next one (OIL-18, PADF-01...) for simple wear parts. Motors, gearboxes, bearings and other custom-equipment parts get flagged for a spec-based group set by hand.

**Flags** go in the **Review Flag** column, which the script adds to both sheets on its first run. It also adds **Processed** to the log. A flagged row is still marked Processed. Clear the flag once you've dealt with it, or uncheck Processed to have it checked again.

**Parked rows:** if a part # can't be resolved, the row gets `UNRESOLVED [...]` and stays unprocessed. It's skipped on later runs, with no lookup cost, until its part # is edited or someone adds that number to Cross Reference. Then it goes through normally.

## Setup

1. Create a repo and push this folder.
2. Add repo secrets `SMARTSHEET_TOKEN` and `ANTHROPIC_API_KEY`.
3. **First run: Actions > Parts check > Run workflow, with dry run checked.** The log shows every change it would make; the job summary has the readable version.
4. Schedule it on cron-job.org the same way as the Harvestpoint syncs: POST to
   `https://api.github.com/repos/OWNER/REPO/actions/workflows/parts-check.yml/dispatches`
   with body `{"ref":"main"}` and headers `Authorization: Bearer <PAT>` and `Accept: application/vnd.github+json`.

## Settings (env vars, all optional)

| Variable | Default |
|---|---|
| `PARTS_SHEET_ID`, `LOG_SHEET_ID`, `SPECS_SHEET_ID`, `XREF_SHEET_ID` | The Tuxedo Fleet sheets |
| `MAX_LOOKUPS` | 25 web lookups per run (cost cap; the rest wait for the next run) |
| `CLAUDE_MODEL` | `claude-sonnet-5-5` |

Exact matches cost nothing, so a normal run with known parts makes no API calls. Photo reads are one call per new Parts on Hand row.

## Notes

- Location matching ignores upper/lower case, the same way Smartsheet's SUMIFS does.
- Numbers like 41372 come back from Smartsheet as 41372.0; `text()` in `smartsheet.py` handles that, so don't remove it.
