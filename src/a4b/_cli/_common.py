"""Shared constants and helpers for `a4b.cli` subcommands."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Callable

FETCH_FIGURES_HELP = "Download the figure images of an open-access paper into a folder outside any repository"
NOT_A_0_2_PHENOTYPE_ID = "not_a_format_0_2_phenotype_id"

CommandSpec = tuple[Callable[[Any], Any], Callable[[Any], int]]


def _listed_curies() -> list[str]:
    from a4b.diseases import load_disease_curies

    return load_disease_curies(".")


def _review_paper_dir(paper: str, papers_root: str) -> Path:
    if re.fullmatch(r"PMC[0-9]{1,12}", paper):
        return Path(papers_root) / paper[:7] / paper
    return Path(paper)
