"""Version 0.2 entries as the map reads them: checked by a4b.schema_v02, then each claim put into one normal form.

Nothing here changes a stored entry. Every function works on a copy, and every change is recorded as
``{kind, field, from, to}`` so that ``report`` can count the changes by kind and name each claim.

What is put into one form (the kinds of ``NORMALISED``):

- ``stat_key``: a statistic written under another spelling of a defined key (``STAT_KEY_ALIASES``) moves to that key,
  and its value to the key's form. A threshold is never read as the claim's p value, and stars are never turned
  into a p value.
- ``difference_or_association``: a signed association with a ``two_group`` comparison becomes ``differs_between``
  (``not_associated_with`` when the direction is null), and ``differs_between`` with a ``continuous`` or a
  ``survival`` comparison becomes the association predicate of its direction. With any other comparison the
  predicate stays as written.
- ``association_order``: in an association with a ``continuous`` comparison the two things go in alphabetical order
  of their labels, ignoring case, a measured outcome by the label of what it measures.
- ``enrichment_direction``: ``enriched_in`` with direction ``increase`` becomes ``present``, which in the normal
  form says enriched in the set or toward the group of interest, for either kind of test. ``decrease`` stays.
- ``predicts_direction``: ``predicts`` with a number recorded under ``auc`` or ``c_index`` takes direction
  ``present``, unless its direction is ``null``.
- ``significance``: when a raw and an adjusted p value are both recorded, ``significant``, ``nominal`` or
  ``not_significant`` is computed from the two at ``ALPHA``. A relation that leaves the answer open (p above 0.01,
  p below 0.2) changes nothing, and neither does a p value written under two spellings.
- ``claim_type``: a result claim is ``quantitative_result`` when its statistics hold a number that belongs to the
  claim, at any depth (an interval, a list, the values of each arm), and ``qualitative_result`` otherwise. A
  threshold, stars or a flag under any spelling, a bound (``_at_most``) and a value that cannot be read are not
  numbers of the claim.

What is counted and left as written (``NOT_NORMALISED``): ``stat_key_conflict``, two spellings of one statistic on
one claim, and ``stat_value_unreadable``, a value under another spelling, or under ``p_value`` or ``p_adjust``, that
cannot be read (a p value below 0 or above 1 among them). A value left as written decides no significance.

``claim_key`` says what a claim compared: its two things, its comparison, its conditions and its context, without
the sign or the significance of the result, which are evidence within the key. The context is the content of the
claim's context (``context_signature``), not its ``context_id``, so claims of two papers can share a key. Labels of
unresolved things and of comparators are compared as written.
"""

from __future__ import annotations

import collections
import copy
import json
from pathlib import Path
import re
from typing import Any

from a4b.schema_v02 import (
    ENTRY_FILES, association_key, check_uniform_schema_version, fixed_list,
    is_method_performance_claim, qualified_id, safe_yaml_load, upgrade_v02_to_v03, upgrade_v03_to_v04,
    validate_entry_docs,
)

_UNSET = object()

VERSIONS = ("0.1", "0.2", "0.3", "0.4")
CURRENT_VERSIONS = ("0.2", "0.3", "0.4")
ALPHA = 0.05
STAT_KEY_ALIASES = {
    "p": "p_value", "nominal_p_value": "p_value",
    "adjusted_p_value": "p_adjust", "p_value_adjusted": "p_adjust", "padj": "p_adjust", "p_adjusted_bh": "p_adjust",
    "fdr": "p_adjust", "q_value": "p_adjust",
    "p_threshold": "threshold_p", "p_value_threshold": "threshold_p",
    "figure_stars": "stars",
}
NOT_OF_THE_CLAIM = ("stars", "threshold_p", "read_from_figure", "approximate")
NORMALISED = ("stat_key", "difference_or_association", "association_order", "enrichment_direction",
              "predicts_direction", "significance", "claim_type")
NOT_NORMALISED = ("stat_key_conflict", "stat_value_unreadable")
BY_DIRECTION = {"increase": "positively_associated_with", "decrease": "negatively_associated_with",
                "not_stated": "associated_with", "null": "not_associated_with"}
EFFECT_OF_SOMETHING_APPLIED = ("increases", "decreases", "no_effect_on")
MODEL_WIDE_DELIVERY = ("germline", "systemic")
UNRESOLVED = "UNRESOLVED:"
_P_TEXT = re.compile(r"\s*(<|>|=)?\s*(\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s*")
_RELATIONS = {"<": "below", ">": "above", "=": "equal", None: "equal"}


def entry_version(paper_dir: str | Path, paper_doc: Any = _UNSET) -> str:
    """The schema_version of the entry in paper_dir, from its paper.yaml; an unknown version is an error."""
    path = Path(paper_dir) / "paper.yaml"
    doc = safe_yaml_load(path.read_text(encoding="utf-8")) if paper_doc is _UNSET else paper_doc
    if not isinstance(doc, dict):
        raise ValueError(f"{path}: not a mapping of fields, so it names no schema_version")
    version = doc.get("schema_version")
    if version not in VERSIONS:
        raise ValueError(f"{path}: schema_version {version!r} is not one of {', '.join(VERSIONS)}")
    return version


def check_unique_paper_ids(paper_ids: list[str], root: str | Path) -> None:
    """Raise when two entry folders under root carry one paper_id."""
    twice = sorted(pid for pid, n in collections.Counter(paper_ids).items() if n > 1)
    if twice:
        raise ValueError(f"{root}: paper_id {', '.join(twice)} is carried by more than one entry folder")


def load_entry(
    paper_dir: str | Path,
    reg: Any = None,
    repo_root: Path | None = None,
    paper_doc: Any = _UNSET,
    *,
    skip_validation: bool = False,
) -> dict[str, Any]:
    """The files of one version 0.2 or 0.3 entry, upgraded in memory to 0.3 when stored as 0.2,
    after the full check of a4b.schema_v02 (unless ``skip_validation=True``). Raises on a missing
    file, on mixed schema_version across files, on a path that is not a regular file (a folder,
    a broken link, or a symbolic link), links.yaml included, or on any error of the check."""
    pdir = Path(paper_dir)
    docs = {}
    for name in ENTRY_FILES:
        path = pdir / f"{name}.yaml"
        if path.is_symlink():
            raise ValueError(f"{path} is a symbolic link, so it is not a regular file")
        if path.is_file():
            docs[name] = paper_doc if (name == "paper" and paper_doc is not _UNSET) else safe_yaml_load(
                path.read_text(encoding="utf-8")
            )
        elif path.exists():
            raise ValueError(f"{path} is not a regular file")
        elif name != "links":
            raise FileNotFoundError(f"{path} is missing")
    mixed = check_uniform_schema_version(docs)
    if mixed:
        raise ValueError(f"{pdir}: " + "; ".join(mixed))
    orig_version = docs["paper"].get("schema_version") if isinstance(docs.get("paper"), dict) else None
    if orig_version == "0.2":
        docs = upgrade_v02_to_v03(docs)
    if isinstance(docs.get("paper"), dict) and docs["paper"].get("schema_version") == "0.3":
        docs = upgrade_v03_to_v04(docs)
    if not skip_validation:
        errors = validate_entry_docs(docs, repo_root, reg=reg)
        if errors:
            raise ValueError(f"{pdir} is not a valid version {orig_version} entry ({len(errors)} errors): " + "; ".join(errors[:5]))
    docs["_stored_schema_version"] = str(orig_version) if orig_version is not None else None
    return docs


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _read_p(value: Any) -> Any:
    """A p value in the form the schema defines, a number or {value, relation}, or None when it cannot be read: a p
    value below 0 or above 1, "p < 0" and "p > 1" are not read."""
    if isinstance(value, str):
        m = _P_TEXT.fullmatch(value)
        if not m:
            return None
        number = float(m.group(2))
        value = number if m.group(1) in ("=", None) else {"value": number, "relation": _RELATIONS[m.group(1)]}
    number = value.get("value") if isinstance(value, dict) else value
    if isinstance(value, dict) and (set(value) != {"value", "relation"} or value["relation"] not in _RELATIONS.values()):
        return None
    if isinstance(value, dict) and (number, value["relation"]) in ((0, "below"), (1, "above")):
        return None
    return value if _is_number(number) and 0 <= number <= 1 else None


def _read_stars(value: Any) -> int | None:
    if isinstance(value, str) and value and set(value) == {"*"}:
        value = len(value)
    return value if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 4 else None


_READERS = {"p_value": _read_p, "p_adjust": _read_p, "threshold_p": _read_p, "stars": _read_stars}


def p_below(p: Any, alpha: float = ALPHA) -> bool | None:
    """Whether a recorded p value is below alpha. None when its relation leaves that open: "p < 0.05" is below
    0.05, and "p < 0.2" or "p > 0.01" may be either."""
    value, relation = (p["value"], p["relation"]) if isinstance(p, dict) else (p, "equal")
    if relation == "equal":
        return value < alpha
    if relation == "below":
        return True if value <= alpha else None
    return False if value >= alpha else None


def _sort_label(participant: dict[str, Any]) -> str:
    measured = participant.get("measures")
    return (measured if isinstance(measured, dict) else participant)["label"].casefold()


def _has_number(value: Any) -> bool:
    if isinstance(value, dict):
        return any(_has_number(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_number(v) for v in value)
    return _is_number(value)


def _holds_a_number(stats: dict[str, Any], unreadable: set[str]) -> bool:
    """Whether a number of the claim is recorded: not a threshold, stars or a flag under any spelling, not a bound
    (`_at_most`), and not a value that could not be read."""
    for key, value in stats.items():
        if STAT_KEY_ALIASES.get(key, key) in NOT_OF_THE_CLAIM or str(key).endswith("_at_most") or key in unreadable:
            continue
        if _has_number(value):
            return True
    return False


def normalise_claim(claim: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """A copy of one version 0.2 claim in its normal form, and what was changed to get there."""
    out = copy.deepcopy(claim)
    changes: list[dict[str, Any]] = []

    def put(kind: str, field: str, new: Any) -> None:
        if out[field] != new:
            changes.append({"kind": kind, "field": field, "from": out[field], "to": new})
            out[field] = new

    stats = out.get("reported_stats")
    stats = stats if isinstance(stats, dict) else {}
    spellings: dict[str, list[str]] = {}
    for key in stats:
        if key in STAT_KEY_ALIASES:
            spellings.setdefault(STAT_KEY_ALIASES[key], []).append(key)
    conflicts = {canonical for canonical, keys in spellings.items() if canonical in stats or len(keys) > 1}
    unreadable: set[str] = set()
    for canonical, keys in spellings.items():
        if canonical in conflicts:
            changes.append({"kind": "stat_key_conflict", "field": "reported_stats",
                            "from": sorted(keys + [canonical] * (canonical in stats)), "to": None})
            continue
        value = _READERS[canonical](stats[keys[0]])
        if value is None:
            unreadable.add(keys[0])
            changes.append({"kind": "stat_value_unreadable", "field": "reported_stats",
                            "from": {keys[0]: stats[keys[0]]}, "to": None})
            continue
        changes.append({"kind": "stat_key", "field": "reported_stats", "from": keys[0], "to": canonical})
        del stats[keys[0]]
        stats[canonical] = value
    for canonical in ("p_value", "p_adjust"):
        if canonical not in stats or canonical in spellings:
            continue
        read = _read_p(stats[canonical])
        if read is None:
            conflicts.add(canonical)
            unreadable.add(canonical)
            changes.append({"kind": "stat_value_unreadable", "field": "reported_stats",
                            "from": {canonical: stats[canonical]}, "to": None})
        elif read != stats[canonical]:
            changes.append({"kind": "stat_key", "field": "reported_stats", "from": {canonical: stats[canonical]},
                            "to": {canonical: read}})
            stats[canonical] = read

    association = fixed_list("association_predicates")
    comparison = out.get("comparison")
    compared = comparison.get("type") if isinstance(comparison, dict) else None
    if out["predicate"] in (*association, "differs_between") and out["direction"] in BY_DIRECTION:
        if compared in ("continuous", "survival"):
            put("difference_or_association", "predicate", BY_DIRECTION[out["direction"]])
        elif compared == "two_group":
            put("difference_or_association", "predicate",
                "not_associated_with" if out["direction"] == "null" else "differs_between")

    subject, obj = out["subject"], out["object"]
    if (out["predicate"] in association and compared == "continuous" and "action" not in subject
            and "action" not in obj and _sort_label(obj) < _sort_label(subject)):
        changes.append({"kind": "association_order", "field": "subject", "from": subject["label"], "to": obj["label"]})
        out["subject"], out["object"] = obj, subject

    if out["predicate"] == "enriched_in" and out["direction"] == "increase":
        put("enrichment_direction", "direction", "present")
    if (out["predicate"] == "predicts" and out["direction"] != "null"
            and out.get("claim_type") != "open_question"
            and (_has_number(stats.get("auc")) or _has_number(stats.get("c_index")))):
        put("predicts_direction", "direction", "present")

    if (out.get("significance") in ("significant", "nominal", "not_significant")
            and {"p_value", "p_adjust"} <= set(stats) and not conflicts & {"p_value", "p_adjust"}):
        raw, adjusted = p_below(stats["p_value"]), p_below(stats["p_adjust"])
        if adjusted is True:
            put("significance", "significance", "significant")
        elif raw is False:
            put("significance", "significance", "not_significant")
        elif raw is True and adjusted is False:
            put("significance", "significance", "nominal")

    if out["claim_type"] in fixed_list("result_claim_types"):
        put("claim_type", "claim_type",
            "quantitative_result" if _holds_a_number(stats, unreadable) else "qualitative_result")
    return out, changes


def _ident(participant: dict[str, Any]) -> str:
    return participant.get("id") or participant["label"]


def _disease_values(ctx: dict[str, Any], model: dict[str, Any] | None) -> tuple[Any, list[str]]:
    """The disease the context records for its samples, and the diseases its model stands for; an unresolved
    disease is written UNRESOLVED:<label>."""
    def term(d: dict[str, Any]) -> str:
        return d.get("id") or UNRESOLVED + d["label"]
    state = ctx.get("disease_state")
    return (term(state) if isinstance(state, dict) else state,
            [term(d["disease"]) for d in model["models_disease"]] if model else [])


def context_signature(ctx: dict[str, Any], model: dict[str, Any] | None) -> str:
    """Equal for two contexts, of any papers, with the same species, host, disease (of the sample or of the model),
    tissues, cell types, cell line, model perturbations and model delivery. Sex, age, strain and model_system are
    left out."""
    state, modelled = _disease_values(ctx, model)
    delivery = model["delivery"] if model else {}
    driver = delivery.get("driver", {})
    return json.dumps({
        "taxon": ctx["taxon"], "host_taxon": ctx.get("host_taxon"), "disease": sorted({*modelled, *([state] if state else [])}),
        "anatomy": sorted(_ident(a) for a in ctx["anatomy"]), "cell_type": sorted(_ident(c) for c in ctx["cell_type"]),
        "cell_line": _ident(ctx["cell_line"]) if ctx.get("cell_line") else None,
        "model": sorted([p["action"], _ident(p["entity"]), p.get("detail") or ""] for p in model["perturbations"])
        if model else None,
        "delivery": [delivery.get("mode"), sorted(_ident(x) for x in delivery.get("site", [])), driver.get("label"),
                     sorted(_ident(x) for x in driver.get("cell_type", []))],
    }, sort_keys=True)


def predicate_family(claim: dict[str, Any], repo_root: Path | None = None) -> str:
    """Map a normalised claim's predicate and comparison into its canonical relation family."""
    predicate = claim["predicate"]
    comparison = claim.get("comparison")
    if predicate in (*fixed_list("association_predicates", repo_root), "differs_between"):
        two_group = isinstance(comparison, dict) and comparison.get("type") == "two_group"
        return "differs_between" if two_group else "associated_with"
    if predicate in EFFECT_OF_SOMETHING_APPLIED:
        return "effect_on"
    return predicate


def claim_key(claim: dict[str, Any], context: str, repo_root: Path | None = None) -> str:
    """What a normalised claim compared, in the context given by its signature. A difference between groups, an
    association and the effect of something applied each have one key whatever the sign of the result."""
    return association_key(
        {**claim, "predicate": predicate_family(claim, repo_root), "context_id": context},
        repo_root,
    )


def read_entry(
    paper_dir: str | Path,
    reg: Any = None,
    repo_root: Path | None = None,
    paper_doc: Any = _UNSET,
    *,
    skip_validation: bool = False,
) -> dict[str, Any]:
    """One checked version 0.2 entry with, for each claim, its normal form, its key and what was changed."""
    docs = load_entry(paper_dir, reg, repo_root, paper_doc=paper_doc, skip_validation=skip_validation)
    paper_id = docs["paper"]["paper_id"]
    models = {m["model_id"]: m for m in docs["experiments"]["models"]}
    contexts = {c["context_id"]: c for c in docs["experiments"]["contexts"]}
    signatures = {cid: context_signature(c, models.get(c.get("model_id"))) for cid, c in contexts.items()}
    claims = []
    method_performance_claims = []
    for stored in docs["claims"]["claims"]:
        if is_method_performance_claim(stored):
            method_performance_claims.append({
                "claim_id": qualified_id(paper_id, stored["claim_id"]),
                "stored": stored,
            })
            continue
        normal, changes = normalise_claim(stored)
        claims.append({"claim_id": qualified_id(paper_id, stored["claim_id"]), "stored": stored, "normal": normal,
                       "key": claim_key(normal, signatures[normal["context_id"]]), "changes": changes})
    links = [{**lk, "claim_id": qualified_id(paper_id, lk["claim_id"])} for lk in docs.get("links", {}).get("links", [])]
    return {"paper_id": paper_id, "dir": str(paper_dir), "paper": docs["paper"],
            "stored_schema_version": docs.get("_stored_schema_version"), "models": models,
            "contexts": contexts, "experiments": docs["experiments"]["experiments"], "claims": claims,
            "method_performance_claims": method_performance_claims, "links": links}


def _label_of(participant: dict[str, Any]) -> str:
    measured = participant.get("measures")
    return f"{participant['label']} of {_label_of(measured)}" if isinstance(measured, dict) else participant["label"]


def term_of(participant: dict[str, Any]) -> str:
    """The identifier of a participant, or of the thing a perturbation acts on; UNRESOLVED:<label> without one, with
    what a measured outcome measures (UNRESOLVED:IC50 of <drug>)."""
    entity = participant["entity"] if "action" in participant else participant
    return entity.get("id") or UNRESOLVED + _label_of(entity)


def _view_participant(participant: dict[str, Any]) -> dict[str, Any]:
    if "action" in participant:
        return {"type": "perturbation", "kind": participant["action"], "target": term_of(participant)}
    return {"type": participant["kind"], "id": term_of(participant)}


def view_from_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Convert an entry returned by `read_entry` into the shape the disease view reads."""
    association = fixed_list("association_predicates")
    contexts = {}
    for cid, c in entry["contexts"].items():
        model = entry["models"].get(c.get("model_id"))
        state, modelled = _disease_values(c, model)
        contexts[cid] = {"context_id": cid, "taxon": c["taxon"], "model_system": c["model_system"],
                         "age_or_stage": c["age_or_stage"], "anatomy": [term_of(a) for a in c["anatomy"]],
                         "cell_type": [term_of(t) for t in c["cell_type"]], "disease_state": state,
                         "models_disease": modelled, "model_delivery": model["delivery"]["mode"] if model else None}
    experiments = {}
    for x in entry["experiments"]:
        variable = x.get("variable")
        if variable is not None:
            model = entry["models"].get(entry["contexts"][x["context_id"]].get("model_id"))
            delivery = variable.get("delivery") or model["delivery"]
            variable = {**variable, "method": delivery["mode"]}
        experiments[x["experiment_id"]] = {**x, "variable": variable}
    claims = []
    for item in entry["claims"]:
        normal = item["normal"]
        comparison = normal.get("comparison")
        subject, obj = normal["subject"], normal["object"]
        if (normal["predicate"] in association and "action" in obj and "action" not in subject
                and not (isinstance(comparison, dict) and comparison.get("type") == "two_group")):
            subject, obj = obj, subject
        claims.append({
            "claim_id": item["claim_id"], "subject": _view_participant(subject),
            "predicate": normal["predicate"],
            "object": {**_view_participant(obj), "id": term_of(obj)},
            "direction": normal["direction"], "context_id": normal["context_id"], "backed_by": normal["backed_by"],
            "locator": normal["locator"], "significance": normal.get("significance"), "key": item["key"],
            "either_order": normal["predicate"] in association
            and not (isinstance(comparison, dict) and comparison.get("type") == "two_group"),
            **{k: normal[k] for k in ("claim_type", "asserted_strength", "author_certainty")},
        })
    return {"paper_id": entry["paper_id"], "dir": entry["dir"], "contexts": contexts, "experiments": experiments,
            "claims": claims, "method_performance_claims": entry["method_performance_claims"], "links": entry["links"],
            "changes": [(entry["paper_id"], item["claim_id"], item["changes"]) for item in entry["claims"]]}


def view_entry(paper_dir: str | Path, reg: Any = None, repo_root: Path | None = None) -> dict[str, Any]:
    """One version 0.2 entry in the shape the disease view reads, built from the normal form of each claim.

    A perturbation is {type: perturbation, kind: <action>, target}, any other participant {type: <kind>, id}, and a
    thing with no identifier is UNRESOLVED:<label>. An object always has an id, the target's when it is a perturbation.
    An association whose two things may be written in either order (either_order) and whose object alone is a
    perturbation is read with the perturbation as its subject. A context carries the disease of its samples (disease_state),
    the diseases of its model (models_disease) and the model's delivery mode. An experiment's variable carries its
    delivery mode as its method. qualifiers are not carried: conditions, comparison and form are in the claim's key.
    """
    return view_from_entry(read_entry(paper_dir, reg, repo_root))


def report(changes: list[tuple[str, str, list[dict[str, Any]]]]) -> dict[str, Any]:
    """Counts by kind over (paper_id, claim_id, changes), one item for every version 0.2 claim read, and each
    claim that was changed or holds something left as written."""
    counts = collections.Counter(c["kind"] for _, _, found in changes for c in found)
    return {
        "n_claims_read": len(changes),
        "n_claims_normalised": sum(any(c["kind"] in NORMALISED for c in found) for _, _, found in changes),
        "normalised": {kind: counts[kind] for kind in NORMALISED},
        "not_normalised": {kind: counts[kind] for kind in NOT_NORMALISED},
        "claims": [{"paper_id": paper_id, "claim_id": claim_id, "changes": found}
                   for paper_id, claim_id, found in changes if found],
    }
