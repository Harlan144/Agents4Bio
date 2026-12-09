#!/usr/bin/env python3
"""Convert one version 0.1 paper entry to version 0.2.

  migrate_v0_1_to_v0_2.py --in-dir PAPER_DIR --out-dir NEW_DIR

Reads paper.yaml, experiments.yaml, claims.yaml and, when present, links.yaml from PAPER_DIR, which must be
valid version 0.1. Writes the version 0.2 files and migration_report.json to NEW_DIR, which must be empty or
absent and must not be PAPER_DIR or inside it. Nothing is written unless the output validates as version 0.2.

A value that version 0.1 does not hold is never guessed. It is written as the schema's migration marker, the
paper is marked migrated_from "0.1", and the report lists the field by record with the version 0.1 value and
the reason (status "unknown"). The report also lists v0.1 values that were not carried into a v0.2 field
(status "not_carried"; qualifiers stay in qualifiers and are never turned into conditions, a comparison or a
form), and values carried over that a reader should check (status "review"). The report sits beside the yaml
files; move it out before the folder goes under papers/, since the paper check refuses files it does not know.
The output is validated as the migration's own (allow_migration_markers=True); a contributor's entry may never
hold the marker or migrated_from.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import sys
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import allowed_directions, fixed_list, migration_marker, upgrade_v02_to_v03, upgrade_v03_to_v04, validate_entry_docs  # noqa: E402
from a4b.schema_validator import load_and_validate  # noqa: E402

UNKNOWN = migration_marker(REPO_ROOT)
ACTIONS = set(fixed_list("action", REPO_ROOT))
RESULT_TYPES = set(fixed_list("result_claim_types", REPO_ROOT))
EFFECT_PREDICATES = set(fixed_list("effect_predicates", REPO_ROOT))
RESERVED_QUALIFIER_KEYS = set(fixed_list("reserved_qualifier_keys", REPO_ROOT))
UNRESOLVED = "UNRESOLVED:"
PENDING = "PENDING:"

ACTION_SYNONYMS = {"drug": "treatment"}
KIND_BY_V01_TYPE = {
    t: t for t in (
        "chemical", "disease", "cell_type", "anatomy", "organism", "gene_set", "pathway_or_process", "protein",
        "rna", "complex", "variant", "cell_line", "exposure",
    )
} | {"pathway": "pathway_or_process", "process": "pathway_or_process", "disease_state": "disease"}
AMBIGUOUS_V01_TYPES = {
    "gene": "v0.1 type 'gene' was used for genes, transcripts and proteins; v0.2 kind is gene, rna or protein by what was read",
    "phenotype": "v0.1 type 'phenotype' covers both v0.2 kinds phenotype and measured_outcome",
}
KIND_BY_PREFIX = {
    "CHEBI": "chemical", "MONDO": "disease", "MP": "phenotype", "CL": "cell_type", "UBERON": "anatomy",
    "NCBITaxon": "organism",
}
ONTOLOGY_PREFIXES = set(KIND_BY_PREFIX) | {"OBI", "EFO"}
NO_ID_KINDS = {"complex", "variant", "cell_line", "exposure", "pathway_or_process", "measured_outcome", "other"}
TAXON_RE = re.compile(r"^NCBITaxon:[0-9]+$")
ID_RE = {
    "chemical": re.compile(r"^CHEBI:[0-9]+$"),
    "disease": re.compile(r"^MONDO:[0-9]{7}$"),
    "phenotype": re.compile(r"^MP:[0-9]{7}$"),
    "cell_type": re.compile(r"^CL:[0-9]{7}$"),
    "anatomy": re.compile(r"^UBERON:[0-9]{7}$"),
    "organism": TAXON_RE,
}
GENERAL_ID_RE = re.compile(r"^(?!(UNRESOLVED|PENDING):)\S+$")
TERM_RE = {"anatomy": ID_RE["anatomy"], "cell_type": ID_RE["cell_type"]}
MULTI_TERM_RE = re.compile(r"\band\b|,|/|;")
CELL_LINE_PANEL_RE = re.compile(r"^\s*panel\s*:|,|;|\band\b", re.IGNORECASE)
MODIFICATION_RE = re.compile(r"phospho|ubiquitin|sumoyl|hydroxyl|acetyl|glycosyl|methyl|cleav", re.IGNORECASE)
COMPOUND_FIELDS = {"anatomy", "cell_type", "cell_line"}

Rec = tuple[str, str]


class MigrationError(Exception):
    pass


class Report:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def add(self, record: str, rid: str, field: str, status: str, v0_1: Any, reason: str) -> None:
        self.items.append({"record": record, "id": rid, "field": field, "status": status, "v0_1": v0_1, "reason": reason})

    def as_dict(self, paper_id: str) -> dict[str, Any]:
        counts = Counter(i["status"] for i in self.items)
        records: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for item in self.items:
            records.setdefault(item["record"], {}).setdefault(item["id"], []).append(
                {k: item[k] for k in ("field", "status", "v0_1", "reason")}
            )
        return {
            "paper_id": paper_id,
            "from_version": "0.1",
            "to_version": "0.2",
            "marker": UNKNOWN,
            "counts": {s: counts.get(s, 0) for s in ("unknown", "not_carried", "review")},
            "compound_participants": sum(
                1 for i in self.items if i["status"] == "review" and i["field"] in COMPOUND_FIELDS
            ),
            "not_derived": [
                "models: version 0.1 has no model record; none were created, and no context names a model",
                "conditions: version 0.1 has none; qualifiers stay in qualifiers and are listed as not_carried",
            ],
            "records": records,
        }


def _prefix(term_id: str) -> str:
    return term_id.split(":", 1)[0] if ":" in term_id else ""


def _id_fits(kind: str, term_id: str | None) -> bool:
    if term_id is None:
        return True
    if not GENERAL_ID_RE.match(term_id):
        return False
    if kind in NO_ID_KINDS or kind == "gene_set":  # a gene set's id needs its source, which v0.1 does not hold
        return False
    if kind in ("gene", "rna", "protein"):
        return _prefix(term_id) not in ONTOLOGY_PREFIXES
    if kind in ID_RE:
        return bool(ID_RE[kind].match(term_id))
    prefix_kind = KIND_BY_PREFIX.get(_prefix(term_id))
    if prefix_kind is not None:
        return bool(ID_RE[prefix_kind].match(term_id))
    return True


def entity_from(
    v01_type: str | None, raw_id: Any, field: str, rec: Rec, report: Report, taxon: str | None, reg: Registry
) -> dict[str, Any]:
    """taxon is the species of the record's context when it is known and the context has no host."""
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise MigrationError(f"{rec[0]} {rec[1]}: {field} has no identifier in version 0.1")
    if raw_id.startswith(UNRESOLVED):
        term_id, label = None, raw_id[len(UNRESOLVED):].strip()
        if not label:
            raise MigrationError(f"{rec[0]} {rec[1]}: {field} is UNRESOLVED with no words")
    elif raw_id.startswith(PENDING):
        term_id = None
        label = raw_id[len(PENDING):].strip() or raw_id
        report.add(*rec, f"{field}.id", "not_carried", raw_id,
                   "v0.2 forbids PENDING: identifiers; carried as unresolved label")
    elif re.search(r"\s", raw_id):
        term_id, label = None, raw_id.strip()
        report.add(*rec, f"{field}.label", "review", raw_id,
                   "v0.1 held free text where an identifier belongs; carried as the label of an unresolved participant")
    else:
        term_id, label = raw_id, UNKNOWN

    kind, reason = UNKNOWN, ""
    if v01_type in KIND_BY_V01_TYPE:
        kind = KIND_BY_V01_TYPE[v01_type]
    elif (
        term_id is not None
        and _prefix(term_id) in KIND_BY_PREFIX
        and v01_type in (None, *AMBIGUOUS_V01_TYPES)
        and ID_RE[KIND_BY_PREFIX[_prefix(term_id)]].match(term_id)
    ):
        kind = KIND_BY_PREFIX[_prefix(term_id)]
    elif v01_type in AMBIGUOUS_V01_TYPES:
        reason = AMBIGUOUS_V01_TYPES[v01_type]
    elif v01_type is None:
        reason = "a perturbation target's kind cannot be told from its identifier alone"
    else:
        reason = f"v0.1 type {v01_type!r} has no single v0.2 kind"

    term = reg.get(term_id) if term_id is not None else None
    other_species = (
        term is not None and term["type"] == "gene" and taxon is not None and term.get("taxon") not in (None, taxon)
    )
    if term_id is not None and not _id_fits(kind, term_id):
        report.add(*rec, f"{field}.id", "not_carried", term_id,
                   f"v0.1 identifier {term_id!r} does not fit v0.2 kind {kind!r}; carried as unresolved label")
        label = term_id
        term_id = None
    elif other_species:
        report.add(*rec, f"{field}.id", "not_carried", term_id,
                   f"v0.1 gene identifier of {term['taxon']} in a context of {taxon}; v0.2 gives a participant its "
                   "own taxon only where the context has a host_taxon, which v0.1 does not record; carried as "
                   "unresolved label")
        label = term_id
        term_id = None
    elif term_id is not None:
        report.add(*rec, f"{field}.label", "unknown", raw_id,
                   "version 0.1 does not record the label as the paper wrote it")

    if kind == UNKNOWN:
        report.add(*rec, f"{field}.kind", "unknown", v01_type, reason)
    out: dict[str, Any] = {"kind": kind, "label": label}
    if term_id is not None:
        out["id"] = term_id
    if kind == "gene_set":
        out["defined_as"] = UNKNOWN
        report.add(*rec, f"{field}.defined_as", "unknown", None,
                   "version 0.1 does not record how the paper defines a gene set")
    return out


def action_from(v01_kind: Any, field: str, rec: Rec, report: Report) -> str:
    action = v01_kind.lower() if isinstance(v01_kind, str) else None
    action = ACTION_SYNONYMS.get(action, action)
    if action in ACTIONS:
        return action
    report.add(*rec, field, "unknown", v01_kind, "the v0.1 perturbation kind is not one of the v0.2 actions")
    return UNKNOWN


def mutation_detail(pert: dict[str, Any], field: str, rec: Rec, report: Report) -> None:
    if pert["action"] == "mutation" and "detail" not in pert:
        pert["detail"] = UNKNOWN
        report.add(*rec, f"{field}.detail", "unknown", None,
                   "v0.2 requires the detail of a mutation the experimenter made; version 0.1 does not record it")


def participant_from(
    obj: dict[str, Any], field: str, rec: Rec, report: Report, taxon: str | None, reg: Registry
) -> dict[str, Any]:
    if obj.get("type") == "perturbation":
        known = {"type", "kind", "target"}
        out: dict[str, Any] = {
            "action": action_from(obj.get("kind"), f"{field}.action", rec, report),
            "entity": entity_from(None, obj.get("target"), f"{field}.entity", rec, report, taxon, reg),
        }
        detail = obj.get("detail")
        if isinstance(detail, str) and detail.strip():
            out["detail"] = detail.strip()
            known.add("detail")
        mutation_detail(out, field, rec, report)
    else:
        known = {"type", "id"}
        out = entity_from(obj.get("type"), obj.get("id"), field, rec, report, taxon, reg)
    for key in sorted(set(obj) - known):
        report.add(*rec, f"{field}.{key}", "not_carried", obj[key], "no place for this key in a v0.2 participant")
    return out


def term_participants(value: Any, kind: str, field: str, rec: Rec, report: Report) -> list[dict[str, Any]]:
    if value in (None, ""):
        return []
    if isinstance(value, str) and value.startswith(UNRESOLVED) and value[len(UNRESOLVED):].strip():
        label = value[len(UNRESOLVED):].strip()
        if MULTI_TERM_RE.search(label):
            report.add(*rec, field, "review", value,
                       f"compound v0.1 {kind} label carried as one participant; check whether it should be split")
        return [{"kind": kind, "label": label}]
    if isinstance(value, str) and TERM_RE[kind].match(value):
        report.add(*rec, f"{field}.label", "unknown", value,
                   "version 0.1 does not record the label as the paper wrote it")
        return [{"kind": kind, "id": value, "label": UNKNOWN}]
    report.add(*rec, field, "not_carried", value, f"not an identifier a v0.2 {kind} participant accepts")
    return []


def migrate_paper(paper: dict[str, Any], report: Report) -> dict[str, Any]:
    out: dict[str, Any] = {"schema_version": "0.2"}
    for key, value in paper.items():
        if key == "schema_version":
            continue
        out[key] = value
        if key == "paper_id":
            out["kind"] = UNKNOWN
    out["migrated_from"] = "0.1"
    report.add("paper", paper["paper_id"], "kind", "unknown", None, "version 0.1 does not record the kind of paper")
    return out


def migrate_context(ctx: dict[str, Any], report: Report) -> dict[str, Any]:
    rec = ("contexts", ctx["context_id"])
    out: dict[str, Any] = {}
    for key, value in ctx.items():
        if key in ("anatomy", "cell_type"):
            out[key] = term_participants(value, key, key, rec, report)
        elif key == "cell_line":
            if isinstance(value, str):
                text = (value[len(UNRESOLVED):] if value.startswith(UNRESOLVED) else value).strip()
                if text:
                    out[key] = {"kind": "cell_line", "label": text}
                    if CELL_LINE_PANEL_RE.search(text):
                        report.add(*rec, "cell_line", "review", value,
                                   "v0.1 cell_line appears to list multiple cell lines; check whether contexts should be split")
                elif value:
                    report.add(*rec, "cell_line", "not_carried", value, "v0.1 cell_line has no label text")
            elif value is not None:
                report.add(*rec, "cell_line", "not_carried", value, "v0.1 cell_line is not a string")
        elif key in ("taxon", "host_taxon"):
            if isinstance(value, str) and TAXON_RE.match(value):
                out[key] = value
            else:
                out[key] = UNKNOWN
                report.add(*rec, key, "unknown", value, "not an NCBI Taxonomy identifier")
        elif key == "disease_state":
            if value in (None, "healthy"):
                out[key] = value
            else:
                out[key] = UNKNOWN
                report.add(*rec, key, "unknown", value,
                           "v0.1 disease_state mixed 'a model of D' with 'the sample has D'; v0.2 means only the latter")
        else:
            out[key] = value
    out.setdefault("cell_type", [])
    return out


def migrate_experiment(exp: dict[str, Any], report: Report, taxon: str | None, reg: Registry) -> dict[str, Any]:
    rec = ("experiments", exp["experiment_id"])
    out = dict(exp)
    var = out.pop("variable", None)
    if var is None:
        return out
    if not var.get("target"):
        report.add(*rec, "variable", "not_carried", var, "a v0.2 variable needs an entity and v0.1 names no target")
        return out
    new_var: dict[str, Any] = {
        "action": action_from(var.get("kind"), "variable.action", rec, report),
        "entity": entity_from(None, var["target"], "variable.entity", rec, report, taxon, reg),
    }
    handled = {"kind", "target", "dose", "duration"}
    detail = var.get("detail")
    if isinstance(detail, str) and detail.strip():
        new_var["detail"] = detail.strip()
        handled.add("detail")
    mutation_detail(new_var, "variable", rec, report)
    for old_key, new_key in (("dose", "dose"), ("duration", "time")):
        if var.get(old_key) not in (None, ""):
            new_var[new_key] = {"label": str(var[old_key])}
    new_var["delivery"] = {"mode": UNKNOWN}
    report.add(*rec, "variable.delivery.mode", "unknown", None, "version 0.1 has no structured delivery")
    for key in sorted(set(var) - handled):
        report.add(*rec, f"variable.{key}", "not_carried", var[key], "no place for this key in a v0.2 variable")
    return {k: (new_var if k == "variable" else out[k]) for k in exp}


def migrate_claim(claim: dict[str, Any], report: Report, taxon: str | None, reg: Registry) -> dict[str, Any]:
    rec = ("claims", claim["claim_id"])
    out: dict[str, Any] = {}
    for key, value in claim.items():
        if key in ("subject", "object"):
            out[key] = participant_from(value, key, rec, report, taxon, reg)
        elif key == "qualifiers":
            kept = {}
            for qkey, qval in (value or {}).items():
                if str(qkey).casefold() in RESERVED_QUALIFIER_KEYS:
                    report.add(*rec, f"qualifiers.{qkey}", "not_carried", qval,
                               "v0.2 qualifiers never hold this key, which has its own field (Writing Rule 16); "
                               "not turned into that field, and kept only in this report")
                else:
                    kept[qkey] = qval
                    report.add(*rec, f"qualifiers.{qkey}", "not_carried", qval,
                               "kept in qualifiers; not turned into a condition, a comparison or a form")
            if kept:
                out[key] = kept
        elif key == "direction":
            allowed = allowed_directions(claim["predicate"], REPO_ROOT)
            if allowed is not None and value not in allowed:
                out[key] = UNKNOWN
                report.add(*rec, "direction", "unknown", value,
                           f"v0.1 direction {value!r} does not fit predicate {claim['predicate']!r} "
                           f"(v0.2 allows {', '.join(sorted(allowed))}); which of the two is wrong is not recorded")
            else:
                out[key] = value
        else:
            out[key] = value
    obj = claim["object"]
    mods = {k: v for k, v in (claim.get("qualifiers") or {}).items() if isinstance(v, str) and MODIFICATION_RE.search(v)}
    if obj.get("type") == "protein" and obj.get("id") and mods:
        out["object"]["form"] = UNKNOWN
        report.add(*rec, "object.form", "unknown", mods,
                   "a v0.1 qualifier names a modification of this protein; the form is not read out of a qualifier")
    marked = ["rests_on"]
    if claim["claim_type"] in RESULT_TYPES:
        marked.append("significance")
        if claim["predicate"] in EFFECT_PREDICATES:
            marked.append("comparison")
    if claim["claim_type"] == "interpretation":
        marked.append("supported_by_claims")
    for field in marked:
        out[field] = UNKNOWN
        report.add(*rec, field, "unknown", None, f"version 0.1 does not record {field}")
    return out


def load_v01(in_dir: Path) -> dict[str, Any]:
    docs: dict[str, Any] = {}
    for name in ("paper", "experiments", "claims", "links"):
        path = in_dir / f"{name}.yaml"
        if not path.exists():
            if name == "links":
                continue
            raise MigrationError(f"missing required input file {path}")
        try:
            docs[name] = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise MigrationError(f"{path} is not valid YAML: {exc}") from exc
        errors = load_and_validate(docs[name], f"{name}.schema.json", REPO_ROOT)
        if errors:
            raise MigrationError(f"{path} is not valid version 0.1:\n  " + "\n  ".join(errors))
    return docs


def _gene_taxon(ctx: dict[str, Any] | None) -> str | None:
    """The species of a context's genes, when v0.1 states it and the context has no host."""
    if ctx is None or ctx.get("host_taxon") or not TAXON_RE.match(str(ctx.get("taxon"))):
        return None
    return ctx["taxon"]


def mark_backing(new: dict[str, Any], report: Report) -> None:
    """A claim backed by no experiment in its own context gets backed_by unknown; the v0.1 list goes in the report."""
    context_of = {e["experiment_id"]: e["context_id"] for e in new["experiments"]["experiments"]}
    for claim in new["claims"]["claims"]:
        backed = claim["backed_by"]
        if all(eid in context_of for eid in backed) and claim["context_id"] not in {context_of[e] for e in backed}:
            claim["backed_by"] = UNKNOWN
            report.add("claims", claim["claim_id"], "backed_by", "unknown", backed,
                       f"v0.1 lists only experiments in other contexts than the claim's {claim['context_id']!r}; "
                       "v0.2 needs at least one in the claim's own context, and which record is wrong is not recorded")


def migrate(docs: dict[str, Any], reg: Registry) -> tuple[dict[str, Any], Report]:
    report = Report()
    exp = docs["experiments"]
    contexts = {c["context_id"]: c for c in exp["contexts"]}
    exp_taxon = {e["experiment_id"]: _gene_taxon(contexts.get(e["context_id"])) for e in exp["experiments"]}
    out = {
        "paper": migrate_paper(docs["paper"], report),
        "experiments": {
            "schema_version": "0.2",
            "paper_id": exp["paper_id"],
            "models": [],
            "contexts": [migrate_context(c, report) for c in exp["contexts"]],
            "experiments": [
                migrate_experiment(e, report, exp_taxon[e["experiment_id"]], reg) for e in exp["experiments"]
            ],
        },
        "claims": {
            "schema_version": "0.2",
            **{k: v for k, v in docs["claims"].items() if k not in ("schema_version", "claims")},
            "claims": [
                migrate_claim(c, report, _gene_taxon(contexts.get(c["context_id"])), reg)
                for c in docs["claims"]["claims"]
            ],
        },
    }
    mark_backing(out, report)
    if "links" in docs:
        out["links"] = {**docs["links"], "schema_version": "0.2"}
    return out, report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--in-dir", required=True, type=Path)
    ap.add_argument("--out-dir", required=True, type=Path)
    args = ap.parse_args(argv)
    in_dir, out_dir = args.in_dir.resolve(), args.out_dir.resolve()

    if not in_dir.is_dir():
        raise SystemExit(f"--in-dir {in_dir} is not a folder")
    if out_dir == in_dir or in_dir in out_dir.parents:
        raise SystemExit("--out-dir must not be the input folder or inside it")
    if out_dir.exists() and any(out_dir.iterdir()):
        raise SystemExit(f"--out-dir {out_dir} is not empty; refusing to overwrite")

    reg = Registry.load(REPO_ROOT)
    try:
        docs = load_v01(in_dir)
        new, report = migrate(docs, reg)
    except MigrationError as exc:
        raise SystemExit(f"migration failed: {exc}")
    errors = validate_entry_docs(upgrade_v03_to_v04(upgrade_v02_to_v03(new)), REPO_ROOT, reg=reg, allow_migration_markers=True)
    if errors:
        raise SystemExit("migrated entry does not validate as version 0.2:\n  " + "\n  ".join(errors))

    out_dir.mkdir(parents=True, exist_ok=True)
    for name, doc in new.items():
        (out_dir / f"{name}.yaml").write_text(
            yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=120), encoding="utf-8"
        )
    summary = report.as_dict(docs["paper"]["paper_id"])
    (out_dir / "migration_report.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8"
    )
    print(f"{summary['paper_id']}: wrote {out_dir}; " + ", ".join(f"{k} {v}" for k, v in summary["counts"].items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
