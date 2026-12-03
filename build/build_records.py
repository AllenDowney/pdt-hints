"""Build the HINTS records from NCI's codebooks and the Stata data files.

Usage (under the memory cap):
    python build/build_records.py

Reads build/slice.yaml (the cycles) and, for each cycle, the public codebook as text
(data/interim/<dir>/<codebook>: pdftotext -layout of the PDF in the cycle's zip) and the Stata
file. Every variable of each file is built. Writes metadata/releases/<release>/variables.jsonl,
metadata/derived/scale_signature.jsonl and build/report.md.

Where each field comes from (STANDARD.md §3):
- label (Variable Label), universe (Criteria description and Criteria to receive Question),
  codes and labels with their unweighted counts: the codebook (publisher)
- question number and text: rule hints_label_split, from the label ("A1. Have you ever ...")
- the valid range of a numeric item: rule hints_value_listing, where the codebook lists every
  value under one repeated label ("Current age, in years")
- missing types: rule hints_missing_types, from the negative codes' labels
- storage type, availability counts: the data file
- scale signatures: the shared library's rule (pdt.derived)
- role: rule hints_role (the key, dataset.yaml's design, question text or an item number, NCI's "derived" and
  "recode" labels), else build/slice.yaml's `roles` (hand, with `role_notes`)
- imputed: rule hints_imputed, where NCI's codebook label says the variable is imputed
  (IncomeRanges_IMP: "Imputed IncomeRanges variable via PROC HOTDECK in SUDAAN")

C3 (coverage), C4 (codes in the data the codebook doesn't list) and C5 (the codebook's counts
against the data) run here and go to build/report.md.
"""

import collections
import json
import re
from pathlib import Path

import pandas as pd
import pyreadstat
import yaml

try:
    from pdt.derived import scale_signatures
except ImportError:
    import os
    import sys
    sys.path.insert(0, str(Path(os.environ.get("PDT", Path(__file__).resolve().parents[2] / "PublicDataToolkit"))
                           / "lib"))
    from pdt.derived import scale_signatures

ROOT = Path(__file__).resolve().parents[1]
INTERIM = ROOT / "data" / "interim"
META = ROOT / "metadata"
DATASET = "hints"
RULE_VERSION = "0.1"
LISTING_MIN = 5          # a label repeated on this many codes is a listing of a numeric item's values

# ---------------------------------------------------------------- the codebook

ROW = re.compile(r"^\s*(?P<code>\S.*?)\s{2,}(?P<label>\S.*?)\s{2,}(?P<n>[\d,]+)\s+[\d.]+\s+[\d,]+\s+[\d,]+\s+[\d.]+\s*$")
# A row with no code printed: a string variable's blank value (hints7 APP_REGION "Non-Appalachia").
ROW_NO_CODE = re.compile(r"^\s{2,}(?P<label>\S.*?)\s{2,}(?P<n>[\d,]+)\s+[\d.]+\s+[\d,]+\s+[\d,]+\s+[\d.]+\s*$")
VERBATIM = "Verbatim response"   # an open-ended item's respondent text, listed as if it were a code
NUMBER = re.compile(r"^-?\d+(?:\.\d+)?$")


def code_value(code):
    x = float(code)
    return int(x) if x.is_integer() else x


def parse_codebook(text):
    """{NAME: entry} for every variable entry ("Variable Name: ...") in a HINTS codebook."""
    lines, pages = [], []
    for page, chunk in enumerate(text.split("\f"), start=1):
        for line in chunk.split("\n"):
            lines.append(line)
            pages.append(page)          # the PDF page the line is on
    starts = [i for i, l in enumerate(lines) if l.startswith("Variable Name: ")]
    entries = {}
    for k, i in enumerate(starts):
        end = starts[k + 1] if k + 1 < len(starts) else len(lines)
        block = lines[i:end]
        e = {"name": lines[i].split(":", 1)[1].strip(), "page": pages[i], "rows": [], "label": "", "criteria": "", "description": ""}
        field = None
        for line in block[1:]:
            s = line.strip()
            m = re.match(r"(Variable Label|Variable Format|Criteria to receive Question|Criteria description):\s*(.*)", s)
            if m:
                field = {"Variable Label": "label", "Variable Format": "format",
                         "Criteria to receive Question": "criteria", "Criteria description": "description"}[m.group(1)]
                e[field] = m.group(2).strip()
                continue
            if s.startswith("Back to Table of Contents"):
                field = "table"
                continue
            if field in ("label", "criteria", "description") and s:
                e[field] += " " + s          # a field wrapped at the page width
                continue
            if field == "table":
                r = ROW.match(line)
                if r and r.group("code") not in ("Text String", "Number"):
                    e["rows"].append({"code": r.group("code").strip(), "label": r.group("label").strip(),
                                      "n": int(r.group("n").replace(",", ""))})
                elif r:
                    e["kind"] = r.group("code")      # "Text String" or "Number": no codes listed
                elif ROW_NO_CODE.match(line):
                    r = ROW_NO_CODE.match(line)
                    e["rows"].append({"code": None, "label": r.group("label").strip(),
                                      "n": int(r.group("n").replace(",", ""))})
                elif (e["rows"] and s and line.startswith(" " * 10) and not re.fullmatch(r"\d+", s)
                      and not re.search(r"Unweighted|Weighted|Percent|\(Estimated\)", s)):
                    e["rows"][-1]["label"] += ("" if s.startswith("_") else " ") + s   # a label wrapped onto the next line
        entries[e["name"].upper()] = e
    return entries


# ---------------------------------------------------------------- rules

# Rule hints_missing_types (0.2): HINTS's negative codes, typed by their labels, as NCI's
# methodology reports define them. 0.2: -9 is no_answer ("no response was recorded"), not skipped:
# some -9s come from NCI's editing, not a respondent leaving an item blank.
MISSING = [
    (-1, r"^inapplicable", ["inap"]),
    (-2, r"^question answered", ["inap"]),
    (-4, r"^(unreadable|non-?conforming)", ["uncodeable"]),
    (-5, r"^multiple responses", ["uncodeable"]),
    (-6, r"^missing data \(filter", ["inap", "no_answer"]),
    (-7, r"^missing data \(web", ["not_asked"]),
    (-9, r"^missing (data|value)", ["no_answer"]),
]
RULE_MISSING = {"origin": "rule", "rule": "hints_missing_types", "rule_version": "0.2",
                "note": "HINTS's negative codes, typed by their labels: -1 Inapplicable (skipped by design) and -2 "
                        "'Question answered in error (Commission Error)' (answered though the filter excluded the "
                        "respondent; the answer is removed) are inapplicable; -4 unreadable or nonconforming and -5 multiple "
                        "responses are uncodeable; -6 'Filter Missing' (the filter question was left blank, so it isn't "
                        "known whether the item applied) is inapplicable or no answer; -7 'Web partial - Question Never Seen' "
                        "(a web respondent stopped before reaching it) is not asked; -9 'Not Ascertained' is no answer: NCI's "
                        "methodology report defines it as a question that \"should have been answered, but no response "
                        "was recorded\", and its history document shows some -9s come from editing. Stata's "
                        "system missing '.', where the codebook lists it with a reason ('Non-web case', 'Not sampled "
                        "for nonresponse follow-up'), is inapplicable."}
RULE_SPLIT = {"origin": "rule", "rule": "hints_label_split", "rule_version": RULE_VERSION,
              "note": "The codebook's Variable Label is the item number and the question ('A1. Have you ever ...'); "
                      "the rule splits them at the first '. '."}
RULE_LISTING = {"origin": "rule", "rule": "hints_value_listing", "rule_version": RULE_VERSION,
                "note": f"The codebook lists every observed value of this numeric item under one label (repeated on "
                        f"{LISTING_MIN} or more codes); the rule keeps the range and drops the listing."}
QNUM = re.compile(r"^(?P<number>[A-Z]{0,2}\d+[a-z]?(?:\d+)?)\.\s+(?P<text>\S.*)$")


def missing_types(code, label):
    for c, pattern, types in MISSING:
        if code == c and re.search(pattern, label, re.I):
            return types
    return None


# ---------------------------------------------------------------- build

def string_values(release, entry, counts, source):
    """A string variable's codes, as the data stores them: text ("-1", "A"). The respondents'
    verbatim answers the codebook lists for an open-ended item aren't codes and are left out.
    A row with no code printed is the data's blank value (rule hints_blank_code)."""
    values, report = [], []
    blank = next((c for c in counts if isinstance(c, str) and c.strip() == ""), "")
    # An open-ended item lists its respondents' answers ("Verbatim response", wrapped or not); only
    # its numeric codes (-1 to -9) are codes.
    open_ended = any(re.search(r"verbatim", r["label"], re.I) for r in entry["rows"])
    for r in entry["rows"]:
        code = r["code"]
        if open_ended and (code is None or not NUMBER.match(code)):
            continue
        if code is None:
            code = blank
        item = {"code": code, "label": r["label"], "kind": "valid", "n": r["n"]}
        if r["code"] is None:
            item["origin"] = {"origin": "rule", "rule": "hints_blank_code", "rule_version": RULE_VERSION,
                              "source": source, "note": f"The codebook prints no code for {r['label']!r}; "
                                                        f"the data's blank value is {code!r}."}
        if NUMBER.match(code) and code_value(code) < 0:
            types = missing_types(code_value(code), r["label"])
            if types:
                item["kind"], item["missing_types"] = "missing", types
            else:
                item["kind"] = "unresolved"
                item["origin"] = {**RULE_MISSING, "note": f"A negative code whose label the rule doesn't know: "
                                                          f"{r['label']!r}."}
                report.append(("unresolved", f"{release} `{entry['name']}` {code} {r['label']!r}"))
        values.append(item)
    return values, report


def build_record(release, year, entry, col, source, codebook_path, stata_labels=None):
    rec = {"dataset": DATASET, "release": release, "name": entry["name"]}
    label = " ".join(entry["label"].split())
    if label:
        rec["label"] = label
    m = QNUM.match(label)
    fields = {}
    if m:
        rec["questions"] = [{"number": m.group("number"), "text": m.group("text")}]
        fields["questions"] = RULE_SPLIT
    desc, crit = " ".join(entry["description"].split()), " ".join(entry["criteria"].split())
    if desc and desc != "N/A":
        rec["universe"] = desc + (f" ({crit})" if crit and crit != "N/A" else "")
    is_date = pd.api.types.is_datetime64_any_dtype(col)
    is_string = not is_date and not pd.api.types.is_numeric_dtype(col)
    rec["storage_type"] = ("date" if is_date else "string" if is_string else
                           "integer" if (col.dropna() % 1 == 0).all() else "float")

    # The data: counts by code.
    counts = collections.Counter()
    for k, v in col.value_counts(dropna=False).items():
        if pd.isna(k):
            counts["."] += int(v)
        elif is_date:
            counts["date"] += int(v)
        elif is_string:
            counts[str(k)] += int(v)          # as stored: "-1", " "
        else:
            counts[code_value(k)] += int(v)
    numeric = [r for r in entry["rows"] if r["code"] is not None and NUMBER.match(r["code"])]
    positive_labels = collections.Counter(r["label"] for r in numeric if code_value(r["code"]) >= 0)
    listing = {lab for lab, n in positive_labels.items() if n >= LISTING_MIN and not is_string}
    values, listed_codes, report = [], [], []
    if is_string:
        values, report = string_values(release, entry, counts, source)
        numeric = []
    for r in [r for r in entry["rows"] if r["code"] == "." and not is_string]:
        values.append({"code": ".", "label": r["label"], "kind": "missing", "missing_types": ["inap"], "n": r["n"]})
    for r in numeric:
        code = code_value(r["code"])
        if code >= 0 and r["label"] in listing:
            listed_codes.append(code)
            continue
        item = {"code": code, "label": r["label"], "kind": "valid", "n": r["n"]}
        if code < 0:
            types = missing_types(code, r["label"])
            if types:
                item["kind"], item["missing_types"] = "missing", types
            else:
                item["kind"] = "unresolved"
                item["origin"] = {**RULE_MISSING, "note": f"A negative code whose label the rule doesn't know: "
                                                          f"{r['label']!r}."}
                report.append(("unresolved", f"{release} `{entry['name']}` {code} {r['label']!r}"))
        values.append(item)
    if entry["rows"] and not numeric and stata_labels and not is_string:
        # The codebook prints character codes ("HM", "A"); the Stata file stores numbers, labeled.
        for code, lab in sorted(stata_labels.items()):
            code = code_value(code)
            item = {"code": code, "label": lab, "kind": "valid", "n": counts.get(code, 0)}
            types = missing_types(code, lab) if code < 0 else None
            if types:
                item["kind"], item["missing_types"] = "missing", types
            values.append(item)
        fields["values"] = {"origin": "data_file", "source": source,
                            "note": "The codebook prints these codes as characters ("
                                    + ", ".join(repr(r["code"]) for r in entry["rows"][:4])
                                    + "); the codes and labels are the Stata file's value labels, and n counts the data."}
        numeric = [{"code": str(v["code"]), "label": v["label"], "n": v["n"]} for v in values]
        report.append(("character", f"{release} `{entry['name']}`: codebook codes {[r['code'] for r in entry['rows']]}"
                                    f", Stata labels {dict(sorted(stata_labels.items()))}"))
    if values:
        rec["values"] = values
    if listed_codes:
        rec["valid_range"] = {"min": min(listed_codes), "max": max(listed_codes)}
        # The listing is every value that occurs (C5 checks its counts against the data), so the
        # range is observed, not a limit NCI documents.
        fields["valid_range"] = {"origin": "data_file", "source": source,
                                 "note": "The lowest and highest values that occur. The codebook lists every observed "
                                         f"value under the label {sorted(listing)[0]!r}; the rule hints_value_listing "
                                         "keeps the range and drops the listing."}
    missing = {v["code"] for v in values if v["kind"] != "valid"}

    n = sum(c for code, c in counts.items() if code not in missing and code != ".")
    rec["availability"] = [{"wave": year, "n": n}] if n else []
    fields["storage_type"] = {"origin": "rule", "rule": "storage_type_from_values", "rule_version": RULE_VERSION,
                              "source": source}
    fields["availability"] = {"origin": "data_file", "source": source,
                              "note": "n counts the respondents with a value that isn't a missing code (blank text counts as a value)."}
    rec["source_location"] = {"source": source, "page": entry["page"], "anchor": entry["name"]}
    rec["provenance"] = {"record": {"origin": "publisher", "source": source}, "fields": fields}
    if missing:
        rec["provenance"]["codes"] = RULE_MISSING

    # C4: codes in the data that the codebook doesn't list (numeric items only).
    if not is_string and not is_date and (entry["rows"] or entry.get("kind") != "Number"):
        known = {v["code"] for v in values} | set(listed_codes)
        extra = sorted((c, k) for c, k in counts.items() if c != "." and c not in known)
        if extra and entry["rows"]:
            report.append(("undocumented", f"{release} `{entry['name']}`: {len(extra)} codes not in the codebook, "
                                           f"e.g. {extra[:5]}"))
    # C5: the codebook's counts against the data's.
    checked = numeric + [r for r in entry["rows"] if r["code"] == "." and not is_string]
    if is_string:
        checked = [{"code": v["code"], "label": v["label"], "n": v["n"]} for v in values]
    for r in checked:
        got = counts.get(r["code"] if is_string or r["code"] == "." else code_value(r["code"]), 0)
        if got != r["n"]:
            report.append(("counts", f"{release} `{entry['name']}` {r['code']} ({r['label']}): "
                                     f"codebook {r['n']}, data {got}"))
    return rec, report


def design_roles():
    """({NAME: role} for the design's weights, strata and PSUs, the replicate weights' prefix), from dataset.yaml."""
    ds = yaml.safe_load((ROOT / "dataset.yaml").read_text())
    named, prefixes = {}, set()
    for d in [ds.get("design") or {}] + [r.get("design") or {} for r in ds.get("releases") or []]:
        for w in d.get("weights") or []:
            named[(w if isinstance(w, str) else w["name"]).upper()] = "weight"
        for k in ("strata", "psu"):
            for v in [d[k]] if isinstance(d.get(k), str) else d.get(k) or []:
                named[v.upper()] = "design"
        rep = d.get("replicates") or {}
        for v in rep.get("variables") or []:
            named[v.upper()] = "design"
        if rep.get("prefix"):
            prefixes.add(rep["prefix"].upper())
    return named, prefixes


# NCI's label for an imputed variable: "-->IncomeRanges_IMP. Imputed IncomeRanges variable via PROC HOTDECK ..."
IMPUTED_LABEL = re.compile(r"\bImputed\b")
DERIVED_LABEL = re.compile(r"derived|recode|imputed|\bscale\b|score|composite|categoriz", re.I)
ITEM_LABEL = re.compile(r"^[A-Z]\d+[A-Z]?\.\s*\S")


def hints_role(rec, spec, design):
    """The record's role (STANDARD.md §4.1), by rule hints_role, else from slice.yaml's `roles` (hand):
    - identifier: measure identifier (HHID); weight and design: dataset.yaml's design (the weight, the variance
      stratum and cluster, and the replicate weights PERSON_FINWT1 to 50);
    - answer: question text, or a label that starts with the instrument's item number ("J6A. IN YOUR OPINION");
    - recode: NCI's label says it's derived, a recode, imputed, a scale or score ("Derived variable to
      categorize responses given to question D3")."""
    name = rec["name"].upper()
    named, prefixes = design
    rule = {"origin": "rule", "rule": "hints_role", "rule_version": RULE_VERSION}
    if rec.get("measure") == "identifier":
        return "identifier", {**rule, "note": "The household ID, the file's key."}
    if name in named:
        return named[name], {**rule, "note": "Named in dataset.yaml's design."}
    if any(re.fullmatch(re.escape(p) + r"\d+", name) for p in prefixes):
        return "design", {**rule, "note": "A replicate weight named by dataset.yaml's design.replicates."}
    if rec.get("questions") or ITEM_LABEL.match(rec.get("label") or ""):
        return "answer", {**rule, "note": "The codebook gives the question, or its label starts with the item number."}
    if DERIVED_LABEL.search(rec.get("label") or ""):
        return "recode", {**rule, "note": "NCI's label says it's derived, a recode, imputed, a scale or a score."}
    hand = (spec.get("roles") or {}).get(name)
    if hand:
        return hand, {"origin": "hand", "author": "Claude (PublicDataToolkit Task 82)", "date": "2026-12-02",
                      "note": spec["role_notes"][hand].strip()}
    raise SystemExit(f"hints_role: no rule or hand role for {rec['release']} {rec['name']}; add it to slice.yaml's roles")


def main():
    spec = yaml.safe_load((ROOT / "build" / "slice.yaml").read_text())
    design = design_roles()
    report, coverage, all_records = [], [], []
    for release, rel in spec["releases"].items():
        cb_path = f"{rel['dir']}/{rel['codebook']}"
        entries = parse_codebook((INTERIM / cb_path).read_text())
        try:
            frame, meta = pyreadstat.read_dta(str(INTERIM / rel["dir"] / rel["data"]))
            encoding = "utf-8"
        except UnicodeDecodeError:          # an older file in Windows-1252 (0x92 is a curly apostrophe)
            frame, meta = pyreadstat.read_dta(str(INTERIM / rel["dir"] / rel["data"]), encoding="cp1252")
            encoding = "cp1252"
        cols = {c.upper(): c for c in frame.columns}
        coverage.append(f"- {release}: {len(frame):,} rows, {len(cols)} columns, {len(entries)} codebook entries, read as {encoding}; "
                        f"in the data only: {sorted(set(cols) - set(entries)) or 'none'}; "
                        f"in the codebook only: {sorted(set(entries) - set(cols)) or 'none'}")
        recs = []
        for name, entry in entries.items():
            if name not in cols:
                continue
            rec, rep = build_record(release, rel["year"], entry, frame[cols[name]], rel["source"], cb_path,
                                    meta.variable_value_labels.get(cols[name]))
            recs.append(rec)
            report += rep
        # Measures set by hand (build/slice.yaml `measures`): only where a tool needs one, such as the
        # household ID, which identifies a row in every cycle (checked: unique and never missing).
        for rec in recs:
            m = (spec.get("measures") or {}).get(rec["name"].upper())
            if m:
                rec["measure"] = m["measure"]
                rec["provenance"]["fields"]["measure"] = {"origin": "hand", "author": m["author"],
                                                         "date": m["date"], "note": m["note"]}
        for rec in recs:
            rec["role"], rec["provenance"]["fields"]["role"] = hints_role(rec, spec, design)
            if IMPUTED_LABEL.search(rec.get("label") or ""):
                rec["imputed"] = True
                rec["provenance"]["fields"]["imputed"] = {
                    "origin": "rule", "rule": "hints_imputed", "rule_version": RULE_VERSION,
                    "note": "NCI's codebook label says the variable is imputed; each cycle's Survey Overview & Data "
                            "Analysis Recommendations says IncomeRanges was imputed for missing data by weighted "
                            "sequential hot deck (SUDAAN PROC HOTDECK)."}
        write_jsonl(META / "releases" / release / "variables.jsonl", recs)
        all_records += recs
        del frame
    write_jsonl(META / "derived" / "scale_signature.jsonl", scale_signatures(all_records, per_release=True))
    write_report(all_records, coverage, report)
    print(f"{len(all_records)} records; see build/report.md")


def write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def write_report(records, coverage, report):
    by = collections.defaultdict(list)
    for kind, line in report:
        by[kind].append(line)
    per = collections.Counter(r["release"] for r in records)
    lines = ["# Build report: hints", "", "Generated by `build/build_records.py`. Do not edit.", "",
             *[f"- {rel}: {n} records" for rel, n in sorted(per.items())],
             "", "## C3: coverage", "", *coverage, ""]
    for kind, title in [("character", "Codes from the Stata labels, where the codebook prints character codes"),
                        ("unresolved", "Negative codes whose labels the rule doesn't know"),
                        ("undocumented", "C4: codes in the data that the codebook doesn't list"),
                        ("counts", "C5: codebook counts vs the data")]:
        items = by[kind]
        lines += [f"## {title}", "", *([f"- {x}" for x in items[:80]] or ["None."])]
        if len(items) > 80:
            lines.append(f"- ... and {len(items) - 80} more")
        lines.append("")
    (ROOT / "build" / "report.md").write_text("\n".join(lines))


if __name__ == "__main__":
    main()
