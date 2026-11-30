"""Links between consecutive HINTS cycles, by rule hints_same_name (STANDARD.md §5.2, links from a shared name).

Usage:
    python build/build_links.py

Reads metadata/releases/<release>/variables.jsonl for the releases in build/slice.yaml, in
order, and writes metadata/links.jsonl and build/links_report.md.

NCI's merge code for HINTS cycles "will match up variables that have the same name and format"
(each cycle's Survey Overview & Data Analysis Recommendations, "Merging HINTS Survey
Iterations"). The rule links a variable to the next cycle's variable of the same name (compared
case-insensitively, as SAS does) and compares the two:
- the question text, the label (once the item number, "A1.", is removed) and the universe,
  after normalizing case, whitespace, dashes and quotes;
- the valid codes and their labels, and, for a numeric item whose codebook lists its values,
  whether it has a range;
- missing codes may differ in wording ("Missing data" vs "Missing data (Not Ascertained)") or in
  which of them occur, but a code valid in one cycle and missing in the other is a code change.

When nothing differs, the link is same_item (and renamed when the names differ in case). When
something differs, the link lists each difference (wording_changed, labels_changed,
universe_changed, codes_changed, range_changed) and its note quotes both versions; such a link
is never same_item: it says NCI kept the name and what changed, not that the two can be combined.
Identifiers aren't linked. A pair whose only difference has no relation (the storage type, or the
codebook's notes) is reported, not linked.
"""

import collections
import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
META = ROOT / "metadata"
RULE_VERSION = "0.2"   # 0.2: links pairs whose documentation differs, listing each difference (STANDARD.md §5.2)
QNUM = re.compile(r"^[A-Z]{0,2}\d+[a-z]?(?:\d+)?\.\s+")
OVERVIEW = {
    "hints6": ("HINTS 6 Survey Overview & Data Analysis Recommendations, 'Merging HINTS Survey Iterations'",
               "hints6-stata"),
    "hints7": ("HINTS 7 Survey Overview Data Analysis Recommendations, 'Merging HINTS Survey Iterations', p. 53",
               "hints7-stata"),
}
QUOTE = ("Next, the two files are merged into one. It will match up variables that have the same name and "
         "format and create a merged data file")


def norm(text):
    text = (text or "").replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    text = re.sub(r"[–—-]+", "-", text)
    return " ".join(text.lower().split())


def strip_number(label):
    return QNUM.sub("", label or "")


def question(rec):
    qs = rec.get("questions") or []
    return norm(qs[0]["text"]) if qs else norm(strip_number(rec.get("label")))


def qtext(rec):
    qs = rec.get("questions") or []
    return " ".join((qs[0]["text"] if qs else strip_number(rec.get("label"))).split())


def code_differences(a, b, ra, rb):
    va = {v["code"]: v for v in a.get("values", []) if v["kind"] == "valid"}
    vb = {v["code"]: v for v in b.get("values", []) if v["kind"] == "valid"}
    parts = []
    only_a, only_b = sorted(set(va) - set(vb), key=str), sorted(set(vb) - set(va), key=str)
    if only_a:
        parts.append(f"valid codes only in {ra}: " + "; ".join(f"{c} \u201c{va[c]['label']}\u201d" for c in only_a[:6])
                     + (" ..." if len(only_a) > 6 else ""))
    if only_b:
        parts.append(f"only in {rb}: " + "; ".join(f"{c} \u201c{vb[c]['label']}\u201d" for c in only_b[:6])
                     + (" ..." if len(only_b) > 6 else ""))
    relabeled = [c for c in set(va) & set(vb) if norm(va[c]["label"]) != norm(vb[c]["label"])]
    for c in sorted(relabeled, key=str)[:4]:
        parts.append(f"code {c} \u201c{va[c]['label']}\u201d in {ra}, \u201c{vb[c]['label']}\u201d in {rb}")
    if len(relabeled) > 4:
        parts.append(f"{len(relabeled) - 4} more codes relabeled")
    a_ = {v["code"]: v for v in a.get("values", [])}
    b_ = {v["code"]: v for v in b.get("values", [])}
    switched = [c for c in set(a_) & set(b_) if (a_[c]["kind"] == "valid") != (b_[c]["kind"] == "valid")]
    if switched:
        parts.append("valid in one cycle and missing in the other: " + ", ".join(map(str, sorted(switched, key=str))))
    return "Codes: " + "; ".join(parts) + "." if parts else "Codes differ."


def compare(a, b):
    """The reasons a and b aren't identical items, or [] if they are."""
    why = []
    # Question text only where both cycles have it: a weight or a recode has none, and its label
    # is compared below as the label.
    if (a.get("questions") and b.get("questions")) and question(a) != question(b):
        why.append("question text")
    if norm(strip_number(a.get("label"))) != norm(strip_number(b.get("label"))):
        why.append("label")
    # A universe one cycle's codebook doesn't give isn't compared (STANDARD.md §5.2): a blank in
    # HINTS 6 against "All Survey Participants" in HINTS 7 is a gap, not a change.
    if a.get("universe") and b.get("universe") and norm(a.get("universe")) != norm(b.get("universe")):
        why.append("universe")
    if a.get("storage_type") != b.get("storage_type"):
        why.append("storage type")
    va = {v["code"]: v for v in a.get("values", [])}
    vb = {v["code"]: v for v in b.get("values", [])}
    valid_a = {c: norm(v["label"]) for c, v in va.items() if v["kind"] == "valid"}
    valid_b = {c: norm(v["label"]) for c, v in vb.items() if v["kind"] == "valid"}
    if valid_a != valid_b:
        why.append("valid codes")
    for c in set(va) & set(vb):
        if (va[c]["kind"] == "valid") != (vb[c]["kind"] == "valid"):
            why.append(f"code {c} valid in one cycle only")
    if ("valid_range" in a) != ("valid_range" in b) or norm(a.get("notes")) != norm(b.get("notes")):
        why.append("value listing")
    return why


# Variables whose values only mean something within one cycle: the household ID, and the
# variance stratum and cluster (VAR_STRATUM codes mean different strata in each cycle; VAR_CLUSTER
# numbers clusters 1 to 50 within a cycle). Not linked, so nothing suggests matching them across cycles.
CYCLE_SPECIFIC = {"HHID", "VAR_STRATUM", "VAR_CLUSTER", "STRATUM"}


def main():
    spec = yaml.safe_load((ROOT / "build" / "slice.yaml").read_text())
    releases = list(spec["releases"])
    recs = {rel: {r["name"].upper(): r for r in map(json.loads, open(META / "releases" / rel / "variables.jsonl"))}
            for rel in releases}
    # Compare the documentation as corrected (metadata/corrections.jsonl): HINTS 7's caregiving and
    # sunburn universes are NCI's copy errors, not changes. Only universe corrections exist here.
    corrections = META / "corrections.jsonl"
    for c in (map(json.loads, open(corrections)) if corrections.exists() else []):
        if c["target"].get("field") == "/universe":
            for rel in c["target"].get("releases", releases):
                rec = recs.get(rel, {}).get(c["target"]["name"].upper())
                if rec and rec.get("universe") == c["original"]:
                    rec["universe"] = c["corrected"]
    links, candidates, counts = [], collections.defaultdict(list), []
    for ra, rb in zip(releases, releases[1:]):
        common = sorted(set(recs[ra]) & set(recs[rb]))
        n = 0
        citation, source = OVERVIEW[rb]
        for key in common:
            a, b = recs[ra][key], recs[rb][key]
            if "identifier" in (a.get("measure"), b.get("measure")) or key in CYCLE_SPECIFIC:
                candidates[(ra, rb)].append((a["name"], ["identifier, not linked"]))
                continue
            why = compare(a, b)
            relations, quotes = [], []
            if not why:
                relations.append("same_item")
            if "question text" in why:
                relations.append("wording_changed")
                quotes.append(f"Question in {ra}: \u201c{qtext(a)}\u201d; in {rb}: \u201c{qtext(b)}\u201d.")
            if "label" in why:
                relations.append("labels_changed")
                quotes.append(f"Label in {ra}: \u201c{a.get('label', '')}\u201d; in {rb}: \u201c{b.get('label', '')}\u201d.")
            if "universe" in why:
                relations.append("universe_changed")
                quotes.append(f"Who was asked in {ra}: \u201c{a.get('universe') or '(not given)'}\u201d; "
                              f"in {rb}: \u201c{b.get('universe') or '(not given)'}\u201d.")
            if "valid codes" in why or any(w.startswith("code ") for w in why):
                relations.append("codes_changed")
                quotes.append(code_differences(a, b, ra, rb))
            if "value listing" in why and ("valid_range" in a) != ("valid_range" in b):
                relations.append("range_changed")
            unlisted = [w for w in why if w in ("storage type",) or (w == "value listing" and "range_changed" not in relations)]
            if why and not relations:
                candidates[(ra, rb)].append((a["name"], why))
                continue
            if "storage type" in why:
                quotes.append(f"Stored as {a.get('storage_type')} in {ra} and {b.get('storage_type')} in {rb}, so NCI's "
                              "merge code, which matches the same name and format, wouldn't treat them as one.")
                unlisted = [w for w in unlisted if w != "storage type"]
            if unlisted:
                quotes.append("Also different: " + ", ".join(unlisted) + ".")
            extra = (spec.get("link_notes") or {}).get(key, {}).get(f"{ra}->{rb}")
            if extra:
                quotes.append(" ".join(extra.split()))
            if a["name"] != b["name"]:
                relations.append("renamed")
            note = ("NCI's merge code matches HINTS variables that have the same name and format. " + (
                "Same question text, label (without its item number), universe, and valid codes and labels in both "
                "cycles; missing codes differ at most in wording or occurrence." + (" " + " ".join(quotes) if quotes else "")
                if not why else
                "The documentation differs, so this says NCI kept the name and what changed, not that the two can "
                "be combined. " + " ".join(quotes)))
            links.append({
                "from": {"release": ra, "name": a["name"]}, "to": {"release": rb, "name": b["name"]},
                "relations": relations,
                "origin": {"origin": "rule", "rule": "hints_same_name", "rule_version": RULE_VERSION,
                           "source": source, "note": note},
                "evidence": [{"citation": citation, "quote": QUOTE}],
            })
            n += 1
        counts.append(f"- {ra} -> {rb}: {len(common)} names in both, {n} linked, "
                      f"{len(candidates[(ra, rb)])} not linked; {len(set(recs[ra]) - set(recs[rb]))} only in {ra}, "
                      f"{len(set(recs[rb]) - set(recs[ra]))} only in {rb}")
    with open(META / "links.jsonl", "w", encoding="utf-8") as f:
        for link in links:
            f.write(json.dumps(link, ensure_ascii=False) + "\n")
    lines = ["# Links report: hints", "", "Generated by `build/build_links.py`. Do not edit.", "", *counts, "",
             "## Same name, not linked", "",
             "Identifiers, and pairs whose only difference has no link relation (storage type, notes).", ""]
    for (ra, rb), items in candidates.items():
        by = collections.Counter(tuple(w) for _, w in items)
        lines += [f"### {ra} -> {rb}", "", *[f"- {', '.join(k)}: {n}" for k, n in by.most_common()], "",
                  "Names: " + ", ".join(f"`{name}`" for name, _ in items), ""]
    (ROOT / "build" / "links_report.md").write_text("\n".join(lines))
    print(f"{len(links)} links; see build/links_report.md")


if __name__ == "__main__":
    main()
