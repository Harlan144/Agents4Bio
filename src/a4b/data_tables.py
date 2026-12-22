"""Stage 1 tables-only data stage (`data.yaml` v0.1): declarative ingest, canonical fingerprinting,
hostile-input bounds, reproduction receipts, and compile-time verification status (KAN-199)."""

from __future__ import annotations

import ast
from collections.abc import Mapping
import csv
import datetime
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
import gzip
import hashlib
from html.parser import HTMLParser
import http.client
import io
import ipaddress
import json
import keyword
import math
import os
from pathlib import Path
import re
import tempfile
import time
import tokenize
import unicodedata
from typing import Any, Callable
from urllib.parse import quote, unquote, urlparse
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import xml.parsers.expat
import zipfile

import jsonschema
import yaml

from a4b._common import epmc_request_slot, import_datasets_module, read_regular_file
from a4b.paper_text import article_ids
from a4b.yaml_bounds import BoundedSafeLoader, strict_bounded_load
from a4b.registry import Registry, find_repo_root
from a4b.schema_v02 import qualified_id

DATA_SCHEMA_VERSION = "0.1"
USER_AGENT = "Python-urllib/3"
CANONICAL_FORMAT = "a4b_canonical_tsv_v1"
FLOAT_SIGFIGS = 8
CANONICAL_HEADER = "feature_id\teffect_metric\teffect_value\tse\tp_value\tp_adjust\tsource_row_index\n"
CANONICAL_HEADER_WITH_STAT = (
    "feature_id\teffect_metric\teffect_value\tse\tp_value\tp_adjust\t"
    "stat_metric\tz_score\tstat_value\tsource_row_index\n"
)
VALID_EFFECT_METRICS = frozenset({"log2FC", "beta", "odds_ratio", "hazard_ratio", "smd", "corr_r", "other"})
SIGNED_STAT_METRICS = frozenset({
    "t",
    "t_stat",
    "t_statistic",
    "moderated_t",
    "z",
    "z_score",
    "signed_z",
    "wald",
    "wald_stat",
    "wald_z",
    "signed_rank_z",
    "log2fc",
    "logfc",
    "log2_fold_change",
    "effect_size",
    "beta",
    "slope",
    "coef",
    "r",
    "rho",
    "pearson_r",
    "spearman_rho",
    "signed",
})
UNSIGNED_STAT_METRICS = frozenset({
    "chi2",
    "chisq",
    "chi_square",
    "chi_squared",
    "f",
    "f_stat",
    "f_statistic",
    "w",
    "wilcoxon_w",
    "u",
    "mann_whitney_u",
    "h",
    "kruskal_h",
    "kruskal_wallis_h",
    "lr",
    "lrt",
    "likelihood_ratio",
    "neg_log10_p",
    "minus_log10_p",
    "unsigned",
})
Z_SCORE_STAT_METRICS = frozenset({"z", "z_score", "signed_z"})
QUANTITATIVE_COLUMN_KEYS = ("effect_value", "p_value", "p_adjust", "z_score", "stat_value")
P_VALUE_TWO_SIDED_001_Z_CUTOFF = 0.001

# Hostile-input & repository-scale hard caps
MAX_RAW_BYTES = 50 * 1024 * 1024  # 50 MB
MAX_ZIP_MEMBERS = 50
MAX_DECOMPRESSED_BYTES = 200 * 1024 * 1024  # 200 MB
MAX_EXCEL_SHEETS = 50
MAX_TABLE_ROWS = 250_000
MAX_TABLE_COLS = 200
MAX_DATA_YAML_BYTES = 256 * 1024  # 256 KB
MAX_CLAIMS_YAML_BYTES = 2 * 1024 * 1024  # 2 MB
MAX_REPRODUCTION_YAML_BYTES = 4 * 1024  # 4 KB
MAX_REPRODUCTION_FILES = 3
MAX_CLAIM_EVIDENCE_ROWS = 100
MAX_TOP_UNCLAIMED_ROWS = 50
MAX_TOTAL_SLICE_ROWS_PER_PAPER = 500
MAX_REDIRECTS = 3
MAX_SOURCE_XML_BYTES = 4 * 1024 * 1024  # 4 MB
SOURCE_XML_TIMEOUT_S = 45.0
MAX_SUPPLEMENT_ZIP_BYTES = 64 * 1024 * 1024
MAX_SUPPLEMENT_MEMBERS = 100
MAX_SUPPLEMENT_MEMBER_BYTES = 25 * 1024 * 1024
MAX_SUPPLEMENT_TOTAL_BYTES = 100 * 1024 * 1024
SUPPLEMENT_TIMEOUT_S = 120.0
MAX_NOTEBOOK_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_NOTEBOOK_CELLS = 1_000
MAX_NOTEBOOK_CELL_BYTES = 1024 * 1024  # 1 MB
MAX_NOTEBOOK_CELL_TOKENS = 150_000
MAX_NOTEBOOK_HTML_BYTES = 1024 * 1024  # 1 MB
MAX_NOTEBOOK_JSON_DEPTH = 64
MAX_NOTEBOOK_AST_NODES = 1_000_000
MAX_NOTEBOOK_AST_DEPTH = 32
MAX_NOTEBOOK_OUTPUT_TABLES = 50
_GH_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$", re.IGNORECASE)
_GH_OWNER_REPO_SEG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_PRINTABLE_TOKEN_RE = re.compile(r"^[\x21-\x7e]+$")
GITHUB_API_BASE = "https://api.github.com"
MAX_GITHUB_API_BYTES = 4 * 1024 * 1024  # 4 MB
MAX_GITHUB_REF_PAGES = 10
MAX_GITHUB_COMPARE_CALLS = 30
_PANDAS_DIM_FOOTER_RE = re.compile(r"\b([0-9][0-9,]*)\s+rows?\s*[×x]\s*([0-9][0-9,]*)\s+columns?\b", re.IGNORECASE)
_FORBIDDEN_DYNAMIC_CALLS = frozenset({"exec", "eval", "globals", "locals", "vars", "get_ipython"})
_FORBIDDEN_DYNAMIC_NAMES = _FORBIDDEN_DYNAMIC_CALLS | frozenset({"__import__", "__builtins__"})
_FORBIDDEN_REFLECTION_ATTRS = frozenset(
    {
        "user_ns",
        "f_globals",
        "f_locals",
        "f_back",
        "f_builtins",
        "_getframe",
        "currentframe",
        "import_module",
        "__dict__",
        "__globals__",
        "get_ipython",
    }
)
_FORBIDDEN_GETATTR_NAMES = _FORBIDDEN_DYNAMIC_NAMES | _FORBIDDEN_REFLECTION_ATTRS | frozenset({"modules"})
_DISALLOWED_IPYTHON_LINE_MAGICS = frozenset(
    {"run", "store", "load", "reset", "xdel", "debug", "pdb", "macro", "ed", "edit", "exec", "sx", "system", "sc"}
)
_PYTHON_EXEC_LINE_MAGICS = frozenset({"time", "timeit", "prun", "capture", "lprun", "mprun", "memit", "sc"})
_PYTHON_BODY_CELL_MAGICS = frozenset({"time", "timeit", "prun", "capture"})
_SKIP_NON_PYTHON_CELL_MAGICS = frozenset({"bash", "sh", "html", "markdown", "latex", "svg"})
_MUTATING_METHOD_NAMES = frozenset(
    {
        "append",
        "extend",
        "insert",
        "pop",
        "popitem",
        "remove",
        "clear",
        "sort",
        "reverse",
        "update",
        "setdefault",
        "add",
        "discard",
        "intersection_update",
        "difference_update",
        "symmetric_difference_update",
        "fill",
        "resize",
        "put",
        "itemset",
        "setfield",
        "setflags",
        "partition",
        "argpartition",
    }
)
_READONLY_CONTAINER_ATTRS = frozenset(
    {
        "shape",
        "size",
        "ndim",
        "dtype",
        "dtypes",
        "columns",
        "index",
        "empty",
        "nbytes",
        "itemsize",
        "strides",
        "name",
        "hasnans",
        "is_unique",
        "is_monotonic_increasing",
        "is_monotonic_decreasing",
    }
)
_UNBOUND_MUTATOR_TYPES = frozenset({"list", "dict", "set"})
_NUMPY_INPLACE_FIRST_ARG_FUNCS = frozenset(
    {"copyto", "put", "putmask", "place", "fill_diagonal"}
)
_NUMPY_UNARY_OUT_FUNCS = frozenset(
    {
        "abs",
        "absolute",
        "acos",
        "acosh",
        "arccos",
        "arccosh",
        "arcsin",
        "arcsinh",
        "arctan",
        "arctanh",
        "asin",
        "asinh",
        "atan",
        "atanh",
        "bitwise_count",
        "bitwise_invert",
        "bitwise_not",
        "cbrt",
        "ceil",
        "conj",
        "conjugate",
        "cos",
        "cosh",
        "deg2rad",
        "degrees",
        "exp",
        "exp2",
        "expm1",
        "fabs",
        "fix",
        "floor",
        "frexp",
        "invert",
        "isfinite",
        "isinf",
        "isnan",
        "isnat",
        "isneginf",
        "isposinf",
        "log",
        "log2",
        "log10",
        "log1p",
        "logical_not",
        "modf",
        "negative",
        "positive",
        "rad2deg",
        "radians",
        "reciprocal",
        "rint",
        "sign",
        "signbit",
        "sin",
        "sinh",
        "spacing",
        "sqrt",
        "square",
        "tan",
        "tanh",
        "trunc",
    }
)
_NUMPY_BINARY_OUT_FUNCS = frozenset(
    {
        "add",
        "arctan2",
        "atan2",
        "bitwise_and",
        "bitwise_left_shift",
        "bitwise_or",
        "bitwise_right_shift",
        "bitwise_xor",
        "copysign",
        "divide",
        "divmod",
        "equal",
        "float_power",
        "floor_divide",
        "fmax",
        "fmin",
        "fmod",
        "gcd",
        "greater",
        "greater_equal",
        "heaviside",
        "hypot",
        "lcm",
        "ldexp",
        "left_shift",
        "less",
        "less_equal",
        "logaddexp",
        "logaddexp2",
        "logical_and",
        "logical_or",
        "logical_xor",
        "matmul",
        "matvec",
        "maximum",
        "minimum",
        "mod",
        "multiply",
        "nextafter",
        "not_equal",
        "pow",
        "power",
        "remainder",
        "right_shift",
        "subtract",
        "true_divide",
        "vecdot",
        "vecmat",
    }
)
_NUMPY_OUT_ARG_INDEX: dict[str, int] = {
    "all": 2,
    "amax": 2,
    "amin": 2,
    "any": 2,
    "argmax": 2,
    "argmin": 2,
    "around": 2,
    "choose": 2,
    "max": 2,
    "median": 2,
    "min": 2,
    "nanargmax": 2,
    "nanargmin": 2,
    "nanmax": 2,
    "nanmedian": 2,
    "nanmin": 2,
    "outer": 2,
    "ptp": 2,
    "round": 2,
    "stack": 2,
    "clip": 3,
    "compress": 3,
    "cumprod": 3,
    "cumsum": 3,
    "mean": 3,
    "nancumprod": 3,
    "nancumsum": 3,
    "nanmean": 3,
    "nanpercentile": 3,
    "nanprod": 3,
    "nanquantile": 3,
    "nanstd": 3,
    "nansum": 3,
    "nanvar": 3,
    "percentile": 3,
    "prod": 3,
    "quantile": 3,
    "std": 3,
    "sum": 3,
    "take": 3,
    "var": 3,
    "trace": 5,
}
_NDARRAY_METHOD_OUT_ARG_INDEX: dict[str, int] = {
    "all": 1,
    "any": 1,
    "argmax": 1,
    "argmin": 1,
    "choose": 1,
    "max": 1,
    "min": 1,
    "round": 1,
    "clip": 2,
    "compress": 2,
    "cumprod": 2,
    "cumsum": 2,
    "mean": 2,
    "prod": 2,
    "std": 2,
    "sum": 2,
    "take": 2,
    "var": 2,
    "trace": 4,
}
_NUMPY_VIEW_FULL_FUNCS = frozenset(
    f"numpy.{name}"
    for name in (
        "ravel",
        "reshape",
        "squeeze",
        "transpose",
        "swapaxes",
        "moveaxis",
        "rollaxis",
        "atleast_1d",
        "atleast_2d",
        "atleast_3d",
        "broadcast_to",
        "broadcast_arrays",
        "diagonal",
        "flip",
        "fliplr",
        "flipud",
        "rot90",
        "expand_dims",
        "asarray_chkfinite",
        "split",
        "array_split",
        "hsplit",
        "vsplit",
        "dsplit",
        "real",
        "imag",
        "require",
        "asfortranarray",
    )
)
_NDARRAY_VIEW_METHODS = frozenset(
    {"ravel", "reshape", "squeeze", "transpose", "swapaxes", "diagonal"}
)
_CANONICAL_MODULE_ROOTS: dict[str, str] = {
    "np": "numpy",
    "numpy": "numpy",
    "pd": "pandas",
    "pandas": "pandas",
    "copy": "copy",
    "pickle": "pickle",
    "_pickle": "_pickle",
    "cPickle": "cPickle",
    "dill": "dill",
    "cloudpickle": "cloudpickle",
    "joblib": "joblib",
    "torch": "torch",
    "shelve": "shelve",
    "marshal": "marshal",
    "yaml": "yaml",
    "sys": "sys",
    "inspect": "inspect",
    "importlib": "importlib",
    "builtins": "builtins",
}
_DESERIALISER_MODULE_ROOTS = frozenset(
    {
        "pickle",
        "_pickle",
        "cPickle",
        "dill",
        "cloudpickle",
        "shelve",
        "marshal",
        "joblib",
        "torch",
        "yaml",
        "_yaml",
        "ruamel",
    }
)
_DESERIALISER_MODULE_ATTRS = frozenset(
    {
        ("pandas", "read_pickle"),
        ("pandas.io.pickle", "read_pickle"),
        ("pandas.io.pickle", "pickle_compat"),
        ("pandas", "read_hdf"),
        ("pandas", "HDFStore"),
        ("pandas.io.pytables", "read_hdf"),
        ("pandas.io.pytables", "HDFStore"),
        ("torch", "load"),
        ("joblib", "load"),
        ("shelve", "open"),
        ("pickle", "load"),
        ("pickle", "loads"),
        ("pickle", "Unpickler"),
        ("_pickle", "load"),
        ("_pickle", "loads"),
        ("_pickle", "Unpickler"),
        ("cPickle", "load"),
        ("cPickle", "loads"),
        ("cPickle", "Unpickler"),
        ("dill", "load"),
        ("dill", "loads"),
        ("cloudpickle", "load"),
        ("cloudpickle", "loads"),
        ("marshal", "load"),
        ("marshal", "loads"),
        ("yaml", "load"),
        ("yaml", "unsafe_load"),
        ("yaml", "full_load"),
        ("yaml", "load_all"),
    }
)
_DESERIALISER_FULL_FUNCS = frozenset(f"{mod}.{fn}" for mod, fn in _DESERIALISER_MODULE_ATTRS)
_NP_LOAD_FULL_FUNCS = frozenset({"numpy.load", "numpy.lib.npyio.load", "numpy.lib._npyio_impl.load"})
_SAFE_ITER_WRAPPER_BUILTINS = frozenset({"enumerate", "zip", "reversed"})
_NON_PYTHON_LINEBREAK_RE = re.compile(r"[\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")
_PYTHON_LINE_SPLIT_RE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")
RECOMPUTE_REL_TOL = 1e-8
EPMC_REST_BASE = "https://www.ebi.ac.uk/europepmc/webservices/rest"

# Per-kind host allowlists (anti-SSRF)
ALLOWED_HOSTS_BY_REPOSITORY: dict[str, frozenset[str]] = {
    "GEO": frozenset({"ftp.ncbi.nlm.nih.gov", "www.ncbi.nlm.nih.gov"}),
    "ArrayExpress": frozenset({"www.ebi.ac.uk", "ftp.ebi.ac.uk"}),
    "BioStudies": frozenset({"www.ebi.ac.uk", "ftp.ebi.ac.uk"}),
    "Zenodo": frozenset({"zenodo.org"}),
    "Figshare": frozenset({"figshare.com", "ndownloader.figshare.com"}),
    "Dryad": frozenset({"datadryad.org"}),
    "OSF": frozenset({"osf.io", "files.osf.io"}),
    "Mendeley Data": frozenset({"data.mendeley.com"}),
    "GitHub": frozenset({"raw.githubusercontent.com"}),
}

ALLOWED_HOSTS_BY_KIND: dict[str, frozenset[str]] = {
    "pmc_supplement": frozenset({
        "pmc.ncbi.nlm.nih.gov",
        "www.ncbi.nlm.nih.gov",
        "ftp.ncbi.nlm.nih.gov",
        "europepmc.org",
        "pmc-oa-opendata.s3.amazonaws.com",
        "www.ebi.ac.uk",
    }),
    "paper_named_repository": frozenset().union(*ALLOWED_HOSTS_BY_REPOSITORY.values()),
}
_S3_PMC_OA_PATH_RE = re.compile(r"^/(PMC[0-9]{1,12})\.[0-9]+/([A-Za-z0-9][A-Za-z0-9._+-]{0,254})$")
_EPMC_SUPP_REST_PATH_RE = re.compile(r"^/europepmc/webservices/rest/(PMC[0-9]{1,12})/supplementaryFiles$")

VERIFICATION_LABELS: dict[str, str] = {
    "not_yet_reproduced": (
        "Author table — computed by one contributor, not yet reproduced or audited "
        "(confounds and replicate structure not checked)"
    ),
    "reproduced": (
        "Author table — reproduced by an independent contributor, not yet audited "
        "(confounds and replicate structure not checked)"
    ),
    "audited": "Author table — audited by project (confounds and replicate structure not checked)",
    "disputed": "Disputed — reproduction mismatch; quarantined pending review",
}

_CELL_RANGE_RE = re.compile(r"^([A-Z]{1,3})([1-9][0-9]*):([A-Z]{1,3})([1-9][0-9]*)$")
_LOGIN_LOWER_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?$")
_NUM_DOT_RE = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$")
_NUM_COMMA_RE = re.compile(r"^[+-]?(?:[0-9]+(?:,[0-9]*)?|,[0-9]+)(?:[eE][+-]?[0-9]+)?$")
_NON_FINITE_TEXT = frozenset({"nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"})
_MISSING_TEXT = frozenset({"", "na", "n/a", "null", "none", "."})
_NESTED_ARCHIVE_SUFFIXES = (".zip", ".gz", ".tgz", ".tar", ".bz2", ".xz", ".7z", ".rar")
_TRUTHY_FLAG = frozenset({"true", "t", "1", "yes", "y"})

_MONTHS = "(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
_EXCEL_DATE_MANGLED_RE = re.compile(
    rf"^(?:[0-9]{{1,2}}-{_MONTHS}|{_MONTHS}-[0-9]{{1,2}}|"
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[ T]00:00:00)?|"
    r"[0-9]{1,2}/[0-9]{1,2}/[0-9]{2,4})$",
    re.IGNORECASE,
)

EXCLUSION_REASONS = (
    "unmapped_feature",
    "non_finite_effect",
    "non_finite_p",
    "excel_date_mangled_feature",
    "duplicate_feature",
    "parse_error",
)


class DataTableError(ValueError):
    """Base error for Stage 1 declarative table ingest and verification."""


class HostileInputError(DataTableError):
    """Raised when an input table violates hostile-input safety bounds."""


class SourcePolicyError(DataTableError):
    """Raised when a source URI or repository declaration violates allowlist policy."""


class SourceVerificationUnavailable(DataTableError):
    """Raised when Europe PMC or GitHub is temporarily unavailable for source verification."""


class GitHubAuthError(DataTableError):
    """Raised when configured GitHub API credentials are malformed or rejected (HTTP 401)."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


_NoAliasSafeLoader = BoundedSafeLoader


class _StrictDataYamlLoader(BoundedSafeLoader):
    """Bounded SafeLoader that refuses duplicate and unhashable mapping keys."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                if key in mapping:
                    raise yaml.constructor.ConstructorError(
                        "while constructing a mapping",
                        node.start_mark,
                        f"found duplicate key {key!r}",
                        key_node.start_mark,
                    )
            except TypeError as exc:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"unhashable mapping key {key_node.value!r}",
                    key_node.start_mark,
                ) from exc
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def _safe_load_no_aliases(text: str) -> Any:
    if (
        isinstance(text, str)
        and "<<" not in text
        and "!!merge" not in text
        and "\ufeff" not in text
        and not ("?" in text and ("[" in text or "{" in text))
    ):
        return strict_bounded_load(text)
    return yaml.load(text, Loader=_StrictDataYamlLoader)


def _read_regular_file_bounded(path: Path, max_bytes: int, label: str) -> bytes:
    """Stat-before-read a regular non-symlink file, refusing files exceeding `max_bytes` before loading."""
    return read_regular_file(
        path,
        max_bytes=max_bytes,
        label=label,
        os_module=os,
        size_error=lambda size: HostileInputError(
            f"{label} is {size} bytes, exceeding hard cap of {max_bytes} bytes"
            if size is not None
            else f"{label} exceeds hard cap of {max_bytes} bytes"
        ),
    )


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def holder_proof(file_bytes: bytes, holder_id: int) -> str:
    """Proof that a reproducer held the authors' file: sha256(file bytes + LF + decimal GitHub user id)."""
    return _sha256_bytes(file_bytes + b"\n" + str(int(holder_id)).encode("ascii"))


def canonical_json_sha256(obj: Any) -> str:
    """Compute SHA-256 of canonical JSON serialization (sort_keys=True, compact separators, UTF-8)."""
    payload = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return _sha256_bytes(payload)


def format_float_sigfigs(value: float, sigfigs: int = FLOAT_SIGFIGS) -> str:
    """Format a finite float via stdlib Decimal (ROUND_HALF_EVEN) to `sigfigs` significant digits."""
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(float(value)):
        raise DataTableError(f"Cannot format non-finite value: {value!r}")
    fval = float(value)
    if fval == 0.0:
        return "0.0"
    with localcontext() as ctx:
        ctx.prec = max(28, sigfigs + 10)
        ctx.rounding = ROUND_HALF_EVEN
        dec = Decimal(str(fval))
        formatted = format(dec, f".{sigfigs}g")
    # Ensure lowercase exponent and no "-0.0"
    formatted = formatted.replace("E", "e")
    if formatted in {"-0", "-0.0", "0"}:
        return "0.0"
    return formatted


def _normalize_text(text: str) -> str:
    return unicodedata.normalize("NFC", text).strip(" \t\r\n")


def _col_letters_to_index(letters: str) -> int:
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx


def validate_source_uri(
    source_uri: str,
    kind: str,
    repository: str | None = None,
    *,
    paper_id: str | None = None,
    accession: str | None = None,
) -> str:
    """Validate that `source_uri` is HTTPS on an allowlisted host for `kind` (and `repository`)."""
    if not isinstance(source_uri, str) or not source_uri.strip():
        raise SourcePolicyError("source_uri must be a non-empty https:// URL")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in source_uri):
        raise SourcePolicyError("source_uri must not contain whitespace or control characters")
    parsed = urlparse(source_uri)
    if parsed.scheme != "https":
        raise SourcePolicyError(f"source_uri must use https://, got {parsed.scheme!r}")
    if parsed.username or parsed.password or "@" in (parsed.netloc or ""):
        raise SourcePolicyError("source_uri must not contain embedded credentials")
    try:
        port = parsed.port
    except ValueError as exc:
        raise SourcePolicyError(f"Invalid port in source_uri: {exc}") from exc
    if port is not None and port != 443:
        raise SourcePolicyError(f"Non-443 port {port} is refused in source_uri")
    host = (parsed.hostname or "").lower()
    if not host:
        raise SourcePolicyError(f"source_uri has no hostname: {source_uri!r}")
    try:
        ip = ipaddress.ip_address(host)
        raise SourcePolicyError(f"IP-literal hosts are refused ({ip})")
    except ValueError:
        pass
    if kind not in ALLOWED_HOSTS_BY_KIND:
        raise SourcePolicyError(f"Unknown source.kind {kind!r}")
    if kind == "paper_named_repository":
        if not repository or repository not in ALLOWED_HOSTS_BY_REPOSITORY:
            raise SourcePolicyError(
                f"paper_named_repository requires repository in {sorted(ALLOWED_HOSTS_BY_REPOSITORY)}, got {repository!r}"
            )
        allowed = ALLOWED_HOSTS_BY_REPOSITORY[repository]
    else:
        allowed = ALLOWED_HOSTS_BY_KIND[kind]
    if host not in allowed:
        raise SourcePolicyError(
            f"Host {host!r} is not allowlisted for kind={kind!r}"
            + (f" repository={repository!r}" if repository else "")
            + f"; allowed: {sorted(allowed)}"
        )
    if kind == "pmc_supplement" and host in ("pmc-oa-opendata.s3.amazonaws.com", "www.ebi.ac.uk"):
        if (
            "?" in source_uri
            or "#" in source_uri
            or ";" in source_uri
            or parsed.params
            or "%" in parsed.path
            or "\\" in parsed.path
            or unquote(parsed.path) != parsed.path
        ):
            raise SourcePolicyError(
                f"{host} URI must not contain query strings, fragments, path params, escapes, or backslashes: {source_uri!r}"
            )
        if host == "pmc-oa-opendata.s3.amazonaws.com":
            m = _S3_PMC_OA_PATH_RE.fullmatch(parsed.path)
            if m is None:
                raise SourcePolicyError(
                    f"pmc-oa-opendata.s3.amazonaws.com URI must match /PMC<id>.<v>/<filename>: {source_uri!r}"
                )
        else:
            m = _EPMC_SUPP_REST_PATH_RE.fullmatch(parsed.path)
            if m is None:
                raise SourcePolicyError(
                    f"www.ebi.ac.uk URI for pmc_supplement must match /europepmc/webservices/rest/PMC<id>/supplementaryFiles: {source_uri!r}"
                )
        if paper_id is not None and m.group(1) != paper_id:
            raise SourcePolicyError(
                f"source_uri references {m.group(1)!r}, which does not match entry paper_id {paper_id!r}"
            )
    if kind == "paper_named_repository" and host == "raw.githubusercontent.com":
        if (
            "?" in source_uri
            or "#" in source_uri
            or ";" in source_uri
            or parsed.params
            or "%" in parsed.path
            or "\\" in parsed.path
            or unquote(parsed.path) != parsed.path
        ):
            raise SourcePolicyError(
                f"{host} URI must not contain query strings, fragments, path params, escapes, or backslashes: {source_uri!r}"
            )
        if not parsed.path.startswith("/") or parsed.path.endswith("/") or "//" in parsed.path:
            raise SourcePolicyError(
                f"raw.githubusercontent.com URI must not contain empty path segments or trailing slash: {source_uri!r}"
            )
        raw_parts = [seg for seg in parsed.path.split("/") if seg]
        if len(raw_parts) < 4 or any(seg in (".", "..") for seg in raw_parts):
            raise SourcePolicyError(
                f"raw.githubusercontent.com URI must match /<owner>/<repo>/<ref>/<path>: {source_uri!r}"
            )
        if not _GH_COMMIT_SHA_RE.fullmatch(raw_parts[2]):
            raise SourcePolicyError(
                f"raw.githubusercontent.com URI must pin a 40-hex commit SHA (got {raw_parts[2]!r}): {source_uri!r}"
            )
        if accession is not None:
            gh_acc = re.sub(r"^https?://github\.com/", "", str(accession).strip().lower())
            gh_acc = re.sub(r"\.git$", "", gh_acc)
            uri_repo = f"{raw_parts[0]}/{raw_parts[1]}".lower()
            if not gh_acc or uri_repo != gh_acc:
                raise SourcePolicyError(
                    f"raw.githubusercontent.com URI owner/repo {raw_parts[0]}/{raw_parts[1]!r} "
                    f"does not match GitHub accession {accession!r}"
                )
    return source_uri


def _raw_github_parts(source_uri: str) -> tuple[str, str, str]:
    """Return `(owner, repo, sha)` from a validated `raw.githubusercontent.com` URI."""
    parts = [seg for seg in urlparse(source_uri).path.split("/") if seg]
    if len(parts) < 4:
        raise SourcePolicyError(
            f"raw.githubusercontent.com URI must match /<owner>/<repo>/<ref>/<path>: {source_uri!r}"
        )
    return parts[0], parts[1], parts[2]


def _github_api_get_json(
    url: str,
    *,
    deadline: float,
    allow_not_found: bool = False,
    max_bytes: int = MAX_GITHUB_API_BYTES,
    rate_limit_out: list[int] | None = None,
) -> Any:
    """Fetch read-only JSON from `api.github.com` with no redirects, total deadline, and strict 4 MB cap."""
    if not url.startswith(f"{GITHUB_API_BASE}/"):
        raise SourcePolicyError(f"Refusing non-GitHub-API URL: {url!r}")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise SourceVerificationUnavailable(f"GitHub API timed out before requesting {url}")
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    token = (
        os.environ.get("A4B_GITHUB_READ_TOKEN")
        or os.environ.get("GITHUB_READ_TOKEN")
        or os.environ.get("GITHUB_TOKEN")
        or os.environ.get("GH_TOKEN")
        or ""
    ).strip()
    if token:
        if not _PRINTABLE_TOKEN_RE.fullmatch(token):
            raise GitHubAuthError(
                "Configured GitHub token (A4B_GITHUB_READ_TOKEN/GITHUB_READ_TOKEN/GITHUB_TOKEN/GH_TOKEN) "
                "is malformed (must be printable ASCII without spaces)"
            )
        headers["Authorization"] = f"Bearer {token}"
    opener = urllib.request.build_opener(_NoRedirect())
    req = urllib.request.Request(url, headers=headers)
    try:
        with opener.open(req, timeout=max(remaining, 0.01)) as resp:
            if rate_limit_out is not None:
                resp_hdrs = getattr(resp, "headers", None)
                rem_val = resp_hdrs.get("X-RateLimit-Remaining") if resp_hdrs is not None else None
                if rem_val is not None:
                    try:
                        rate_limit_out[:] = [int(str(rem_val).strip())]
                    except ValueError:
                        pass
            raw = _stream_read_bounded(resp, max_bytes, f"GitHub API response for {url}", deadline=deadline)
    except urllib.error.HTTPError as exc:
        try:
            if 300 <= exc.code < 400:
                raise DataTableError(
                    f"GitHub API returned unexpected redirect HTTP {exc.code} for {url} "
                    "(repository may have been renamed or transferred; redirecting is refused and "
                    "contributors cannot substitute the new name because source.accession must match "
                    "the repository name cited in the paper text)"
                ) from None
            if exc.code == 401:
                raise GitHubAuthError(
                    f"GitHub API authentication failed (HTTP 401) for {url}: check configured GitHub token credentials"
                ) from None
            if allow_not_found and exc.code in (404, 422):
                return None
            if exc.code == 429 or exc.code >= 500:
                raise SourceVerificationUnavailable(
                    f"GitHub API temporarily unavailable (HTTP {exc.code})"
                ) from None
            if exc.code == 403:
                hdrs = exc.headers or {}
                rem_hdr = str(hdrs.get("X-RateLimit-Remaining", "")).strip()
                retry_hdr = hdrs.get("Retry-After")
                body_lower = ""
                if exc.fp is not None:
                    try:
                        body_lower = exc.fp.read(4096).decode("utf-8", errors="replace").lower()
                    except OSError:
                        body_lower = ""
                if rem_hdr == "0" or retry_hdr is not None or "rate limit" in body_lower:
                    raise SourceVerificationUnavailable("GitHub API rate limit exceeded (HTTP 403)") from None
                raise DataTableError(f"GitHub API refused request (HTTP 403) for {url}") from None
            raise DataTableError(f"GitHub API returned HTTP {exc.code} for {url}") from None
        finally:
            if exc.fp is not None:
                exc.fp.close()
    except FileNotFoundError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        raise SourceVerificationUnavailable(
            f"GitHub API unreachable: {type(exc).__name__}: {exc}"
        ) from exc
    try:
        return json.loads(raw.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SourceVerificationUnavailable(f"GitHub API returned invalid JSON for {url}: {exc}") from exc


def _github_compare_reaches_commit(
    owner: str,
    repo: str,
    ref_full: str,
    sha_lower: str,
    *,
    deadline: float,
    rate_limit_out: list[int] | None = None,
) -> bool:
    """Return True iff GitHub compare `{ref_full}...{sha}` proves `sha` is identical to or an ancestor of `ref_full`."""
    q_ref = quote(ref_full, safe="")
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/compare/{q_ref}...{sha_lower}"
    try:
        doc = _github_api_get_json(
            url, deadline=deadline, allow_not_found=True, rate_limit_out=rate_limit_out
        )
    except HostileInputError:
        return False
    if doc is None:
        return False
    if not isinstance(doc, dict):
        raise DataTableError(f"GitHub compare API returned unexpected payload for {owner}/{repo}")
    status = doc.get("status")
    ahead_by = doc.get("ahead_by")
    behind_by = doc.get("behind_by")
    if (
        not isinstance(status, str)
        or isinstance(ahead_by, bool)
        or not isinstance(ahead_by, int)
        or isinstance(behind_by, bool)
        or not isinstance(behind_by, int)
    ):
        raise DataTableError(f"GitHub compare API returned malformed status fields for {owner}/{repo}")
    if status not in ("identical", "behind", "ahead", "diverged"):
        raise DataTableError(f"GitHub compare API returned unknown status {status!r} for {owner}/{repo}")
    return (status == "identical" and ahead_by == 0 and behind_by == 0) or (
        status == "behind" and ahead_by == 0 and behind_by > 0
    )


def _list_github_refs(
    owner: str,
    repo: str,
    kind: str,
    *,
    deadline: float,
    rate_limit_out: list[int] | None = None,
) -> tuple[list[tuple[str, str]], bool]:
    """List `(name, commit_sha_lower)` for upstream `branches` or `tags` up to `MAX_GITHUB_REF_PAGES`."""
    refs: list[tuple[str, str]] = []
    truncated = False
    for page in range(1, MAX_GITHUB_REF_PAGES + 1):
        if rate_limit_out and rate_limit_out[0] <= 0:
            raise SourceVerificationUnavailable("GitHub API rate limit exhausted (X-RateLimit-Remaining: 0)")
        url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/{kind}?per_page=100&page={page}"
        items = _github_api_get_json(
            url, deadline=deadline, allow_not_found=False, rate_limit_out=rate_limit_out
        )
        if not isinstance(items, list):
            raise DataTableError(f"GitHub {kind} API returned non-list payload for {owner}/{repo}")
        for entry in items:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str) or not entry["name"]:
                raise DataTableError(f"GitHub {kind} API returned malformed entry for {owner}/{repo}")
            commit_obj = entry.get("commit")
            tip_sha = commit_obj.get("sha") if isinstance(commit_obj, dict) else None
            if not isinstance(tip_sha, str) or not _GH_COMMIT_SHA_RE.fullmatch(tip_sha):
                raise DataTableError(f"GitHub {kind} API returned malformed commit SHA for {owner}/{repo}")
            refs.append((entry["name"], tip_sha.lower()))
        if len(items) < 100:
            break
        if page == MAX_GITHUB_REF_PAGES:
            truncated = True
    return refs, truncated


def verify_github_commit_reachable(
    owner: str,
    repo: str,
    sha: str,
    *,
    timeout: float = SOURCE_XML_TIMEOUT_S,
) -> None:
    """Verify via GitHub REST API that `sha` is reachable from an upstream branch or tag of `owner/repo`.

    Guards against fork-network object sharing where `raw.githubusercontent.com/<upstream>/<repo>/<fork-sha>/...`
    and `/repos/<upstream>/<repo>/commits/<fork-sha>` succeed even when `<fork-sha>` only exists in a fork.
    """
    if (
        not _GH_OWNER_REPO_SEG_RE.fullmatch(owner)
        or not _GH_OWNER_REPO_SEG_RE.fullmatch(repo)
        or owner in (".", "..")
        or repo in (".", "..")
    ):
        raise SourcePolicyError(f"Invalid GitHub owner/repo: {owner!r}/{repo!r}")
    if not _GH_COMMIT_SHA_RE.fullmatch(sha):
        raise SourcePolicyError(f"GitHub commit SHA must be 40 hex characters, got {sha!r}")
    sha_lower = sha.lower()
    deadline = time.monotonic() + timeout
    rate_limit_rem: list[int] = []

    def _require_rate_limit_budget() -> None:
        if rate_limit_rem and rate_limit_rem[0] <= 0:
            raise SourceVerificationUnavailable("GitHub API rate limit exhausted (X-RateLimit-Remaining: 0)")

    repo_doc = _github_api_get_json(
        f"{GITHUB_API_BASE}/repos/{owner}/{repo}",
        deadline=deadline,
        allow_not_found=False,
        rate_limit_out=rate_limit_rem,
    )
    if not isinstance(repo_doc, dict):
        raise DataTableError(f"GitHub repository API returned unexpected payload for {owner}/{repo}")
    full_name = repo_doc.get("full_name")
    if not isinstance(full_name, str) or not full_name.strip() or full_name.lower() != f"{owner}/{repo}".lower():
        raise DataTableError(
            f"GitHub repository {owner}/{repo} resolved to {full_name!r} "
            "(repository name mismatch; contributors cannot substitute a renamed repository "
            "when source.accession must match the repository cited in the paper text)"
        )
    default_branch = repo_doc.get("default_branch")
    if isinstance(default_branch, str) and default_branch:
        _require_rate_limit_budget()
        if _github_compare_reaches_commit(
            owner,
            repo,
            f"refs/heads/{default_branch}",
            sha_lower,
            deadline=deadline,
            rate_limit_out=rate_limit_rem,
        ):
            return

    # Confirm the SHA is a real commit object before scanning branches/tags (404/422 fails immediately).
    _require_rate_limit_budget()
    commit_doc = _github_api_get_json(
        f"{GITHUB_API_BASE}/repos/{owner}/{repo}/commits/{sha_lower}",
        deadline=deadline,
        allow_not_found=False,
        rate_limit_out=rate_limit_rem,
    )
    if not isinstance(commit_doc, dict) or str(commit_doc.get("sha") or "").lower() != sha_lower:
        raise DataTableError(f"GitHub commit {sha_lower} not found in {owner}/{repo}")

    branches, branches_truncated = _list_github_refs(
        owner, repo, "branches", deadline=deadline, rate_limit_out=rate_limit_rem
    )
    for _, tip_sha in branches:
        if tip_sha == sha_lower:
            return

    tags, tags_truncated = _list_github_refs(
        owner, repo, "tags", deadline=deadline, rate_limit_out=rate_limit_rem
    )
    for _, tip_sha in tags:
        if tip_sha == sha_lower:
            return

    checked_tip_shas: set[str] = set()
    candidates: list[tuple[str, str]] = []
    for b_name, b_sha in branches:
        if isinstance(default_branch, str) and b_name == default_branch:
            checked_tip_shas.add(b_sha)
            continue
        candidates.append((f"refs/heads/{b_name}", b_sha))
    for t_name, t_sha in tags:
        candidates.append((f"refs/tags/{t_name}", t_sha))

    compare_calls = 0
    for ref_full, tip_sha in candidates:
        if tip_sha in checked_tip_shas:
            continue
        checked_tip_shas.add(tip_sha)
        if compare_calls >= MAX_GITHUB_COMPARE_CALLS:
            raise DataTableError(
                f"GitHub commit {sha_lower} reachability check exceeded {MAX_GITHUB_COMPARE_CALLS} "
                f"branch/tag comparisons in {owner}/{repo}"
            )
        _require_rate_limit_budget()
        compare_calls += 1
        if _github_compare_reaches_commit(
            owner,
            repo,
            ref_full,
            sha_lower,
            deadline=deadline,
            rate_limit_out=rate_limit_rem,
        ):
            return

    if branches_truncated or tags_truncated:
        raise DataTableError(
            f"GitHub commit {sha_lower} not reachable within first {MAX_GITHUB_REF_PAGES * 100} "
            f"branches/tags of {owner}/{repo}"
        )
    raise DataTableError(
        f"GitHub commit {sha_lower} is not reachable from any branch or tag in {owner}/{repo}"
    )


def fetch_allowlisted_source(
    source_uri: str,
    kind: str,
    repository: str | None = None,
    *,
    paper_id: str | None = None,
    accession: str | None = None,
    max_raw_bytes: int = MAX_RAW_BYTES,
    max_redirects: int = MAX_REDIRECTS,
    timeout: float = 30.0,
) -> bytes:
    """Download a source table with anti-SSRF redirect checks and streaming byte cap."""
    validate_source_uri(source_uri, kind, repository, paper_id=paper_id, accession=accession)
    initial_gh: tuple[str, str, str] | None = None
    if kind == "paper_named_repository" and (urlparse(source_uri).hostname or "").lower() == "raw.githubusercontent.com":
        gh_owner, gh_repo, gh_sha = _raw_github_parts(source_uri)
        verify_github_commit_reachable(gh_owner, gh_repo, gh_sha, timeout=timeout)
        initial_gh = (gh_owner.lower(), gh_repo.lower(), gh_sha.lower())

    class _AllowlistRedirectHandler(urllib.request.HTTPRedirectHandler):
        def __init__(self) -> None:
            super().__init__()
            self._redirects = 0

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            self._redirects += 1
            if self._redirects > max_redirects:
                raise SourcePolicyError(f"Exceeded max redirects ({max_redirects}) fetching {source_uri}")
            validate_source_uri(newurl, kind, repository, paper_id=paper_id, accession=accession)
            if (
                kind == "paper_named_repository"
                and (urlparse(newurl).hostname or "").lower() == "raw.githubusercontent.com"
            ):
                new_owner, new_repo, new_sha = _raw_github_parts(newurl)
                if (new_owner.lower(), new_repo.lower(), new_sha.lower()) != initial_gh:
                    verify_github_commit_reachable(new_owner, new_repo, new_sha, timeout=timeout)
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    opener = urllib.request.build_opener(_AllowlistRedirectHandler())
    req = urllib.request.Request(source_uri, headers={"User-Agent": USER_AGENT})
    buf = bytearray()
    with opener.open(req, timeout=timeout) as resp:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > max_raw_bytes:
                raise HostileInputError(
                    f"Downloaded payload exceeds hard cap of {max_raw_bytes} bytes"
                )
    if not buf:
        raise DataTableError(f"Downloaded file is empty: {source_uri}")
    return bytes(buf)


def _check_zip_member_name(name: str) -> None:
    if name.startswith("/") or name.startswith("\\"):
        raise HostileInputError(f"Zip member uses absolute path: {name!r}")
    parts = re.split(r"[/\\]", name)
    if ".." in parts:
        raise HostileInputError(f"Zip member uses path traversal: {name!r}")
    if len(parts[0]) >= 2 and parts[0][1] == ":":
        raise HostileInputError(f"Zip member uses drive prefix: {name!r}")


def _tighten_stream_timeout(stream: Any, remaining_s: float) -> None:
    """Clamp underlying HTTPResponse socket timeout to the remaining fetch deadline when exposed."""
    clamped = max(remaining_s, 0.01)
    for owner in (stream, getattr(stream, "fp", None)):
        raw = getattr(owner, "raw", None) if owner is not None else None
        sock = getattr(raw, "_sock", None) if raw is not None else None
        if sock is not None and hasattr(sock, "settimeout"):
            sock.settimeout(clamped)
            return


def _stream_read_bounded(
    stream: io.BufferedIOBase | Any,
    max_bytes: int,
    label: str,
    *,
    deadline: float | None = None,
) -> bytes:
    buf = bytearray()
    read_fn = getattr(stream, "read1", stream.read)
    while True:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"{label} exceeded fetch deadline")
            _tighten_stream_timeout(stream, remaining)
        chunk = read_fn(65536)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise HostileInputError(f"{label} exceeds decompressed hard cap of {max_bytes} bytes")
    return bytes(buf)


def _extract_zip_member(
    raw_bytes: bytes,
    archive_member: str,
    *,
    max_zip_members: int = MAX_ZIP_MEMBERS,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
) -> tuple[bytes, str]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
    except zipfile.BadZipFile as exc:
        raise HostileInputError(f"Corrupt zip archive: {exc}") from exc
    with zf:
        infos = zf.infolist()
        if len(infos) > max_zip_members:
            raise HostileInputError(
                f"Zip archive has {len(infos)} members, exceeding cap of {max_zip_members}"
            )
        for info in infos:
            _check_zip_member_name(info.filename)
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise HostileInputError(f"Zip archive contains symlink member: {info.filename!r}")
            lower = info.filename.lower()
            if lower.endswith(_NESTED_ARCHIVE_SUFFIXES):
                raise HostileInputError(f"Nested archive member refused inside zip: {info.filename!r}")
        if archive_member not in zf.namelist():
            raise DataTableError(f"archive_member {archive_member!r} not found in zip")
        with zf.open(archive_member, "r") as member_fp:
            member_bytes = _stream_read_bounded(
                member_fp, max_decompressed_bytes, f"Zip member {archive_member!r}"
            )
    return member_bytes, _sha256_bytes(member_bytes)


def _inspect_xlsx_zip_safety(
    payload_bytes: bytes,
    *,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
) -> None:
    """Validate an .xlsx zip container before openpyxl opens it (blocks zip bombs and XML DTD/ENTITY)."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(payload_bytes))
    except zipfile.BadZipFile as exc:
        raise HostileInputError(f"Invalid .xlsx zip container: {exc}") from exc
    total_uncompressed = 0
    with zf:
        for info in zf.infolist():
            _check_zip_member_name(info.filename)
            with zf.open(info, "r") as fp:
                remaining = max_decompressed_bytes - total_uncompressed
                if remaining < 0:
                    raise HostileInputError(
                        f"XLSX decompressed XML exceeds hard cap of {max_decompressed_bytes} bytes"
                    )
                data = _stream_read_bounded(fp, remaining, f"XLSX member {info.filename!r}")
                total_uncompressed += len(data)
                if info.filename.lower().endswith((".xml", ".rels")):
                    head = data[:65536].upper()
                    if b"<!DOCTYPE" in head or b"<!ENTITY" in head:
                        raise HostileInputError(
                            f"XLSX XML member {info.filename!r} contains forbidden DTD/ENTITY declaration"
                        )


def _read_delimited_rows(
    payload_bytes: bytes,
    *,
    delimiter: str,
    encoding: str,
    max_rows: int = MAX_TABLE_ROWS,
    max_cols: int = MAX_TABLE_COLS,
) -> tuple[list[str], list[tuple[int, list[Any]]]]:
    try:
        text = payload_bytes.decode(encoding, errors="strict")
    except (UnicodeDecodeError, LookupError) as exc:
        raise DataTableError(f"Failed to decode table as {encoding!r}: {exc}") from exc
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    try:
        raw_header = next(reader)
    except StopIteration as exc:
        raise DataTableError("Table file is empty (no header row)") from exc
    if len(raw_header) > max_cols:
        raise HostileInputError(f"Table has {len(raw_header)} columns, exceeding cap of {max_cols}")
    header = [_normalize_text(h) for h in raw_header]
    rows: list[tuple[int, list[Any]]] = []
    for row_idx, row in enumerate(reader, start=1):
        if row_idx > max_rows:
            raise HostileInputError(f"Table exceeds hard cap of {max_rows} rows")
        if len(row) > max_cols:
            raise HostileInputError(f"Row {row_idx} has {len(row)} columns, exceeding cap of {max_cols}")
        rows.append((row_idx, list(row)))
    return header, rows


def _read_excel_rows(
    payload_bytes: bytes,
    *,
    sheet: str,
    cell_range: str | None = None,
    max_excel_sheets: int = MAX_EXCEL_SHEETS,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
    max_rows: int = MAX_TABLE_ROWS,
    max_cols: int = MAX_TABLE_COLS,
) -> tuple[list[str], list[tuple[int, list[Any]]], set[tuple[int, int]]]:
    """Read an .xlsx worksheet declaratively using lazy-imported openpyxl.
    Returns (header, [(source_row_index, row_values)], uncached_formula_coords)."""
    _inspect_xlsx_zip_safety(payload_bytes, max_decompressed_bytes=max_decompressed_bytes)
    openpyxl = import_datasets_module("openpyxl", "a4b ingest-table (.xlsx)")

    wb_vals = openpyxl.load_workbook(
        io.BytesIO(payload_bytes), read_only=True, data_only=True, keep_links=False
    )
    wb_forms = openpyxl.load_workbook(
        io.BytesIO(payload_bytes), read_only=True, data_only=False, keep_links=False
    )
    try:
        if len(wb_vals.sheetnames) > max_excel_sheets:
            raise HostileInputError(
                f"Workbook has {len(wb_vals.sheetnames)} sheets, exceeding cap of {max_excel_sheets}"
            )
        if sheet not in wb_vals.sheetnames:
            raise DataTableError(f"Sheet {sheet!r} not found; available: {wb_vals.sheetnames}")
        ws_vals = wb_vals[sheet]
        ws_forms = wb_forms[sheet]
        ws_vals.reset_dimensions()
        ws_forms.reset_dimensions()

        if cell_range is not None:
            m = _CELL_RANGE_RE.fullmatch(cell_range)
            if not m:
                raise DataTableError(f"Invalid Excel cell_range: {cell_range!r}")
            min_col = _col_letters_to_index(m[1])
            min_row = int(m[2])
            max_col = _col_letters_to_index(m[3])
            max_row = int(m[4])
            if min_col > max_col or min_row > max_row:
                raise DataTableError(f"cell_range {cell_range!r} must specify top-left first")
            if (max_col - min_col + 1) > max_cols:
                raise HostileInputError(f"cell_range exceeds column cap of {max_cols}")
            if (max_row - min_row) > max_rows:
                raise HostileInputError(f"cell_range exceeds row cap of {max_rows}")
            val_iter = ws_vals.iter_rows(
                min_row=min_row, max_row=max_row, min_col=min_col, max_col=max_col
            )
            form_iter = ws_forms.iter_rows(
                min_row=min_row, max_row=max_row, min_col=min_col, max_col=max_col
            )
        else:
            val_iter = ws_vals.iter_rows()
            form_iter = ws_forms.iter_rows()

        header: list[str] | None = None
        rows: list[tuple[int, list[Any]]] = []
        uncached_formulas: set[tuple[int, int]] = set()

        for data_row_idx, (vrow, frow) in enumerate(zip(val_iter, form_iter)):
            if len(vrow) > max_cols:
                raise HostileInputError(f"Worksheet exceeds column cap of {max_cols}")
            vals = [c.value for c in vrow]
            if header is None:
                for col_i, (vc, fc) in enumerate(zip(vrow, frow)):
                    if fc.data_type == "f" and vc.value is None and vc.data_type != "str":
                        raise DataTableError(f"Header cell at column {col_i + 1} is a formula with no cached value")
                header = [f"Unnamed: {i}" if v is None else _normalize_text(str(v)) for i, v in enumerate(vals)]
                continue
            src_idx = data_row_idx  # 1-based data row index below header
            if src_idx > max_rows:
                raise HostileInputError(f"Worksheet exceeds hard cap of {max_rows} data rows")
            for col_i, (vc, fc) in enumerate(zip(vrow, frow)):
                if fc.data_type == "f" and vc.value is None and vc.data_type != "str":
                    uncached_formulas.add((src_idx, col_i))
            rows.append((src_idx, vals))

        if header is None:
            raise DataTableError(f"Sheet {sheet!r} has no header row")
        return header, rows, uncached_formulas
    finally:
        wb_vals.close()
        wb_forms.close()


def _parse_numeric_cell(
    raw: Any,
    *,
    decimal_separator: str = ".",
) -> tuple[float | None, str | None]:
    """Parse one numeric cell. Returns (value, error_kind) where error_kind is None, 'non_finite', or 'parse_error'."""
    if raw is None:
        return None, None
    if isinstance(raw, (datetime.date, datetime.datetime, bool)):
        return None, "parse_error"
    if isinstance(raw, (int, float)):
        try:
            fval = float(raw)
        except OverflowError:
            return None, "non_finite"
        if not math.isfinite(fval):
            return None, "non_finite"
        return fval, None
    if isinstance(raw, str):
        s = _normalize_text(raw)
        low = s.lower()
        if low in _MISSING_TEXT:
            return None, None
        if low in _NON_FINITE_TEXT:
            return None, "non_finite"
        if decimal_separator == ",":
            if not _NUM_COMMA_RE.fullmatch(s):
                return None, "parse_error"
            fval = float(s.replace(",", "."))
        else:
            if not _NUM_DOT_RE.fullmatch(s):
                return None, "parse_error"
            fval = float(s)
        if not math.isfinite(fval):
            return None, "non_finite"
        return fval, None
    return None, "parse_error"


def _is_excel_date_mangled_feature(raw: Any, feature_namespace: str) -> bool:
    if isinstance(raw, (datetime.date, datetime.datetime)):
        return True
    if feature_namespace == "gene_symbol" and isinstance(raw, str):
        s = _normalize_text(raw)
        if _EXCEL_DATE_MANGLED_RE.fullmatch(s):
            return True
    return False


def _is_truthy_flag(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return raw == 1
    if isinstance(raw, str):
        return _normalize_text(raw).lower() in _TRUTHY_FLAG
    return False


def _build_registry_feature_index(taxon: str, repo_root: Path | None = None) -> dict[str, tuple[str, str]]:
    """Build case-folded lookup dict mapping symbol/id/synonym -> (canonical_id, canonical_name)."""
    reg = Registry.load(repo_root)
    index: dict[str, tuple[str, str]] = {}
    for tid, term in reg.terms.items():
        if term.get("taxon") and term["taxon"] != taxon:
            continue
        name = str(term.get("name", tid))
        index[tid.lower()] = (tid, name)
        index[name.lower()] = (tid, name)
        for syn in term.get("synonyms", []):
            index.setdefault(str(syn).lower(), (tid, name))
    return index


_CELL_INDEX_RE = re.compile(r"^(?:0|[1-9][0-9]*)$")
_MD_SEP_CELL_RE = re.compile(r"^:?-{3,}:?$")


def _is_ipynb_selector_syntax(sheet: str | None) -> bool:
    if not isinstance(sheet, str):
        return False
    s = sheet.strip()
    return s.startswith(("cell=", "var=", "vars="))


def _sniff_ipynb_json_bytes(payload_bytes: bytes) -> bool:
    head = payload_bytes[:4096].lstrip(b" \t\r\n\xef\xbb\xbf")
    if not head.startswith(b"{"):
        return False
    return b'"nbformat"' in payload_bytes and b'"cells"' in payload_bytes


def _detect_file_format(
    filename: str,
    sheet: str | None,
    *,
    payload_bytes: bytes | None = None,
) -> str:
    low = filename.lower()
    if low.endswith(".gz"):
        low = low[:-3]
    if low.endswith(".ipynb"):
        return "ipynb"
    if low.endswith(".xlsx"):
        return "xlsx"
    if low.endswith(".csv"):
        return "csv"
    if low.endswith((".tsv", ".txt", ".tab")):
        return "tsv"
    if _is_ipynb_selector_syntax(sheet):
        return "ipynb"
    if sheet is not None:
        if payload_bytes is not None and _sniff_ipynb_json_bytes(payload_bytes):
            return "ipynb"
        return "xlsx"
    raise DataTableError(f"Unsupported table file extension for declarative ingest: {filename!r}")


class _DataFrameLiteral:
    __slots__ = ("data", "columns")

    def __init__(self, data: Any, columns: list[str] | None) -> None:
        self.data = data
        self.columns = columns


def _reject_json_constant(token: str) -> Any:
    raise DataTableError(f"Non-standard JSON constant {token!r} is forbidden in .ipynb")


def _parse_ipynb_selector(selector: str | None) -> dict[str, Any]:
    if selector is None or not isinstance(selector, str) or not selector.strip():
        raise DataTableError("source.sheet selector is required for Jupyter Notebook (.ipynb) inputs")
    parts = selector.split(";")
    parsed: dict[str, Any] = {}
    for raw_part in parts:
        part = raw_part.strip()
        if not part or "=" not in part:
            raise DataTableError(f"Invalid .ipynb selector token {raw_part!r} in {selector!r}")
        key, val = part.split("=", 1)
        key = key.strip()
        val = val.strip()
        if key not in ("cell", "var", "vars", "output", "table"):
            raise DataTableError(f"Unsupported .ipynb selector key {key!r} in {selector!r}")
        if key in parsed:
            raise DataTableError(f"Duplicate .ipynb selector key {key!r} in {selector!r}")
        if not val:
            raise DataTableError(f"Empty value for .ipynb selector key {key!r} in {selector!r}")
        if key in ("cell", "output", "table"):
            if not _CELL_INDEX_RE.fullmatch(val):
                raise DataTableError(f".ipynb selector {key!r} must be a non-negative integer, got {val!r}")
            parsed[key] = int(val)
        elif key == "var":
            if not val.isidentifier() or keyword.iskeyword(val):
                raise DataTableError(f".ipynb selector 'var' must be a valid Python identifier, got {val!r}")
            parsed[key] = val
        else:
            raw_vars = [v.strip() for v in val.split(",")]
            if not raw_vars or any(not v or not v.isidentifier() or keyword.iskeyword(v) for v in raw_vars):
                raise DataTableError(f".ipynb selector 'vars' must list valid Python identifiers, got {val!r}")
            if len(set(raw_vars)) != len(raw_vars):
                raise DataTableError(f".ipynb selector 'vars' contains duplicate variable names in {val!r}")
            parsed[key] = raw_vars

    targets = [k for k in ("var", "vars", "output", "table") if k in parsed]
    if not targets:
        raise DataTableError(f".ipynb selector {selector!r} must specify var=, vars=, output=, or table=")
    if "var" in parsed and len(targets) > 1:
        raise DataTableError(f".ipynb selector 'var' cannot be combined with {targets} in {selector!r}")
    if "vars" in parsed and len(targets) > 1:
        raise DataTableError(f".ipynb selector 'vars' cannot be combined with {targets} in {selector!r}")
    if "output" in parsed and "cell" not in parsed:
        raise DataTableError(f".ipynb selector 'output' requires 'cell=<idx>' in {selector!r}")
    if "table" in parsed and "output" not in parsed and "cell" not in parsed:
        raise DataTableError(f".ipynb selector 'table' requires 'cell=<idx>' in {selector!r}")
    return parsed


def _parse_ipynb_json(
    payload_bytes: bytes,
    *,
    encoding: str,
    max_notebook_bytes: int,
    max_cells: int,
) -> dict[str, Any]:
    if len(payload_bytes) > max_notebook_bytes:
        raise HostileInputError(
            f"Notebook payload is {len(payload_bytes)} bytes, exceeding hard cap of {max_notebook_bytes} bytes"
        )
    if payload_bytes.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff", b"\xff\xfe", b"\xfe\xff")):
        raise HostileInputError("Notebook payload uses forbidden UTF-16/UTF-32 BOM")
    if b"\x00" in payload_bytes:
        raise HostileInputError("Notebook payload contains NUL bytes")
    try:
        text = payload_bytes.decode(encoding, errors="strict")
    except (UnicodeDecodeError, LookupError) as exc:
        raise DataTableError(f"Failed to decode .ipynb as {encoding!r}: {exc}") from exc
    stripped = text.lstrip("\ufeff \t\r\n")
    if not stripped:
        raise DataTableError("Notebook file is empty")
    if stripped.startswith("<"):
        raise DataTableError(
            "Expected .ipynb JSON notebook, got HTML/XML content (verify URL serves raw notebook JSON)"
        )
    if not stripped.startswith("{"):
        raise DataTableError("Expected .ipynb JSON object at top level")
    try:
        nb = json.loads(stripped, parse_constant=_reject_json_constant)
    except RecursionError as exc:
        raise HostileInputError("Notebook JSON exceeds maximum nesting depth") from exc
    except json.JSONDecodeError as exc:
        raise DataTableError(f"Invalid .ipynb JSON: {exc}") from exc
    except ValueError as exc:
        raise HostileInputError(f"Notebook JSON exceeded safety limits: {exc}") from exc
    if not isinstance(nb, dict):
        raise DataTableError("Expected .ipynb top-level JSON object")
    stack: list[tuple[Any, int]] = [(nb, 1)]
    while stack:
        obj, depth = stack.pop()
        if depth > MAX_NOTEBOOK_JSON_DEPTH:
            raise HostileInputError(
                f"Notebook JSON exceeds maximum nesting depth of {MAX_NOTEBOOK_JSON_DEPTH}"
            )
        if isinstance(obj, dict):
            for v in obj.values():
                if isinstance(v, (dict, list)):
                    stack.append((v, depth + 1))
        elif isinstance(obj, list):
            for v in obj:
                if isinstance(v, (dict, list)):
                    stack.append((v, depth + 1))
    nbformat = nb.get("nbformat")
    if isinstance(nbformat, bool) or not isinstance(nbformat, int) or nbformat < 4:
        raise DataTableError(f"Expected Jupyter nbformat >= 4 JSON notebook, got nbformat={nbformat!r}")
    cells = nb.get("cells")
    if not isinstance(cells, list):
        raise DataTableError("Invalid .ipynb JSON: missing 'cells' list")
    if len(cells) > max_cells:
        raise HostileInputError(f"Notebook has {len(cells)} cells, exceeding cap of {max_cells}")
    for idx, cell in enumerate(cells):
        if not isinstance(cell, dict):
            raise DataTableError(f".ipynb cell {idx} is not a JSON object")
        cell_type = cell.get("cell_type")
        if not isinstance(cell_type, str) or not cell_type:
            raise DataTableError(f".ipynb cell {idx} is missing a string 'cell_type'")
    return nb


def _cell_source_text(cell: dict[str, Any], cell_idx: int) -> str:
    raw_src = cell.get("source")
    if isinstance(raw_src, str):
        return raw_src
    if isinstance(raw_src, list) and all(isinstance(part, str) for part in raw_src):
        return "".join(raw_src)
    raise DataTableError(f"Notebook cell {cell_idx} has invalid 'source' field")


def _check_ast_bounds(root: ast.AST, *, max_nodes: int, max_depth: int) -> None:
    stack: list[tuple[ast.AST, int]] = [(root, 1)]
    count = 0
    while stack:
        node, depth = stack.pop()
        count += 1
        if count > max_nodes:
            raise HostileInputError(f"Notebook cell AST exceeds hard cap of {max_nodes} nodes")
        if depth > max_depth:
            raise HostileInputError(f"Notebook cell AST exceeds hard depth cap of {max_depth}")
        for child in ast.iter_child_nodes(node):
            stack.append((child, depth + 1))


def _root_target_name(node: ast.AST) -> str | None:
    cur: ast.AST = node
    while isinstance(cur, (ast.Subscript, ast.Attribute)):
        cur = cur.value
    if isinstance(cur, ast.Name):
        return cur.id
    return None


def _non_name_root_alias_names(node: ast.AST) -> set[str]:
    cur: ast.AST = node
    while isinstance(cur, (ast.Attribute, ast.Subscript)):
        cur = cur.value
    if isinstance(cur, ast.Name):
        return set()
    return _collect_rhs_alias_names(cur, include_calls=True)


def _call_has_inplace_true(call: ast.Call) -> bool:
    return any(
        kw.arg == "inplace" and not (isinstance(kw.value, ast.Constant) and kw.value.value is False)
        for kw in call.keywords
    )


def _collect_written_names_in_node(root: ast.AST) -> set[str]:
    written: set[str] = set()
    stack: list[ast.AST] = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            written.add(node.id)
        elif isinstance(node, (ast.Subscript, ast.Attribute)) and isinstance(node.ctx, (ast.Store, ast.Del)):
            root_id = _root_target_name(node)
            if root_id is not None:
                written.add(root_id)
            else:
                written.update(_non_name_root_alias_names(node.value))
        elif isinstance(node, ast.Attribute) and node.attr in _MUTATING_METHOD_NAMES:
            root_id = _root_target_name(node)
            if root_id is not None:
                written.add(root_id)
            else:
                written.update(_non_name_root_alias_names(node.value))
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                if node.func.attr in _MUTATING_METHOD_NAMES or _call_has_inplace_true(node):
                    root_id = _root_target_name(node.func)
                    if root_id is not None:
                        written.add(root_id)
                    else:
                        written.update(_non_name_root_alias_names(node.func.value))
            elif isinstance(node.func, ast.Subscript):
                root_id = _root_target_name(node.func)
                if root_id is not None:
                    written.add(root_id)
                else:
                    written.update(_non_name_root_alias_names(node.func))
            elif not isinstance(node.func, ast.Name):
                written.update(_collect_rhs_alias_names(node.func, include_calls=True))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            written.add(node.name)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            written.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".", 1)[0]
                written.add(bound)
        elif isinstance(node, ast.NamedExpr):
            written.add(node.target.id)
        elif isinstance(node, ast.MatchAs) and node.name:
            written.add(node.name)
        elif isinstance(node, ast.MatchStar) and node.name:
            written.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            written.add(node.rest)
        for child in ast.iter_child_nodes(node):
            stack.append(child)
    return written


def _collect_rhs_alias_names(node: ast.AST, *, include_calls: bool = False) -> set[str]:
    names: set[str] = set()
    stack: list[ast.AST] = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, ast.Name):
            names.add(cur.id)
        elif isinstance(cur, (ast.Subscript, ast.Attribute)):
            stack.append(cur.value)
        elif isinstance(cur, (ast.Tuple, ast.List, ast.Set)):
            stack.extend(cur.elts)
        elif isinstance(cur, ast.Starred):
            stack.append(cur.value)
        elif isinstance(cur, ast.Dict):
            for val in cur.values:
                if val is not None:
                    stack.append(val)
        elif isinstance(cur, ast.BinOp):
            stack.append(cur.left)
            stack.append(cur.right)
        elif isinstance(cur, ast.BoolOp):
            stack.extend(cur.values)
        elif isinstance(cur, ast.IfExp):
            stack.append(cur.body)
            stack.append(cur.orelse)
        elif isinstance(cur, ast.NamedExpr):
            stack.append(cur.value)
        elif isinstance(cur, ast.Yield):
            if cur.value is not None:
                stack.append(cur.value)
        elif isinstance(cur, ast.YieldFrom):
            stack.append(cur.value)
        elif isinstance(cur, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            stack.append(cur.elt)
            for gen in cur.generators:
                stack.append(gen.iter)
        elif isinstance(cur, ast.DictComp):
            stack.append(cur.value)
            for gen in cur.generators:
                stack.append(gen.iter)
        elif isinstance(cur, ast.Lambda):
            stack.append(cur.body)
            stack.extend(cur.args.defaults)
            for default in cur.args.kw_defaults:
                if default is not None:
                    stack.append(default)
        elif include_calls and isinstance(cur, ast.Call):
            stack.append(cur.func)
            stack.extend(cur.args)
            for kw in cur.keywords:
                stack.append(kw.value)
    return names


def _check_forbidden_dynamic_calls(tree: ast.AST, cell_idx: int) -> None:
    sys_aliases: set[str] = {"sys"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod_root = alias.name.split(".", 1)[0]
                if (
                    mod_root in ("__main__", "builtins")
                    or alias.name == "IPython.core.getipython"
                    or alias.name.startswith("IPython.core.")
                ):
                    raise DataTableError(
                        f"Import of {alias.name!r} in .ipynb cell {cell_idx} is forbidden"
                    )
                if alias.name == "sys":
                    sys_aliases.add(alias.asname or "sys")
        elif isinstance(node, ast.ImportFrom):
            mod_name = node.module or ""
            mod_root = mod_name.split(".", 1)[0]
            if mod_root == "__main__":
                raise DataTableError(
                    f"Import from {node.module!r} in .ipynb cell {cell_idx} is forbidden"
                )
            if mod_root == "builtins" and any(
                a.name in _FORBIDDEN_DYNAMIC_NAMES or a.name == "*" for a in node.names
            ):
                raise DataTableError(
                    f"Dynamic namespace/execution import from builtins in .ipynb cell {cell_idx} is forbidden"
                )
            if mod_root == "sys" and any(a.name in ("modules", "*") for a in node.names):
                raise DataTableError(
                    f"Import of sys.modules in .ipynb cell {cell_idx} is forbidden"
                )
            if mod_root == "importlib" and any(a.name in ("import_module", "*") for a in node.names):
                raise DataTableError(
                    f"Import of importlib.import_module in .ipynb cell {cell_idx} is forbidden"
                )
            if mod_root == "inspect" and any(a.name in ("currentframe", "*") for a in node.names):
                raise DataTableError(
                    f"Import of inspect.currentframe in .ipynb cell {cell_idx} is forbidden"
                )
            if mod_root == "IPython" and any(a.name in ("get_ipython", "*") for a in node.names):
                raise DataTableError(
                    f"Import of IPython.get_ipython in .ipynb cell {cell_idx} is forbidden"
                )
            if any(
                a.name in _FORBIDDEN_DYNAMIC_NAMES or a.asname in _FORBIDDEN_DYNAMIC_NAMES
                for a in node.names
            ):
                raise DataTableError(
                    f"Dynamic namespace/execution import in .ipynb cell {cell_idx} is forbidden"
                )

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _FORBIDDEN_DYNAMIC_CALLS:
                raise DataTableError(
                    f"Dynamic namespace/execution call {node.func.id}() in .ipynb cell {cell_idx} is forbidden"
                )
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in _FORBIDDEN_DYNAMIC_NAMES
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in ("builtins", "__builtins__")
            ):
                raise DataTableError(
                    f"Dynamic namespace call {node.func.value.id}.{node.func.attr}() in .ipynb cell {cell_idx} is forbidden"
                )
            if isinstance(node.func, ast.Name) and node.func.id == "getattr" and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Name) and arg0.id in ("builtins", "__builtins__"):
                    raise DataTableError(
                        f"Dynamic namespace getattr({arg0.id}, ...) in .ipynb cell {cell_idx} is forbidden"
                    )
                if (
                    len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and isinstance(node.args[1].value, str)
                    and node.args[1].value in _FORBIDDEN_GETATTR_NAMES
                ):
                    raise DataTableError(
                        f"Dynamic namespace getattr(..., {node.args[1].value!r}) in .ipynb cell {cell_idx} is forbidden"
                    )
            if (isinstance(node.func, ast.Name) and node.func.id == "attrgetter") or (
                isinstance(node.func, ast.Attribute) and node.func.attr == "attrgetter"
            ):
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        if any(part in _FORBIDDEN_GETATTR_NAMES for part in arg.value.split(".")):
                            raise DataTableError(
                                f"Dynamic namespace attrgetter({arg.value!r}) in .ipynb cell {cell_idx} is forbidden"
                            )
        if isinstance(node, ast.Name) and node.id in _FORBIDDEN_DYNAMIC_NAMES:
            raise DataTableError(
                f"Dynamic namespace/execution name {node.id!r} in .ipynb cell {cell_idx} is forbidden"
            )
        if isinstance(node, ast.Attribute):
            if node.attr in _FORBIDDEN_REFLECTION_ATTRS:
                raise DataTableError(
                    f"Dynamic namespace/execution attribute .{node.attr} in .ipynb cell {cell_idx} is forbidden"
                )
            if (
                node.attr == "modules"
                and isinstance(node.value, ast.Name)
                and node.value.id in sys_aliases
            ):
                raise DataTableError(
                    f"Dynamic namespace attribute {node.value.id}.modules in .ipynb cell {cell_idx} is forbidden"
                )
            if (
                isinstance(node.value, ast.Name)
                and node.value.id in ("builtins", "__builtins__")
                and node.attr in _FORBIDDEN_DYNAMIC_NAMES
            ):
                raise DataTableError(
                    f"Dynamic namespace attribute {node.value.id}.{node.attr} in .ipynb cell {cell_idx} is forbidden"
                )


def _collect_target_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            names.add(sub.id)
        elif isinstance(sub, ast.MatchAs) and sub.name:
            names.add(sub.name)
        elif isinstance(sub, ast.MatchStar) and sub.name:
            names.add(sub.name)
        elif isinstance(sub, ast.MatchMapping) and sub.rest:
            names.add(sub.rest)
    return names


def _resolve_attr_chain(
    node: ast.AST, module_bindings: dict[str, str], shadowed: set[str]
) -> str | None:
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if not isinstance(cur, ast.Name) or cur.id in shadowed:
        return None
    root_mod = module_bindings.get(cur.id) or _CANONICAL_MODULE_ROOTS.get(cur.id)
    if root_mod is None:
        return None
    parts.append(root_mod)
    return ".".join(reversed(parts))


def _resolve_callable_name(
    func_node: ast.AST,
    module_bindings: dict[str, str],
    func_bindings: dict[str, str],
    shadowed: set[str],
) -> str | None:
    if isinstance(func_node, ast.Name):
        if func_node.id in shadowed:
            return None
        return func_bindings.get(func_node.id)
    if isinstance(func_node, ast.Attribute):
        return _resolve_attr_chain(func_node, module_bindings, shadowed)
    return None


def _is_safe_np_load_call(call: ast.Call) -> bool:
    if any(isinstance(a, ast.Starred) for a in call.args):
        return False
    if any(kw.arg is None for kw in call.keywords):
        return False
    if len(call.args) >= 3:
        arg2 = call.args[2]
        if not (isinstance(arg2, ast.Constant) and arg2.value is False):
            return False
    for kw in call.keywords:
        if kw.arg == "allow_pickle":
            if not (isinstance(kw.value, ast.Constant) and kw.value.value is False):
                return False
    return True


def _is_scalar_iter_expr(node: ast.AST, vars_targets: set[str]) -> bool:
    if isinstance(node, ast.Name) and node.id in vars_targets:
        return True
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in _SAFE_ITER_WRAPPER_BUILTINS
        and not node.keywords
        and node.args
    ):
        return all(
            _is_scalar_iter_expr(arg, vars_targets) or isinstance(arg, ast.Constant)
            for arg in node.args
        )
    return False


def _is_scalar_literal_ast(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return node.value is None or isinstance(node.value, (int, float, bool, str))
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        return _is_scalar_literal_ast(node.operand)
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id in ("np", "numpy", "math")
        and node.attr in ("nan", "inf")
    ):
        return True
    return False


def _is_plain_int_or_name_index(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return True
    if isinstance(node, ast.Constant):
        return isinstance(node.value, int) and not isinstance(node.value, bool)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        return (
            isinstance(node.operand, ast.Constant)
            and isinstance(node.operand.value, int)
            and not isinstance(node.operand.value, bool)
        )
    return False


def _is_boolean_mask_subscript(node: ast.AST) -> bool:
    if isinstance(node, (ast.Compare, ast.BoolOp)):
        return True
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Invert):
        return True
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.BitAnd, ast.BitOr, ast.BitXor)):
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr in {
            "isin",
            "isna",
            "isnull",
            "notna",
            "notnull",
            "duplicated",
            "between",
            "startswith",
            "endswith",
            "contains",
            "match",
            "fullmatch",
        }:
            return True
    return False


def _infer_target_static_kind(expr: ast.expr) -> str:
    if isinstance(expr, (ast.List, ast.Tuple)):
        return "list" if all(_is_scalar_literal_ast(e) for e in expr.elts) else "nested"
    if isinstance(expr, ast.Dict):
        if all(
            k is not None and v is not None and _infer_target_static_kind(v) == "list"
            for k, v in zip(expr.keys, expr.values)
        ):
            return "dict"
        return "nested"
    if isinstance(expr, ast.Call):
        if isinstance(expr.func, ast.Name):
            if expr.func.id in ("list", "tuple") and len(expr.args) == 1:
                return _infer_target_static_kind(expr.args[0])
            if expr.func.id == "dict":
                if len(expr.args) == 1 and not expr.keywords:
                    return _infer_target_static_kind(expr.args[0])
                if not expr.args and all(
                    _infer_target_static_kind(kw.value) == "list" for kw in expr.keywords
                ):
                    return "dict"
                return "nested"
        if isinstance(expr.func, ast.Attribute) and isinstance(expr.func.value, ast.Name):
            mod, attr = expr.func.value.id, expr.func.attr
            if mod in ("np", "numpy") and attr == "array":
                return "ndarray"
            if mod in ("pd", "pandas"):
                if attr == "DataFrame":
                    return "dataframe"
                if attr == "Series":
                    return "series"
    return "unknown"


def _merge_alias_kinds(
    mapping: dict[str, set[str]], names: set[str], kinds: set[str]
) -> bool:
    if not kinds:
        return False
    changed = False
    for name in names:
        bucket = mapping.get(name)
        if bucket is None:
            mapping[name] = set(kinds)
            changed = True
        elif not (kinds <= bucket):
            bucket.update(kinds)
            changed = True
    return changed


def _expr_alias_kinds(
    node: ast.AST,
    *,
    aliases: Mapping[str, set[str]],
    alias_funcs: set[str],
    param_alias_funcs: set[str] = frozenset(),  # type: ignore[assignment]
    vars_targets: set[str],
    module_bindings: dict[str, str],
    func_bindings: dict[str, str],
    shadowed: set[str],
) -> set[str]:
    def _rec(cur: ast.AST, cur_aliases: Mapping[str, set[str]]) -> set[str]:
        if isinstance(cur, ast.Name):
            return set(cur_aliases.get(cur.id, ()))
        if isinstance(cur, ast.Subscript):
            val_kinds = _rec(cur.value, cur_aliases)
            if not val_kinds:
                return set()
            is_indexer = isinstance(cur.value, ast.Attribute) and cur.value.attr in (
                "loc",
                "iloc",
                "at",
                "iat",
            )
            if (
                not is_indexer
                and val_kinds <= {"ndarray", "dataframe", "series"}
                and _is_boolean_mask_subscript(cur.slice)
            ):
                return set()
            if (
                isinstance(cur.value, ast.Attribute)
                and cur.value.attr == "loc"
                and val_kinds <= {"dataframe", "series"}
                and _is_boolean_mask_subscript(
                    cur.slice.elts[0]
                    if isinstance(cur.slice, ast.Tuple) and cur.slice.elts
                    else cur.slice
                )
            ):
                return set()
            if val_kinds <= {"dataframe", "series"} and isinstance(cur.slice, ast.List):
                return set()
            if isinstance(cur.slice, ast.Slice):
                return set() if val_kinds == {"list"} else (val_kinds - {"list"})
            if (
                isinstance(cur.value, ast.Name)
                and cur.value.id in vars_targets
                and _is_plain_int_or_name_index(cur.slice)
            ):
                return set()
            if val_kinds == {"dict"}:
                return {"list"}
            if val_kinds == {"list"} and _is_plain_int_or_name_index(cur.slice):
                return set()
            if (
                val_kinds == {"dataframe"}
                and isinstance(cur.slice, ast.Constant)
                and isinstance(cur.slice.value, str)
            ):
                return {"series"}
            return val_kinds
        if isinstance(cur, ast.Attribute):
            if cur.attr in _READONLY_CONTAINER_ATTRS:
                return set()
            val_kinds = _rec(cur.value, cur_aliases)
            if not val_kinds:
                return set()
            if cur.attr in ("values", "array", "data", "flat", "real", "imag"):
                return {"ndarray"} if val_kinds <= {"dataframe", "series", "ndarray"} else val_kinds
            if cur.attr in ("loc", "iloc", "at", "iat", "T", "base"):
                return val_kinds
            if val_kinds == {"dataframe"}:
                return {"series"}
            return val_kinds
        if isinstance(cur, (ast.Tuple, ast.List, ast.Set)):
            for e in cur.elts:
                if _rec(e, cur_aliases):
                    return {"nested"}
            return set()
        if isinstance(cur, ast.Starred):
            return _rec(cur.value, cur_aliases)
        if isinstance(cur, ast.Dict):
            dict_kinds: set[str] = set()
            for k, v in zip(cur.keys, cur.values):
                if v is None:
                    continue
                vk = _rec(v, cur_aliases)
                if not vk:
                    continue
                if k is None:
                    dict_kinds.update(vk)
                else:
                    dict_kinds.add("nested")
            return dict_kinds
        if isinstance(cur, ast.BinOp):
            if isinstance(cur.op, (ast.Add, ast.Mult)):
                out: set[str] = set()
                for side in (cur.left, cur.right):
                    if isinstance(side, ast.Name) and side.id in vars_targets:
                        continue
                    sk = _rec(side, cur_aliases)
                    if sk == {"dataframe"}:
                        continue
                    out.update(sk - {"list", "ndarray", "series"})
                return out
            if isinstance(cur.op, ast.BitOr):
                out = set()
                for side in (cur.left, cur.right):
                    sk = _rec(side, cur_aliases)
                    out.update(sk & {"dict", "nested", "unknown"})
                return out
            return set()
        if isinstance(cur, ast.BoolOp):
            out = set()
            for v in cur.values:
                out.update(_rec(v, cur_aliases))
            return out
        if isinstance(cur, ast.IfExp):
            return _rec(cur.body, cur_aliases) | _rec(cur.orelse, cur_aliases)
        if isinstance(cur, ast.NamedExpr):
            return _rec(cur.value, cur_aliases)
        if isinstance(cur, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            comp_aliases: dict[str, set[str]] = {k: set(v) for k, v in cur_aliases.items()}
            for gen in cur.generators:
                if not _is_scalar_iter_expr(gen.iter, vars_targets):
                    ik = _rec(gen.iter, comp_aliases) - {"list", "dict", "dataframe", "series"}
                    if ik:
                        _merge_alias_kinds(comp_aliases, _collect_target_names(gen.target), ik)
            elt = cur.value if isinstance(cur, ast.DictComp) else cur.elt
            return {"nested"} if _rec(elt, comp_aliases) else set()
        if isinstance(cur, ast.Call):
            if isinstance(cur.func, ast.Name) and cur.func.id in alias_funcs:
                return {"unknown"}
            recv_kinds: set[str] = set()
            if isinstance(cur.func, ast.Attribute):
                recv_kinds = _rec(cur.func.value, cur_aliases)
            elif not isinstance(cur.func, ast.Name):
                recv_kinds = _rec(cur.func, cur_aliases)
            arg_exprs = list(cur.args) + [kw.value for kw in cur.keywords]
            arg_kinds: set[str] = set()
            for a in arg_exprs:
                arg_kinds.update(_rec(a, cur_aliases))
            call_kinds = recv_kinds | arg_kinds
            if not call_kinds:
                return set()

            if isinstance(cur.func, ast.Name) and cur.func.id in param_alias_funcs:
                return arg_kinds

            if not isinstance(cur.func, (ast.Name, ast.Attribute)):
                return recv_kinds

            resolved = _resolve_callable_name(cur.func, module_bindings, func_bindings, shadowed)
            fn_name = (
                cur.func.id
                if isinstance(cur.func, ast.Name) and cur.func.id not in shadowed
                else None
            )
            has_true_copy = any(
                kw.arg == "copy" and isinstance(kw.value, ast.Constant) and kw.value.value is True
                for kw in cur.keywords
            )
            has_false_copy = any(
                kw.arg == "copy"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value is not None
                and not kw.value.value
                for kw in cur.keywords
            )
            has_non_true_copy = any(
                kw.arg == "copy" and not (isinstance(kw.value, ast.Constant) and kw.value.value is True)
                for kw in cur.keywords
            )

            if fn_name in ("list", "tuple", "set", "sorted") and not recv_kinds:
                if arg_kinds <= {"list", "ndarray", "series", "dataframe"}:
                    return set()
                return arg_kinds
            if fn_name == "dict" and not recv_kinds:
                if arg_kinds <= {"list", "ndarray", "series"}:
                    return set()
                return arg_kinds
            if fn_name in ("iter", "next") and not recv_kinds:
                return arg_kinds & {"nested", "dict", "unknown"}
            if fn_name in ("min", "max") and not recv_kinds:
                return arg_kinds & {"nested", "unknown"}
            if fn_name in ("zip", "enumerate", "reversed") and not recv_kinds:
                if arg_kinds <= {"list", "ndarray", "series", "dataframe"}:
                    return set()
                return {"nested"}
            if resolved == "copy.deepcopy":
                return set()
            if resolved == "copy.copy":
                if arg_kinds <= {"list", "ndarray", "dataframe", "series"}:
                    return set()
                return arg_kinds
            if isinstance(cur.func, ast.Attribute) and cur.func.attr == "copy" and not cur.args:
                has_deep_false = any(
                    kw.arg == "deep" and not (isinstance(kw.value, ast.Constant) and kw.value.value is True)
                    for kw in cur.keywords
                )
                if not has_deep_false and recv_kinds <= {"list", "ndarray", "dataframe", "series"}:
                    return set()
                return recv_kinds
            if isinstance(cur.func, ast.Attribute) and recv_kinds:
                attr = cur.func.attr
                if attr == "get" and (recv_kinds & {"dict", "nested", "dataframe", "unknown"}):
                    if recv_kinds == {"dict"}:
                        return {"list"} | arg_kinds
                    if recv_kinds == {"dataframe"}:
                        return {"series"} | arg_kinds
                    return recv_kinds | arg_kinds
                if attr in ("items", "values") and (
                    recv_kinds & {"dict", "nested", "dataframe", "unknown"}
                ):
                    return {"nested"}
                if attr == "to_numpy" and (
                    recv_kinds & {"dataframe", "series", "ndarray", "unknown"}
                ):
                    return set() if has_true_copy else {"ndarray"}
                if attr == "xs" and (recv_kinds & {"dataframe", "series", "unknown"}):
                    return recv_kinds
                if attr == "astype" and (
                    recv_kinds & {"ndarray", "dataframe", "series", "unknown"}
                ):
                    return (recv_kinds - {"list"}) if has_non_true_copy else set()
                if attr == "view" and (recv_kinds & {"ndarray", "unknown"}):
                    return recv_kinds - {"list"}
                if attr in _NDARRAY_VIEW_METHODS and (
                    recv_kinds & {"ndarray", "dataframe", "series", "unknown"}
                ):
                    return recv_kinds - {"list"}
                if attr in ("head", "tail", "pipe") and (
                    recv_kinds & {"dataframe", "series", "unknown"}
                ):
                    return recv_kinds - {"list"}
                if attr == "to_frame" and (recv_kinds & {"series", "unknown"}):
                    return {"dataframe"}
                if attr in ("iterrows", "itertuples") and (
                    recv_kinds & {"dataframe", "unknown"}
                ):
                    return {"nested"}
            if (
                has_false_copy
                and resolved not in ("numpy.array", "pandas.DataFrame", "pandas.Series")
                and not (isinstance(cur.func, ast.Attribute) and cur.func.attr == "astype")
            ):
                return call_kinds
            if resolved == "numpy.array":
                if not has_non_true_copy:
                    return set()
                return arg_kinds
            if resolved in ("numpy.asarray", "numpy.asanyarray"):
                if has_true_copy or (not recv_kinds and arg_kinds <= {"list"}):
                    return set()
                return arg_kinds
            if resolved == "numpy.ascontiguousarray":
                if not recv_kinds and arg_kinds <= {"list"}:
                    return set()
                return arg_kinds
            if resolved in _NUMPY_VIEW_FULL_FUNCS:
                if arg_kinds <= {"list"}:
                    return set()
                return arg_kinds - {"list"}
            if resolved == "pandas.DataFrame":
                if has_true_copy:
                    return set()
                if not has_false_copy and not recv_kinds:
                    if all(
                        isinstance(a, ast.Dict)
                        or (
                            isinstance(a, ast.Call)
                            and isinstance(a.func, ast.Name)
                            and a.func.id == "dict"
                        )
                        or _rec(a, cur_aliases) <= {"list", "dict"}
                        for a in arg_exprs
                    ):
                        return set()
                return arg_kinds
            if resolved == "pandas.Series":
                if has_true_copy:
                    return set()
                if not has_false_copy and not recv_kinds and arg_kinds <= {"list", "dict"}:
                    return set()
                return arg_kinds
            return set()
        return set()

    return _rec(node, aliases)


def _find_expr_mutation_error(
    root: ast.AST,
    names: Mapping[str, set[str]],
    *,
    cell_idx: int,
    alias_funcs: set[str],
    param_alias_funcs: set[str] = frozenset(),  # type: ignore[assignment]
    vars_targets: set[str],
    module_bindings: dict[str, str],
    func_bindings: dict[str, str],
    shadowed: set[str],
    mutating_funcs: dict[str, tuple[bool, bool]],
    persistent_aliases: dict[str, set[str]] | None = None,
) -> str | None:
    if not names:
        return None

    def _has_alias(expr: ast.AST, local_aliases: Mapping[str, set[str]]) -> bool:
        return bool(
            _expr_alias_kinds(
                expr,
                aliases=local_aliases,
                alias_funcs=alias_funcs,
                param_alias_funcs=param_alias_funcs,
                vars_targets=vars_targets,
                module_bindings=module_bindings,
                func_bindings=func_bindings,
                shadowed=shadowed,
            )
        )

    def _visit(node: ast.AST, local_aliases: dict[str, set[str]]) -> str | None:
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            comp_aliases: dict[str, set[str]] = {k: set(v) for k, v in local_aliases.items()}
            for gen in node.generators:
                err = _visit(gen.iter, comp_aliases)
                if err is not None:
                    return err
                if not _is_scalar_iter_expr(gen.iter, vars_targets):
                    ik = (
                        _expr_alias_kinds(
                            gen.iter,
                            aliases=comp_aliases,
                            alias_funcs=alias_funcs,
                            param_alias_funcs=param_alias_funcs,
                            vars_targets=vars_targets,
                            module_bindings=module_bindings,
                            func_bindings=func_bindings,
                            shadowed=shadowed,
                        )
                        - {"list", "dict", "dataframe", "series"}
                    )
                    if ik:
                        _merge_alias_kinds(comp_aliases, _collect_target_names(gen.target), ik)
                for cond in gen.ifs:
                    err = _visit(cond, comp_aliases)
                    if err is not None:
                        return err
            if isinstance(node, ast.DictComp):
                err = _visit(node.key, comp_aliases)
                if err is not None:
                    return err
                return _visit(node.value, comp_aliases)
            return _visit(node.elt, comp_aliases)

        if isinstance(node, ast.NamedExpr):
            err = _visit(node.value, local_aliases)
            if err is not None:
                return err
            kinds = _expr_alias_kinds(
                node.value,
                aliases=local_aliases,
                alias_funcs=alias_funcs,
                param_alias_funcs=param_alias_funcs,
                vars_targets=vars_targets,
                module_bindings=module_bindings,
                func_bindings=func_bindings,
                shadowed=shadowed,
            )
            if kinds:
                _merge_alias_kinds(local_aliases, {node.target.id}, kinds)
                if persistent_aliases is not None:
                    _merge_alias_kinds(persistent_aliases, {node.target.id}, kinds)
            return None

        if isinstance(node, ast.AugAssign):
            root_id = _root_target_name(node.target)
            if (root_id is not None and root_id in local_aliases) or (
                root_id is None
                and isinstance(node.target, (ast.Subscript, ast.Attribute))
                and _has_alias(node.target.value, local_aliases)
            ):
                return f"Target/alias has conditional, mutated, or dynamic augmented assignment in .ipynb cell {cell_idx}"
        elif isinstance(node, (ast.Subscript, ast.Attribute)) and isinstance(node.ctx, (ast.Store, ast.Del)):
            root_id = _root_target_name(node)
            if (root_id is not None and root_id in local_aliases) or (
                root_id is None and _has_alias(node.value, local_aliases)
            ):
                return f"Target/alias has conditional, mutated, or dynamic write in .ipynb cell {cell_idx}"
        elif isinstance(node, ast.Attribute) and node.attr in _MUTATING_METHOD_NAMES:
            root_id = _root_target_name(node)
            if (root_id is not None and root_id in local_aliases) or (
                root_id is None and _has_alias(node.value, local_aliases)
            ):
                return f"Target/alias has conditional, mutated, or dynamic method access .{node.attr} in .ipynb cell {cell_idx}"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                if node.func.attr in _MUTATING_METHOD_NAMES or _call_has_inplace_true(node):
                    root_id = _root_target_name(node.func)
                    if (root_id is not None and root_id in local_aliases) or (
                        root_id is None and _has_alias(node.func.value, local_aliases)
                    ):
                        return f"Target/alias has conditional, mutated, or dynamic call .{node.func.attr}() in .ipynb cell {cell_idx}"
                if (
                    isinstance(node.func.value, ast.Name)
                    and node.func.value.id in _UNBOUND_MUTATOR_TYPES
                    and node.func.attr in _MUTATING_METHOD_NAMES
                    and node.args
                    and _has_alias(node.args[0], local_aliases)
                ):
                    return f"Mutating call {node.func.value.id}.{node.func.attr}() on target/alias in .ipynb cell {cell_idx} is forbidden"
                if node.func.attr == "shuffle" and any(
                    _has_alias(a, local_aliases)
                    for a in list(node.args) + [kw.value for kw in node.keywords]
                ):
                    return f"In-place .shuffle() call on target/alias in .ipynb cell {cell_idx} is forbidden"
            elif not isinstance(node.func, (ast.Name, ast.Attribute, ast.Subscript)):
                if _has_alias(node.func, local_aliases):
                    return f"Target/alias has conditional, mutated, or dynamic call in .ipynb cell {cell_idx}"

            resolved = _resolve_callable_name(node.func, module_bindings, func_bindings, shadowed)
            arg_exprs = list(node.args) + [kw.value for kw in node.keywords]
            if any(
                kw.arg in ("out", "where") and _has_alias(kw.value, local_aliases)
                for kw in node.keywords
            ):
                return f"In-place out/where target in .ipynb cell {cell_idx} is forbidden"
            if isinstance(node.func, ast.Attribute) and node.func.attr in _NDARRAY_METHOD_OUT_ARG_INDEX:
                out_idx = _NDARRAY_METHOD_OUT_ARG_INDEX[node.func.attr]
                if len(node.args) > out_idx and _has_alias(node.args[out_idx], local_aliases):
                    return f"In-place method output argument in .{node.func.attr}() in .ipynb cell {cell_idx} is forbidden"
            if resolved and resolved.startswith("numpy."):
                fn_short = resolved.rsplit(".", 1)[-1]
                if fn_short in _NUMPY_INPLACE_FIRST_ARG_FUNCS:
                    target_arg = node.args[0] if node.args else next(
                        (kw.value for kw in node.keywords if kw.arg in ("dst", "a", "arr")), None
                    )
                    if target_arg is not None and _has_alias(target_arg, local_aliases):
                        return f"In-place NumPy call {resolved}() on target/alias in .ipynb cell {cell_idx} is forbidden"
                if any(kw.arg is None for kw in node.keywords) and any(
                    _has_alias(a, local_aliases) for a in arg_exprs
                ):
                    return f"Dynamic **kwargs in NumPy call on target/alias in .ipynb cell {cell_idx} is forbidden"
                if fn_short in _NUMPY_UNARY_OUT_FUNCS and len(node.args) >= 2 and _has_alias(
                    node.args[1], local_aliases
                ):
                    return f"In-place NumPy output argument in {resolved}() in .ipynb cell {cell_idx} is forbidden"
                if fn_short in ("frexp", "modf") and len(node.args) >= 3 and _has_alias(
                    node.args[2], local_aliases
                ):
                    return f"In-place NumPy output argument in {resolved}() in .ipynb cell {cell_idx} is forbidden"
                if fn_short in _NUMPY_BINARY_OUT_FUNCS and len(node.args) >= 3 and _has_alias(
                    node.args[2], local_aliases
                ):
                    return f"In-place NumPy output argument in {resolved}() in .ipynb cell {cell_idx} is forbidden"
                if fn_short == "divmod" and len(node.args) >= 4 and _has_alias(
                    node.args[3], local_aliases
                ):
                    return f"In-place NumPy output argument in {resolved}() in .ipynb cell {cell_idx} is forbidden"
                if fn_short in _NUMPY_OUT_ARG_INDEX:
                    out_idx = _NUMPY_OUT_ARG_INDEX[fn_short]
                    if len(node.args) > out_idx and _has_alias(node.args[out_idx], local_aliases):
                        return f"In-place NumPy output argument in {resolved}() in .ipynb cell {cell_idx} is forbidden"

            if isinstance(node.func, ast.Name) and node.func.id in mutating_funcs:
                mut_param, mut_direct = mutating_funcs[node.func.id]
                if mut_direct or (mut_param and any(_has_alias(a, local_aliases) for a in arg_exprs)):
                    return f"Call to mutating function {node.func.id}() on target/alias in .ipynb cell {cell_idx} is forbidden"

        for child in ast.iter_child_nodes(node):
            err = _visit(child, local_aliases)
            if err is not None:
                return err
        return None

    return _visit(root, {k: set(v) for k, v in names.items()})


def _analyze_func_def(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    all_targets: set[str],
    target_kinds: Mapping[str, str],
    aliases: Mapping[str, set[str]],
    alias_funcs: set[str],
    param_alias_funcs: set[str] = frozenset(),  # type: ignore[assignment]
    mutating_funcs: dict[str, tuple[bool, bool]],
    vars_targets: set[str],
    module_bindings: dict[str, str],
    func_bindings: dict[str, str],
    shadowed: set[str],
) -> tuple[bool, bool, bool, bool]:
    params: set[str] = {
        a.arg for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)
    }
    if fn.args.vararg is not None:
        params.add(fn.args.vararg.arg)
    if fn.args.kwarg is not None:
        params.add(fn.args.kwarg.arg)

    param_aliases: dict[str, set[str]] = {p: {"unknown"} for p in params}
    body_aliases: dict[str, set[str]] = {k: set(v) for k, v in aliases.items()}
    for t in all_targets:
        body_aliases.setdefault(t, set()).add(target_kinds.get(t, "unknown"))

    body_mod = ast.Module(body=fn.body, type_ignores=[])
    changed = True
    while changed:
        changed = False
        for sub in ast.walk(body_mod):
            if isinstance(sub, ast.Assign):
                pk = _expr_alias_kinds(
                    sub.value,
                    aliases=param_aliases,
                    alias_funcs=alias_funcs,
                    param_alias_funcs=param_alias_funcs,
                    vars_targets=vars_targets,
                    module_bindings=module_bindings,
                    func_bindings=func_bindings,
                    shadowed=shadowed,
                )
                bk = _expr_alias_kinds(
                    sub.value,
                    aliases=body_aliases,
                    alias_funcs=alias_funcs,
                    param_alias_funcs=param_alias_funcs,
                    vars_targets=vars_targets,
                    module_bindings=module_bindings,
                    func_bindings=func_bindings,
                    shadowed=shadowed,
                )
                for t in sub.targets:
                    tnames = _collect_target_names(t)
                    if _merge_alias_kinds(param_aliases, tnames, pk):
                        changed = True
                    if _merge_alias_kinds(body_aliases, tnames, bk):
                        changed = True
            elif isinstance(sub, ast.AnnAssign) and sub.value is not None:
                tnames = _collect_target_names(sub.target)
                pk = _expr_alias_kinds(
                    sub.value,
                    aliases=param_aliases,
                    alias_funcs=alias_funcs,
                    param_alias_funcs=param_alias_funcs,
                    vars_targets=vars_targets,
                    module_bindings=module_bindings,
                    func_bindings=func_bindings,
                    shadowed=shadowed,
                )
                bk = _expr_alias_kinds(
                    sub.value,
                    aliases=body_aliases,
                    alias_funcs=alias_funcs,
                    param_alias_funcs=param_alias_funcs,
                    vars_targets=vars_targets,
                    module_bindings=module_bindings,
                    func_bindings=func_bindings,
                    shadowed=shadowed,
                )
                if _merge_alias_kinds(param_aliases, tnames, pk):
                    changed = True
                if _merge_alias_kinds(body_aliases, tnames, bk):
                    changed = True
            elif isinstance(sub, (ast.For, ast.AsyncFor)) and not _is_scalar_iter_expr(sub.iter, vars_targets):
                tnames = _collect_target_names(sub.target)
                pk = (
                    _expr_alias_kinds(
                        sub.iter,
                        aliases=param_aliases,
                        alias_funcs=alias_funcs,
                        param_alias_funcs=param_alias_funcs,
                        vars_targets=vars_targets,
                        module_bindings=module_bindings,
                        func_bindings=func_bindings,
                        shadowed=shadowed,
                    )
                    - {"list", "dict", "dataframe", "series"}
                )
                bk = (
                    _expr_alias_kinds(
                        sub.iter,
                        aliases=body_aliases,
                        alias_funcs=alias_funcs,
                        param_alias_funcs=param_alias_funcs,
                        vars_targets=vars_targets,
                        module_bindings=module_bindings,
                        func_bindings=func_bindings,
                        shadowed=shadowed,
                    )
                    - {"list", "dict", "dataframe", "series"}
                )
                if _merge_alias_kinds(param_aliases, tnames, pk):
                    changed = True
                if _merge_alias_kinds(body_aliases, tnames, bk):
                    changed = True
            elif isinstance(sub, ast.NamedExpr):
                pk = _expr_alias_kinds(
                    sub.value,
                    aliases=param_aliases,
                    alias_funcs=alias_funcs,
                    param_alias_funcs=param_alias_funcs,
                    vars_targets=vars_targets,
                    module_bindings=module_bindings,
                    func_bindings=func_bindings,
                    shadowed=shadowed,
                )
                bk = _expr_alias_kinds(
                    sub.value,
                    aliases=body_aliases,
                    alias_funcs=alias_funcs,
                    param_alias_funcs=param_alias_funcs,
                    vars_targets=vars_targets,
                    module_bindings=module_bindings,
                    func_bindings=func_bindings,
                    shadowed=shadowed,
                )
                if _merge_alias_kinds(param_aliases, {sub.target.id}, pk):
                    changed = True
                if _merge_alias_kinds(body_aliases, {sub.target.id}, bk):
                    changed = True
            elif isinstance(sub, ast.Match):
                pk = _expr_alias_kinds(
                    sub.subject,
                    aliases=param_aliases,
                    alias_funcs=alias_funcs,
                    param_alias_funcs=param_alias_funcs,
                    vars_targets=vars_targets,
                    module_bindings=module_bindings,
                    func_bindings=func_bindings,
                    shadowed=shadowed,
                )
                bk = _expr_alias_kinds(
                    sub.subject,
                    aliases=body_aliases,
                    alias_funcs=alias_funcs,
                    param_alias_funcs=param_alias_funcs,
                    vars_targets=vars_targets,
                    module_bindings=module_bindings,
                    func_bindings=func_bindings,
                    shadowed=shadowed,
                )
                for case in sub.cases:
                    tnames = _collect_target_names(case.pattern)
                    if _merge_alias_kinds(param_aliases, tnames, pk):
                        changed = True
                    if _merge_alias_kinds(body_aliases, tnames, bk):
                        changed = True

    returns_alias = False
    returns_param_alias = False
    for sub in ast.walk(body_mod):
        val: ast.expr | None = None
        if isinstance(sub, (ast.Return, ast.Yield)):
            val = sub.value
        elif isinstance(sub, ast.YieldFrom):
            val = sub.value
        if val is not None:
            if _expr_alias_kinds(
                val,
                aliases=body_aliases,
                alias_funcs=alias_funcs,
                param_alias_funcs=param_alias_funcs,
                vars_targets=vars_targets,
                module_bindings=module_bindings,
                func_bindings=func_bindings,
                shadowed=shadowed,
            ):
                returns_alias = True
            if _expr_alias_kinds(
                val,
                aliases=param_aliases,
                alias_funcs=alias_funcs,
                param_alias_funcs=param_alias_funcs,
                vars_targets=vars_targets,
                module_bindings=module_bindings,
                func_bindings=func_bindings,
                shadowed=shadowed,
            ):
                returns_param_alias = True

    mutates_param = (
        _find_expr_mutation_error(
            body_mod,
            param_aliases,
            cell_idx=0,
            alias_funcs=alias_funcs,
            param_alias_funcs=param_alias_funcs,
            vars_targets=vars_targets,
            module_bindings=module_bindings,
            func_bindings=func_bindings,
            shadowed=shadowed,
            mutating_funcs=mutating_funcs,
        )
        is not None
    )
    direct_aliases: dict[str, set[str]] = {k: set(v) for k, v in aliases.items()}
    for t in all_targets:
        direct_aliases.setdefault(t, set()).add(target_kinds.get(t, "unknown"))
    mutates_target_directly = (
        _find_expr_mutation_error(
            body_mod,
            direct_aliases,
            cell_idx=0,
            alias_funcs=alias_funcs,
            param_alias_funcs=param_alias_funcs,
            vars_targets=vars_targets,
            module_bindings=module_bindings,
            func_bindings=func_bindings,
            shadowed=shadowed,
            mutating_funcs=mutating_funcs,
        )
        is not None
    )
    if mutates_param:
        default_nodes = list(fn.args.defaults) + [d for d in fn.args.kw_defaults if d is not None]
        if any(
            _expr_alias_kinds(
                d,
                aliases=direct_aliases,
                alias_funcs=alias_funcs,
                param_alias_funcs=param_alias_funcs,
                vars_targets=vars_targets,
                module_bindings=module_bindings,
                func_bindings=func_bindings,
                shadowed=shadowed,
            )
            for d in default_nodes
        ):
            mutates_target_directly = True
    return returns_alias, returns_param_alias, mutates_param, mutates_target_directly


def _validate_ipynb_honest_safety(
    *,
    cell_trees: dict[int, ast.Module],
    target_def_cell: dict[str, int],
    target_kinds: dict[str, str],
    vars_targets: set[str],
    cell_magic_lines: Mapping[int, list[tuple[str, str]]] = (),  # type: ignore[assignment]
) -> None:
    if not target_def_cell:
        return
    all_targets = set(target_def_cell.keys())
    min_target_cell = min(target_def_cell.values())

    module_bindings: dict[str, str] = {}
    func_bindings: dict[str, str] = {}
    deser_direct_names: set[str] = set()
    deser_instances: set[str] = set()
    shadowed: set[str] = set()
    aliases: dict[str, set[str]] = {}
    alias_funcs: set[str] = set()
    param_alias_funcs: set[str] = set()
    mutating_funcs: dict[str, tuple[bool, bool]] = {}
    forbidden_resolved_attrs = frozenset(
        {
            "sys.modules",
            "importlib.import_module",
            "inspect.currentframe",
            "builtins.exec",
            "builtins.eval",
            "builtins.globals",
            "builtins.locals",
            "builtins.vars",
            "builtins.__import__",
        }
    )

    def _record_import(node: ast.Import | ast.ImportFrom, *, in_post_region: bool, cell_idx: int) -> None:
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod_root = alias.name.split(".", 1)[0]
                if in_post_region and mod_root in _DESERIALISER_MODULE_ROOTS:
                    raise DataTableError(
                        f"Deserialiser import {alias.name!r} in .ipynb cell {cell_idx} is forbidden"
                    )
                bound = alias.asname or mod_root
                module_bindings[bound] = alias.name if alias.asname else mod_root
                shadowed.discard(bound)
                if bound not in all_targets:
                    aliases.pop(bound, None)
        else:
            mod_name = node.module or ""
            mod_root = mod_name.split(".", 1)[0]
            if in_post_region and (
                mod_root in _DESERIALISER_MODULE_ROOTS
                or any((mod_name, a.name) in _DESERIALISER_MODULE_ATTRS for a in node.names)
            ):
                raise DataTableError(
                    f"Deserialiser import from {mod_name!r} in .ipynb cell {cell_idx} is forbidden"
                )
            for alias in node.names:
                if alias.name == "*":
                    if mod_root in ("pickle", "_pickle", "cPickle", "dill", "cloudpickle", "marshal"):
                        deser_direct_names.update({"load", "loads", "Unpickler"})
                    elif mod_root in ("yaml", "_yaml", "ruamel"):
                        deser_direct_names.update({"load", "unsafe_load", "full_load", "load_all"})
                    continue
                bound = alias.asname or alias.name
                full = f"{mod_name}.{alias.name}" if mod_name else alias.name
                func_bindings[bound] = full
                if (mod_name, alias.name) in _DESERIALISER_MODULE_ATTRS:
                    deser_direct_names.add(bound)
                shadowed.discard(bound)
                if bound not in all_targets:
                    aliases.pop(bound, None)

    def _check_namespace_attrs(stmt: ast.AST, cell_idx: int) -> None:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Attribute):
                resolved_attr = _resolve_attr_chain(node, module_bindings, shadowed)
                if resolved_attr in forbidden_resolved_attrs:
                    raise DataTableError(
                        f"Dynamic namespace reference {resolved_attr} in .ipynb cell {cell_idx} is forbidden"
                    )

    def _check_deserialisers(stmt: ast.AST, cell_idx: int) -> None:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Call):
                resolved = _resolve_callable_name(node.func, module_bindings, func_bindings, shadowed)
                if resolved in _DESERIALISER_FULL_FUNCS:
                    raise DataTableError(
                        f"Deserialiser call {resolved}() in .ipynb cell {cell_idx} is forbidden"
                    )
                if resolved in _NP_LOAD_FULL_FUNCS and not _is_safe_np_load_call(node):
                    raise DataTableError(
                        f"Unsafe np.load() in .ipynb cell {cell_idx}: allow_pickle must be False"
                    )
                if isinstance(node.func, ast.Name) and node.func.id in deser_direct_names:
                    raise DataTableError(
                        f"Deserialiser call {node.func.id}() in .ipynb cell {cell_idx} is forbidden"
                    )
                if isinstance(node.func, ast.Attribute):
                    if node.func.attr in ("read_pickle", "read_hdf", "HDFStore"):
                        raise DataTableError(
                            f"Deserialiser call .{node.func.attr}() in .ipynb cell {cell_idx} is forbidden"
                        )
                    if (
                        isinstance(node.func.value, ast.Name)
                        and node.func.value.id in deser_instances
                        and node.func.attr in ("load", "loads")
                    ):
                        raise DataTableError(
                            f"Deserialiser call {node.func.value.id}.{node.func.attr}() in .ipynb cell {cell_idx} is forbidden"
                        )
            elif isinstance(node, ast.Attribute):
                resolved_attr = _resolve_attr_chain(node, module_bindings, shadowed)
                if resolved_attr in _DESERIALISER_FULL_FUNCS or node.attr in ("read_pickle", "read_hdf", "HDFStore"):
                    raise DataTableError(
                        f"Deserialiser reference in .ipynb cell {cell_idx} is forbidden"
                    )

    def _alias_kinds(expr: ast.AST) -> set[str]:
        return _expr_alias_kinds(
            expr,
            aliases=aliases,
            alias_funcs=alias_funcs,
            param_alias_funcs=param_alias_funcs,
            vars_targets=vars_targets,
            module_bindings=module_bindings,
            func_bindings=func_bindings,
            shadowed=shadowed,
        )

    def _propagate_stmt_aliases(stmt: ast.stmt, *, in_branch: bool) -> bool:
        changed = False
        if isinstance(stmt, ast.Assign):
            if isinstance(stmt.value, ast.Lambda):
                if _expr_alias_kinds(
                    stmt.value.body,
                    aliases=aliases | {t: {target_kinds.get(t, "unknown")} for t in all_targets if t not in aliases},
                    alias_funcs=alias_funcs,
                    param_alias_funcs=param_alias_funcs,
                    vars_targets=vars_targets,
                    module_bindings=module_bindings,
                    func_bindings=func_bindings,
                    shadowed=shadowed,
                ):
                    for t in stmt.targets:
                        before = len(alias_funcs)
                        alias_funcs.update(_collect_target_names(t))
                        if len(alias_funcs) != before:
                            changed = True
                lam_params = {
                    a.arg for a in (*stmt.value.args.posonlyargs, *stmt.value.args.args, *stmt.value.args.kwonlyargs)
                }
                if stmt.value.args.vararg is not None:
                    lam_params.add(stmt.value.args.vararg.arg)
                if stmt.value.args.kwarg is not None:
                    lam_params.add(stmt.value.args.kwarg.arg)
                if lam_params and _expr_alias_kinds(
                    stmt.value.body,
                    aliases={p: {"unknown"} for p in lam_params},
                    alias_funcs=alias_funcs,
                    param_alias_funcs=param_alias_funcs,
                    vars_targets=vars_targets,
                    module_bindings=module_bindings,
                    func_bindings=func_bindings,
                    shadowed=shadowed,
                ):
                    for t in stmt.targets:
                        before_p = len(param_alias_funcs)
                        param_alias_funcs.update(_collect_target_names(t))
                        if len(param_alias_funcs) != before_p:
                            changed = True
            else:
                kinds = _alias_kinds(stmt.value)
                if kinds:
                    for t in stmt.targets:
                        if _merge_alias_kinds(aliases, _collect_target_names(t), kinds):
                            changed = True
                elif not in_branch:
                    for t in stmt.targets:
                        if isinstance(t, ast.Name) and t.id not in all_targets:
                            aliases.pop(t.id, None)
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            kinds = _alias_kinds(stmt.value)
            if kinds:
                if _merge_alias_kinds(aliases, _collect_target_names(stmt.target), kinds):
                    changed = True
            elif not in_branch and isinstance(stmt.target, ast.Name) and stmt.target.id not in all_targets:
                aliases.pop(stmt.target.id, None)
        elif isinstance(stmt, ast.AugAssign):
            kinds = _alias_kinds(stmt.value)
            if _merge_alias_kinds(aliases, _collect_target_names(stmt.target), kinds):
                changed = True
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            if not _is_scalar_iter_expr(stmt.iter, vars_targets):
                kinds = _alias_kinds(stmt.iter) - {"list", "dict", "dataframe", "series"}
                if _merge_alias_kinds(aliases, _collect_target_names(stmt.target), kinds):
                    changed = True
        elif isinstance(stmt, ast.Match):
            kinds = _alias_kinds(stmt.subject)
            if kinds:
                for case in stmt.cases:
                    if _merge_alias_kinds(aliases, _collect_target_names(case.pattern), kinds):
                        changed = True
        return changed

    def _propagate_loop_fixpoint(stmts: list[ast.stmt]) -> None:
        loop_mod = ast.Module(body=stmts, type_ignores=[])
        changed = True
        while changed:
            changed = False
            for sub in ast.walk(loop_mod):
                if isinstance(sub, ast.stmt):
                    if _propagate_stmt_aliases(sub, in_branch=True):
                        changed = True
                elif isinstance(sub, ast.NamedExpr):
                    kinds = _alias_kinds(sub.value)
                    if _merge_alias_kinds(aliases, {sub.target.id}, kinds):
                        changed = True

    def _walk_stmt(stmt: ast.stmt, cell_idx: int, in_post_region: bool, *, in_branch: bool = False) -> None:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            _record_import(stmt, in_post_region=in_post_region, cell_idx=cell_idx)
            return

        _check_namespace_attrs(stmt, cell_idx)
        if in_post_region:
            _check_deserialisers(stmt, cell_idx)

        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            shadowed.add(stmt.name)
            ret_alias, ret_param_alias, mut_param, mut_direct = _analyze_func_def(
                stmt,
                all_targets=all_targets,
                target_kinds=target_kinds,
                aliases=aliases,
                alias_funcs=alias_funcs,
                param_alias_funcs=param_alias_funcs,
                mutating_funcs=mutating_funcs,
                vars_targets=vars_targets,
                module_bindings=module_bindings,
                func_bindings=func_bindings,
                shadowed=shadowed,
            )
            if ret_alias:
                alias_funcs.add(stmt.name)
            if ret_param_alias:
                param_alias_funcs.add(stmt.name)
            if mut_param or mut_direct:
                mutating_funcs[stmt.name] = (mut_param, mut_direct)
            return

        if isinstance(stmt, ast.ClassDef):
            shadowed.add(stmt.name)
            return

        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and target_def_cell.get(stmt.targets[0].id) == cell_idx
        ):
            tname = stmt.targets[0].id
            _merge_alias_kinds(aliases, {tname}, {target_kinds.get(tname, "unknown")})
            return
        if (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.value is not None
            and target_def_cell.get(stmt.target.id) == cell_idx
        ):
            tname = stmt.target.id
            _merge_alias_kinds(aliases, {tname}, {target_kinds.get(tname, "unknown")})
            return

        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            if isinstance(stmt.value, ast.Call):
                resolved_rhs = _resolve_callable_name(stmt.value.func, module_bindings, func_bindings, shadowed)
                if resolved_rhs in _DESERIALISER_FULL_FUNCS and resolved_rhs.endswith(".Unpickler"):
                    deser_instances.add(stmt.targets[0].id)

        if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            _propagate_stmt_aliases(stmt, in_branch=True)
            _propagate_loop_fixpoint(stmt.body)

        if aliases:
            err = _find_expr_mutation_error(
                stmt,
                aliases,
                cell_idx=cell_idx,
                alias_funcs=alias_funcs,
                param_alias_funcs=param_alias_funcs,
                vars_targets=vars_targets,
                module_bindings=module_bindings,
                func_bindings=func_bindings,
                shadowed=shadowed,
                mutating_funcs=mutating_funcs,
                persistent_aliases=aliases,
            )
            if err is not None:
                raise DataTableError(err)

        _propagate_stmt_aliases(stmt, in_branch=in_branch)

        for sub_list_attr in ("body", "orelse", "finalbody"):
            sub_stmts = getattr(stmt, sub_list_attr, None)
            if isinstance(sub_stmts, list):
                for sub_s in sub_stmts:
                    if isinstance(sub_s, ast.stmt):
                        _walk_stmt(sub_s, cell_idx, in_post_region, in_branch=True)
        if isinstance(stmt, ast.Try):
            for handler in stmt.handlers:
                for sub_s in handler.body:
                    _walk_stmt(sub_s, cell_idx, in_post_region, in_branch=True)
        if isinstance(stmt, ast.Match):
            for case in stmt.cases:
                for sub_s in case.body:
                    _walk_stmt(sub_s, cell_idx, in_post_region, in_branch=True)

    magic_map = dict(cell_magic_lines) if cell_magic_lines else {}
    for cell_idx in sorted(cell_trees):
        in_post_region = cell_idx >= min_target_cell
        for stmt in cell_trees[cell_idx].body:
            _walk_stmt(stmt, cell_idx, in_post_region)
        for magic_name, stripped_line in magic_map.get(cell_idx, ()):
            if magic_name in _PYTHON_EXEC_LINE_MAGICS or "=" in stripped_line:
                for v in aliases:
                    if re.search(rf"\b{re.escape(v)}\b", stripped_line):
                        raise DataTableError(
                            f"IPython magic line in .ipynb cell {cell_idx} references/assigns a target or alias {v!r}"
                        )


def _check_cell_token_cap(src_text: str, cell_idx: int, *, max_tokens: int) -> None:
    tok_count = 0
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src_text).readline):
            tok_count += 1
            if tok_count > max_tokens:
                raise HostileInputError(
                    f"Notebook cell {cell_idx} exceeds hard cap of {max_tokens} tokens"
                )
            if tok.type == tokenize.COMMENT and _NON_PYTHON_LINEBREAK_RE.search(tok.string):
                raise DataTableError(
                    f"Comment in .ipynb cell {cell_idx} contains non-newline line-break characters"
                )
    except (tokenize.TokenError, IndentationError):
        return


def _collect_cell_assignments(
    tree: ast.Module,
    requested_names: set[str],
    cell_idx: int,
) -> dict[str, ast.expr]:
    top_assigns: dict[str, list[ast.expr]] = {}
    dynamic_names: set[str] = set()
    seen_targets: set[str] = set()
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
        ):
            target_id = stmt.targets[0].id
            if target_id in requested_names:
                seen_targets.add(target_id)
                top_assigns.setdefault(target_id, []).append(stmt.value)
            dynamic_names.update(_collect_written_names_in_node(stmt.value) & requested_names)
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.value is not None
        ):
            target_id = stmt.target.id
            if target_id in requested_names:
                seen_targets.add(target_id)
                top_assigns.setdefault(target_id, []).append(stmt.value)
            dynamic_names.update(_collect_written_names_in_node(stmt.value) & requested_names)
        elif isinstance(stmt, ast.ImportFrom) and any(a.name == "*" for a in stmt.names):
            dynamic_names.update(seen_targets)
        else:
            if any(
                isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names)
                for n in ast.walk(stmt)
            ):
                dynamic_names.update(requested_names)
            dynamic_names.update(_collect_written_names_in_node(stmt) & requested_names)

    out: dict[str, ast.expr] = {}
    for name in requested_names:
        if name in dynamic_names:
            raise DataTableError(
                f"Variable {name!r} has conditional, mutated, or dynamic assignment in cell {cell_idx}"
            )
        exprs = top_assigns.get(name, [])
        if len(exprs) > 1:
            raise DataTableError(f"Variable {name!r} is assigned multiple times in cell {cell_idx}")
        if len(exprs) == 1:
            out[name] = exprs[0]
    return out


def _static_dtype_kind(node: ast.AST) -> str | None:
    float64_names = {"float", "float64", "double", "f8", "<f8", "=f8"}
    object_names = {"object", "object_", "O", "|O"}
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        s = node.value.strip()
        if s in float64_names:
            return "float64"
        if s in object_names:
            return "object"
        return None
    if isinstance(node, ast.Name):
        if node.id == "float":
            return "float64"
        if node.id == "object":
            return "object"
        return None
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id in ("np", "numpy", "pd", "pandas")
        and node.attr.isidentifier()
    ):
        if node.attr in ("float64", "double"):
            return "float64"
        if node.attr in ("object_", "object"):
            return "object"
        return None
    return None


def _is_static_dtype_node(node: ast.AST) -> bool:
    return _static_dtype_kind(node) is not None


def _check_float64_compatible(seq: Any, fn_name: str) -> None:
    if isinstance(seq, list):
        for item in seq:
            _check_float64_compatible(item, fn_name)
        return
    if isinstance(seq, bool) or not isinstance(seq, (int, float)):
        raise DataTableError(
            f"{fn_name}(..., dtype=float64) requires strictly numeric elements (cannot coerce {type(seq).__name__})"
        )
    if isinstance(seq, int) and abs(seq) > (1 << 53):
        raise DataTableError(
            f"{fn_name}(..., dtype=float64) would lose integer precision for {seq}"
        )


def _eval_static_ipynb_expr(
    node: ast.AST,
    *,
    max_elements: int,
    state: dict[str, int],
) -> Any:
    if isinstance(node, ast.Constant):
        val = node.value
        if val is None or isinstance(val, (int, float, bool, str)):
            state["elements"] += 1
            if state["elements"] > max_elements:
                raise HostileInputError(
                    f"Notebook literal element count exceeds hard cap of {max_elements}"
                )
            return val
        raise DataTableError(f"Unsupported literal constant type in .ipynb: {type(val).__name__}")

    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        inner = _eval_static_ipynb_expr(node.operand, max_elements=max_elements, state=state)
        if isinstance(inner, bool) or not isinstance(inner, (int, float)):
            raise DataTableError("Unary +/- in .ipynb is only allowed on numeric literals")
        return inner if isinstance(node.op, ast.UAdd) else -inner

    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        mod, attr = node.value.id, node.attr
        if mod in ("np", "numpy", "math") and attr == "nan":
            state["elements"] += 1
            if state["elements"] > max_elements:
                raise HostileInputError(
                    f"Notebook literal element count exceeds hard cap of {max_elements}"
                )
            return float("nan")
        if mod in ("np", "numpy", "math") and attr == "inf":
            state["elements"] += 1
            if state["elements"] > max_elements:
                raise HostileInputError(
                    f"Notebook literal element count exceeds hard cap of {max_elements}"
                )
            return float("inf")
        raise DataTableError(f"Unsupported attribute access {mod}.{attr} in static .ipynb extraction")

    if isinstance(node, (ast.List, ast.Tuple)):
        items: list[Any] = []
        for elem in node.elts:
            items.append(_eval_static_ipynb_expr(elem, max_elements=max_elements, state=state))
        return items

    if isinstance(node, ast.Dict):
        if any(k is None for k in node.keys):
            raise DataTableError("Dict unpacking (**) is not supported in static .ipynb extraction")
        d: dict[str, Any] = {}
        for k_node, v_node in zip(node.keys, node.values):
            assert k_node is not None
            k_val = _eval_static_ipynb_expr(k_node, max_elements=max_elements, state=state)
            if not isinstance(k_val, str):
                raise DataTableError(f"Dict keys in .ipynb tables must be strings, got {type(k_val).__name__}")
            if k_val in d:
                raise DataTableError(f"Duplicate key {k_val!r} in .ipynb dict literal")
            d[k_val] = _eval_static_ipynb_expr(v_node, max_elements=max_elements, state=state)
        return d

    if isinstance(node, ast.Call):
        if any(isinstance(a, ast.Starred) for a in node.args) or any(kw.arg is None for kw in node.keywords):
            raise DataTableError("Starred (*args/**kwargs) calls are not supported in static .ipynb extraction")

        if isinstance(node.func, ast.Name) and node.func.id in ("list", "tuple", "dict"):
            fn = node.func.id
            if fn in ("list", "tuple"):
                if len(node.args) != 1 or node.keywords:
                    raise DataTableError(f"Static .ipynb {fn}() requires exactly 1 positional literal sequence")
                seq = _eval_static_ipynb_expr(node.args[0], max_elements=max_elements, state=state)
                if not isinstance(seq, list):
                    raise DataTableError(f"Static .ipynb {fn}() argument must be a list/tuple literal")
                return seq
            # dict(...)
            if len(node.args) == 1 and not node.keywords:
                d_val = _eval_static_ipynb_expr(node.args[0], max_elements=max_elements, state=state)
                if not isinstance(d_val, dict):
                    raise DataTableError("Static .ipynb dict() positional argument must be a dict literal")
                return d_val
            if not node.args:
                d_out: dict[str, Any] = {}
                for kw in node.keywords:
                    assert kw.arg is not None
                    if kw.arg in d_out:
                        raise DataTableError(f"Duplicate key {kw.arg!r} in .ipynb dict()")
                    d_out[kw.arg] = _eval_static_ipynb_expr(kw.value, max_elements=max_elements, state=state)
                return d_out
            raise DataTableError("Unsupported dict() call form in static .ipynb extraction")

        if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
            mod = node.func.value.id
            attr = node.func.attr
            if mod in ("np", "numpy") and attr == "array":
                if len(node.args) != 1:
                    raise DataTableError("Static .ipynb np.array() requires 1 positional sequence literal")
                dtype_kind: str | None = None
                for kw in node.keywords:
                    if kw.arg != "dtype" or not _is_static_dtype_node(kw.value):
                        raise DataTableError(f"Unsupported np.array() keyword argument {kw.arg!r} in .ipynb")
                    dtype_kind = _static_dtype_kind(kw.value)
                seq = _eval_static_ipynb_expr(node.args[0], max_elements=max_elements, state=state)
                if not isinstance(seq, list):
                    raise DataTableError("np.array() argument must be a literal list/tuple")
                if dtype_kind == "float64":
                    _check_float64_compatible(seq, "np.array")
                return seq
            if mod in ("pd", "pandas") and attr == "Series":
                if len(node.args) != 1:
                    raise DataTableError("Static .ipynb pd.Series() requires 1 positional sequence literal")
                dtype_kind = None
                for kw in node.keywords:
                    if kw.arg == "name":
                        name_val = _eval_static_ipynb_expr(kw.value, max_elements=max_elements, state=state)
                        if not isinstance(name_val, str):
                            raise DataTableError("pd.Series(name=...) must be a string literal")
                    elif kw.arg == "dtype" and _is_static_dtype_node(kw.value):
                        dtype_kind = _static_dtype_kind(kw.value)
                    else:
                        raise DataTableError(f"Unsupported pd.Series() keyword argument {kw.arg!r} in .ipynb")
                seq = _eval_static_ipynb_expr(node.args[0], max_elements=max_elements, state=state)
                if not isinstance(seq, list):
                    raise DataTableError("pd.Series() argument must be a literal list/tuple")
                if dtype_kind == "float64":
                    _check_float64_compatible(seq, "pd.Series")
                return seq
            if mod in ("pd", "pandas") and attr == "DataFrame":
                kw_map: dict[str, ast.AST] = {}
                for kw in node.keywords:
                    assert kw.arg is not None
                    if kw.arg not in ("data", "columns"):
                        raise DataTableError(f"Unsupported pd.DataFrame() keyword argument {kw.arg!r} in .ipynb")
                    kw_map[kw.arg] = kw.value
                if len(node.args) == 1 and "data" not in kw_map:
                    data_node = node.args[0]
                elif not node.args and "data" in kw_map:
                    data_node = kw_map["data"]
                else:
                    raise DataTableError("Static .ipynb pd.DataFrame() requires a single 'data' literal argument")
                data_val = _eval_static_ipynb_expr(data_node, max_elements=max_elements, state=state)
                cols_val: list[str] | None = None
                if "columns" in kw_map:
                    raw_cols = _eval_static_ipynb_expr(kw_map["columns"], max_elements=max_elements, state=state)
                    if not isinstance(raw_cols, list) or not all(isinstance(c, str) for c in raw_cols):
                        raise DataTableError("pd.DataFrame(columns=...) must be a list of column-name strings")
                    cols_val = raw_cols
                return _DataFrameLiteral(data_val, cols_val)

        raise DataTableError(
            f"Dynamic or unsupported call {ast.unparse(node.func)!r} cannot be extracted statically from .ipynb"
        )

    raise DataTableError(
        f"Unsupported non-literal AST construct {type(node).__name__} in static .ipynb extraction"
    )


def _is_scalar_cell(val: Any) -> bool:
    return val is None or isinstance(val, (int, float, bool, str))


def _check_unique_normalized_headers(raw_headers: list[str], *, max_cols: int) -> list[str]:
    if not raw_headers:
        raise DataTableError("Extracted .ipynb table has no columns")
    if len(raw_headers) > max_cols:
        raise HostileInputError(f"Table has {len(raw_headers)} columns, exceeding cap of {max_cols}")
    header: list[str] = []
    seen_nonempty: set[str] = set()
    for raw_h in raw_headers:
        if not isinstance(raw_h, str):
            raise DataTableError(f".ipynb table column header must be a string, got {type(raw_h).__name__}")
        norm = _normalize_text(raw_h)
        if norm:
            if norm in seen_nonempty:
                raise DataTableError(f"Duplicate column header {norm!r} in .ipynb table")
            seen_nonempty.add(norm)
        header.append(norm)
    if not seen_nonempty:
        raise DataTableError("Extracted .ipynb table has only blank column headers")
    return header


def _table_from_dict_of_columns(
    col_dict: dict[str, Any], *, max_rows: int, max_cols: int
) -> tuple[list[str], list[tuple[int, list[Any]]]]:
    header = _check_unique_normalized_headers(list(col_dict.keys()), max_cols=max_cols)
    cols: list[list[Any]] = []
    expected_len: int | None = None
    for col_name, col_vals in col_dict.items():
        if not isinstance(col_vals, list):
            raise DataTableError(f"Column {col_name!r} in .ipynb dict/DataFrame must be a 1D array/list")
        for elem in col_vals:
            if not _is_scalar_cell(elem):
                raise DataTableError(
                    f"Column {col_name!r} in .ipynb contains nested non-scalar {type(elem).__name__}"
                )
        if expected_len is None:
            expected_len = len(col_vals)
            if expected_len > max_rows:
                raise HostileInputError(f"Table exceeds hard cap of {max_rows} rows")
        elif len(col_vals) != expected_len:
            raise DataTableError(
                f"Mismatched column lengths in .ipynb dict/DataFrame: "
                f"{list(col_dict.keys())[0]!r} has {expected_len}, {col_name!r} has {len(col_vals)}"
            )
        cols.append(col_vals)
    assert expected_len is not None
    rows = [(idx, [col[idx - 1] for col in cols]) for idx in range(1, expected_len + 1)]
    return header, rows


def _table_from_single_value(
    val: Any, *, var_name: str, max_rows: int, max_cols: int
) -> tuple[list[str], list[tuple[int, list[Any]]]]:
    if isinstance(val, _DataFrameLiteral):
        if isinstance(val.data, dict):
            if val.columns is not None:
                if len(val.columns) != len(val.data) or set(val.columns) != set(val.data.keys()):
                    raise DataTableError(
                        f"pd.DataFrame(columns=...) mismatch with dict keys in variable {var_name!r}"
                    )
                reordered = {c: val.data[c] for c in val.columns}
                return _table_from_dict_of_columns(reordered, max_rows=max_rows, max_cols=max_cols)
            return _table_from_dict_of_columns(val.data, max_rows=max_rows, max_cols=max_cols)
        if isinstance(val.data, list) and val.columns is not None:
            header = _check_unique_normalized_headers(val.columns, max_cols=max_cols)
            if len(val.data) > max_rows:
                raise HostileInputError(f"Table exceeds hard cap of {max_rows} rows")
            rows: list[tuple[int, list[Any]]] = []
            for idx, r in enumerate(val.data, start=1):
                if not isinstance(r, list):
                    raise DataTableError(f"DataFrame row {idx} in {var_name!r} must be a list/tuple")
                if len(r) != len(header):
                    raise DataTableError(
                        f"Ragged DataFrame row {idx} in {var_name!r}: expected {len(header)} cols, got {len(r)}"
                    )
                if not all(_is_scalar_cell(c) for c in r):
                    raise DataTableError(f"DataFrame row {idx} in {var_name!r} contains nested non-scalar cell")
                rows.append((idx, list(r)))
            return header, rows
        val = val.data

    if isinstance(val, dict):
        return _table_from_dict_of_columns(val, max_rows=max_rows, max_cols=max_cols)

    if isinstance(val, list) and val:
        if all(isinstance(item, dict) for item in val):
            first_keys = list(val[0].keys())
            header = _check_unique_normalized_headers(first_keys, max_cols=max_cols)
            if len(val) > max_rows:
                raise HostileInputError(f"Table exceeds hard cap of {max_rows} rows")
            key_set = set(first_keys)
            rows = []
            for idx, item in enumerate(val, start=1):
                if set(item.keys()) != key_set:
                    raise DataTableError(f"Inconsistent dict keys at row {idx} in .ipynb variable {var_name!r}")
                row_vals = [item[k] for k in first_keys]
                if not all(_is_scalar_cell(c) for c in row_vals):
                    raise DataTableError(f"Nested non-scalar cell at row {idx} in .ipynb variable {var_name!r}")
                rows.append((idx, row_vals))
            return header, rows

        if all(isinstance(item, list) for item in val):
            header = _check_unique_normalized_headers(val[0], max_cols=max_cols)
            data_rows = val[1:]
            if len(data_rows) > max_rows:
                raise HostileInputError(f"Table exceeds hard cap of {max_rows} rows")
            rows = []
            for idx, r in enumerate(data_rows, start=1):
                if len(r) != len(header):
                    raise DataTableError(
                        f"Ragged 2D array row {idx} in {var_name!r}: expected {len(header)} cols, got {len(r)}"
                    )
                if not all(_is_scalar_cell(c) for c in r):
                    raise DataTableError(f"Nested non-scalar cell at row {idx} in {var_name!r}")
                rows.append((idx, list(r)))
            return header, rows

        if all(_is_scalar_cell(item) for item in val):
            raise DataTableError(
                f"Variable {var_name!r} is a 1D array; use 'vars=col1,col2,...' to combine equal-length 1D arrays"
            )

    raise DataTableError(
        f"Variable {var_name!r} cannot be interpreted as a clean rectangular table (ragged or unsupported shape)"
    )


class _IpynbHTMLTableParser(HTMLParser):
    def __init__(self, *, max_tables: int, max_rows: int, max_cols: int) -> None:
        super().__init__(convert_charrefs=True)
        self.max_tables = max_tables
        self.max_rows = max_rows
        self.max_cols = max_cols
        self.tables: list[list[list[str]]] = []
        self._post_table_text: list[list[str]] = []
        self._in_table = False
        self._in_row = False
        self._in_cell = False
        self._skip_depth = 0
        self._cur_table: list[list[str]] = []
        self._cur_row: list[str] = []
        self._cur_cell: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript"):
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t == "table":
            if self._in_table:
                raise DataTableError("Nested HTML <table> is not supported in .ipynb output")
            if len(self.tables) >= self.max_tables:
                raise HostileInputError(
                    f"Notebook output has more than {self.max_tables} HTML tables"
                )
            self._in_table = True
            self._cur_table = []
        elif t == "tr" and self._in_table:
            if self._in_row or self._in_cell:
                raise DataTableError("Unclosed HTML <tr> in .ipynb output")
            if len(self._cur_table) > self.max_rows:
                raise HostileInputError(f"HTML table in .ipynb output exceeds cap of {self.max_rows} rows")
            self._in_row = True
            self._cur_row = []
        elif t in ("th", "td") and self._in_row:
            if self._in_cell:
                raise DataTableError(f"Unclosed HTML <{t}> cell in .ipynb output")
            for k, v in attrs:
                if k.lower() in ("colspan", "rowspan") and v is not None and v.strip() != "1":
                    raise DataTableError("Merged HTML table cells (colspan/rowspan) are not supported in .ipynb output")
            if len(self._cur_row) >= self.max_cols:
                raise HostileInputError(f"HTML table in .ipynb output exceeds cap of {self.max_cols} columns")
            self._in_cell = True
            self._cur_cell = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript") and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if t in ("th", "td") and self._in_cell:
            self._cur_row.append(_normalize_text("".join(self._cur_cell)))
            self._in_cell = False
        elif t == "tr" and self._in_row:
            if self._in_cell:
                raise DataTableError("Unclosed HTML cell before </tr> in .ipynb output")
            if self._cur_row:
                self._cur_table.append(self._cur_row)
            self._in_row = False
        elif t == "table" and self._in_table:
            if self._in_cell or self._in_row:
                self._in_cell = False
                self._in_row = False
                self._in_table = False
                raise DataTableError("Unclosed HTML <tr> or cell before </table> in .ipynb output")
            self.tables.append(self._cur_table)
            self._post_table_text.append([])
            self._in_table = False

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            if self._in_cell:
                self._cur_cell.append(data)
            elif not self._in_table and self._post_table_text:
                self._post_table_text[-1].append(data)


def _split_markdown_pipe_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    cells: list[str] = []
    cur: list[str] = []
    escaped = False
    for ch in s:
        if escaped:
            cur.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == "|":
            cells.append(_normalize_text("".join(cur)))
            cur = []
        else:
            cur.append(ch)
    cells.append(_normalize_text("".join(cur)))
    return cells


def _extract_markdown_tables(
    text: str, *, max_tables: int, max_rows: int, max_cols: int
) -> list[tuple[list[str], list[tuple[int, list[Any]]]]]:
    lines = text.splitlines()
    tables: list[tuple[list[str], list[tuple[int, list[Any]]]]] = []
    i = 0
    while i + 1 < len(lines):
        if "|" in lines[i] and "|" in lines[i + 1]:
            hdr_cells = _split_markdown_pipe_row(lines[i])
            sep_cells = _split_markdown_pipe_row(lines[i + 1])
            if (
                len(hdr_cells) == len(sep_cells)
                and len(hdr_cells) >= 1
                and all(_MD_SEP_CELL_RE.fullmatch(c) for c in sep_cells)
            ):
                if len(tables) >= max_tables:
                    raise HostileInputError(f"Notebook text exceeds cap of {max_tables} Markdown tables")
                header = _check_unique_normalized_headers(hdr_cells, max_cols=max_cols)
                rows: list[tuple[int, list[Any]]] = []
                j = i + 2
                row_idx = 0
                while j < len(lines) and lines[j].strip() and "|" in lines[j]:
                    row_idx += 1
                    if row_idx > max_rows:
                        raise HostileInputError(f"Markdown table in .ipynb exceeds cap of {max_rows} rows")
                    row_cells = _split_markdown_pipe_row(lines[j])
                    if len(row_cells) != len(header):
                        raise DataTableError(
                            f"Ragged Markdown table row {row_idx}: expected {len(header)} cols, got {len(row_cells)}"
                        )
                    rows.append((row_idx, row_cells))
                    j += 1
                tables.append((header, rows))
                i = j
                continue
        i += 1
    return tables


def _read_ipynb_rows(
    payload_bytes: bytes,
    *,
    selector: str | None,
    encoding: str,
    max_notebook_bytes: int = MAX_NOTEBOOK_BYTES,
    max_cells: int = MAX_NOTEBOOK_CELLS,
    max_cell_bytes: int = MAX_NOTEBOOK_CELL_BYTES,
    max_cell_tokens: int = MAX_NOTEBOOK_CELL_TOKENS,
    max_html_bytes: int = MAX_NOTEBOOK_HTML_BYTES,
    max_ast_nodes: int = MAX_NOTEBOOK_AST_NODES,
    max_ast_depth: int = MAX_NOTEBOOK_AST_DEPTH,
    max_rows: int = MAX_TABLE_ROWS,
    max_cols: int = MAX_TABLE_COLS,
) -> tuple[list[str], list[tuple[int, list[Any]]]]:
    """Extract a static table or output from a Jupyter `.ipynb` without executing code.

    Trust boundary: notebooks must come from the paper's own cited repository (verified via
    pinned GitHub owner/repo in `verify_data_sources`). Static AST inspection guards against
    honest mistakes (reassignment, mutation, alias writes, unsafe magics, reflection/frame/eval
    calls, and straightforward pickle deserialisers) and assumes non-hostile authors; it does
    not guard against adversarial code or repository files (`numpy.py`, `pandas.py`, etc.)
    beside the notebook or reached via `%cd` shadowing standard analysis imports at runtime.
    """
    sel = _parse_ipynb_selector(selector)
    nb = _parse_ipynb_json(
        payload_bytes,
        encoding=encoding,
        max_notebook_bytes=max_notebook_bytes,
        max_cells=max_cells,
    )
    cells = nb["cells"]

    def _get_cell(idx: int) -> dict[str, Any]:
        if idx < 0 or idx >= len(cells):
            raise DataTableError(f".ipynb cell index {idx} out of range (notebook has {len(cells)} cells)")
        c = cells[idx]
        if not isinstance(c, dict):
            raise DataTableError(f".ipynb cell {idx} is not a JSON object")
        return c

    if "output" in sel:
        cell_idx = sel["cell"]
        cell = _get_cell(cell_idx)
        if cell.get("cell_type") != "code":
            raise DataTableError(f".ipynb cell {cell_idx} is {cell.get('cell_type')!r}, not a 'code' cell")
        outputs = cell.get("outputs")
        if not isinstance(outputs, list):
            raise DataTableError(f".ipynb cell {cell_idx} has no outputs list")
        out_idx = sel["output"]
        if out_idx < 0 or out_idx >= len(outputs) or not isinstance(outputs[out_idx], dict):
            raise DataTableError(f".ipynb output index {out_idx} out of range in cell {cell_idx}")
        out_obj = outputs[out_idx]
        if out_obj.get("output_type") not in ("execute_result", "display_data"):
            raise DataTableError(
                f".ipynb output {out_idx} in cell {cell_idx} has output_type={out_obj.get('output_type')!r}, "
                "which is not a static table output"
            )
        data = out_obj.get("data")
        if not isinstance(data, dict):
            raise DataTableError(f".ipynb output {out_idx} in cell {cell_idx} has no 'data' mapping")

        def _join_mime(val: Any) -> str | None:
            if isinstance(val, str):
                return val
            if isinstance(val, list) and all(isinstance(p, str) for p in val):
                return "".join(val)
            return None

        html_text = _join_mime(data.get("text/html"))
        if html_text is not None:
            if len(html_text.encode("utf-8")) > max_html_bytes:
                raise HostileInputError(
                    f"Notebook HTML output in cell {cell_idx} output {out_idx} exceeds hard cap of {max_html_bytes} bytes"
                )
            comment_tail = html_text[html_text.rfind("-->") + 3 :] if "-->" in html_text else html_text
            if comment_tail.count("<!--") > 16:
                raise HostileInputError(
                    f"Malformed HTML output in .ipynb cell {cell_idx} output {out_idx} contains excessive unclosed comments"
                )
            unclosed_tail = html_text[html_text.rfind(">") + 1 :] if ">" in html_text else html_text
            if len(re.findall(r"<(?:!--|[!?/A-Za-z])", unclosed_tail)) > 16:
                raise HostileInputError(
                    f"Malformed HTML output in .ipynb cell {cell_idx} output {out_idx} contains excessive unclosed tags"
                )
            parser = _IpynbHTMLTableParser(
                max_tables=MAX_NOTEBOOK_OUTPUT_TABLES, max_rows=max_rows, max_cols=max_cols
            )
            parser.feed(html_text)
            parser.close()
            if parser._in_table or parser._in_row or parser._in_cell:
                raise DataTableError(f"Unclosed HTML <table>/<tr> in .ipynb cell {cell_idx} output {out_idx}")
            if not parser.tables:
                raise DataTableError(f"No HTML <table> found in .ipynb cell {cell_idx} output {out_idx}")
            tbl_idx = sel.get("table")
            if tbl_idx is None:
                if len(parser.tables) > 1:
                    raise DataTableError(
                        f"Ambiguous: .ipynb cell {cell_idx} output {out_idx} has {len(parser.tables)} HTML tables; "
                        "specify ';table=<idx>'"
                    )
                tbl_idx = 0
            elif tbl_idx >= len(parser.tables):
                raise DataTableError(
                    f".ipynb HTML table index {tbl_idx} out of range (found {len(parser.tables)})"
                )
            raw_tbl = parser.tables[tbl_idx]
            if not raw_tbl:
                raise DataTableError(f"HTML table {tbl_idx} in .ipynb cell {cell_idx} output {out_idx} is empty")
            for r_vals in raw_tbl:
                if r_vals and all(c in ("...", "\u2026") for c in r_vals):
                    raise DataTableError(
                        f"Truncated HTML table {tbl_idx} in .ipynb cell {cell_idx} output {out_idx} (ellipsis row)"
                    )
            if any(h in ("...", "\u2026") for h in raw_tbl[0]):
                raise DataTableError(
                    f"Truncated HTML table {tbl_idx} in .ipynb cell {cell_idx} output {out_idx} (ellipsis column)"
                )
            header = _check_unique_normalized_headers(raw_tbl[0], max_cols=max_cols)
            rows: list[tuple[int, list[Any]]] = []
            for r_i, r_vals in enumerate(raw_tbl[1:], start=1):
                if len(r_vals) != len(header):
                    raise DataTableError(
                        f"Ragged HTML table row {r_i}: expected {len(header)} cols, got {len(r_vals)}"
                    )
                rows.append((r_i, r_vals))
            post_text = _normalize_text("".join(parser._post_table_text[tbl_idx]))
            leading_blank = 0
            while leading_blank < len(header) and header[leading_blank] == "":
                leading_blank += 1
            allowed_col_counts = {len(header)}
            if leading_blank > 0:
                allowed_col_counts.add(len(header) - leading_blank)
            for dim_m in _PANDAS_DIM_FOOTER_RE.finditer(post_text):
                exp_rows = int(dim_m.group(1).replace(",", ""))
                exp_cols = int(dim_m.group(2).replace(",", ""))
                if exp_rows != len(rows) or exp_cols not in allowed_col_counts:
                    raise DataTableError(
                        f"Truncated HTML table {tbl_idx} in .ipynb cell {cell_idx} output {out_idx}: "
                        f"footer declares {exp_rows} rows x {exp_cols} columns, parsed {len(rows)} rows x {len(header)} cols"
                    )
            return header, rows

        csv_text = _join_mime(data.get("text/csv"))
        if csv_text is not None:
            if sel.get("table", 0) != 0:
                raise DataTableError(f".ipynb text/csv output only supports table=0, got {sel['table']}")
            return _read_delimited_rows(
                csv_text.encode("utf-8"), delimiter=",", encoding="utf-8", max_rows=max_rows, max_cols=max_cols
            )

        md_text = _join_mime(data.get("text/markdown"))
        if md_text is not None:
            md_tables = _extract_markdown_tables(
                md_text, max_tables=MAX_NOTEBOOK_OUTPUT_TABLES, max_rows=max_rows, max_cols=max_cols
            )
            if not md_tables:
                raise DataTableError(f"No Markdown table found in .ipynb cell {cell_idx} output {out_idx}")
            tbl_idx = sel.get("table")
            if tbl_idx is None:
                if len(md_tables) > 1:
                    raise DataTableError(
                        f"Ambiguous: .ipynb output has {len(md_tables)} Markdown tables; specify ';table=<idx>'"
                    )
                tbl_idx = 0
            elif tbl_idx >= len(md_tables):
                raise DataTableError(f".ipynb Markdown table index {tbl_idx} out of range")
            return md_tables[tbl_idx]

        raise DataTableError(
            f".ipynb cell {cell_idx} output {out_idx} has no static text/html, text/csv, or text/markdown table"
        )

    if "table" in sel:
        cell_idx = sel["cell"]
        cell = _get_cell(cell_idx)
        if cell.get("cell_type") != "markdown":
            raise DataTableError(
                f".ipynb 'table=<idx>' without 'output=' targets markdown cells; cell {cell_idx} is {cell.get('cell_type')!r}"
            )
        src_text = _cell_source_text(cell, cell_idx)
        md_tables = _extract_markdown_tables(
            src_text, max_tables=MAX_NOTEBOOK_OUTPUT_TABLES, max_rows=max_rows, max_cols=max_cols
        )
        tbl_idx = sel["table"]
        if tbl_idx >= len(md_tables):
            raise DataTableError(
                f".ipynb Markdown table index {tbl_idx} out of range in cell {cell_idx} (found {len(md_tables)})"
            )
        return md_tables[tbl_idx]

    # Code AST variable extraction (`var=...` or `vars=...`)
    target_vars: list[str] = [sel["var"]] if "var" in sel else list(sel["vars"])
    target_set = set(target_vars)
    vars_targets = set(sel["vars"]) if "vars" in sel else set()
    if len(target_vars) > max_cols:
        raise HostileInputError(f".ipynb selector requests {len(target_vars)} columns, exceeding cap of {max_cols}")

    cell_trees: dict[int, ast.Module] = {}
    cell_magic_lines: dict[int, list[tuple[str, str]]] = {}

    def _parse_code_cell(idx: int, *, strict_syntax: bool) -> tuple[dict[str, ast.expr], bool]:
        cell = _get_cell(idx)
        if cell.get("cell_type") != "code":
            if strict_syntax:
                raise DataTableError(f".ipynb cell {idx} is {cell.get('cell_type')!r}, not a 'code' cell")
            return {}, False
        src_text = _cell_source_text(cell, idx)
        cell_cap = min(max_notebook_bytes, max_cell_bytes)
        if len(src_text.encode("utf-8")) > cell_cap:
            raise HostileInputError(f"Notebook cell {idx} exceeds hard byte cap of {cell_cap}")
        if not src_text.strip():
            return {}, False
        if _NON_PYTHON_LINEBREAK_RE.search(src_text):
            raise DataTableError(
                f"Code cell {idx} in .ipynb contains non-newline line-break characters"
            )
        _check_cell_token_cap(src_text, idx, max_tokens=max_cell_tokens)
        lines = _PYTHON_LINE_SPLIT_RE.findall(src_text)
        replaced_magic_lines: set[int] = set()
        magic_lines_in_cell: list[tuple[str, str]] = []
        cur_src = src_text
        while True:
            try:
                tree = ast.parse(cur_src, mode="exec")
                break
            except SyntaxError as exc:
                if (
                    not strict_syntax
                    and exc.lineno is not None
                    and 1 <= exc.lineno <= len(lines)
                    and exc.lineno not in replaced_magic_lines
                    and len(replaced_magic_lines) < 64
                ):
                    bad_line = lines[exc.lineno - 1]
                    stripped_line = bad_line.lstrip(" \t")
                    if stripped_line.startswith(("!", "%")):
                        if _NON_PYTHON_LINEBREAK_RE.search(bad_line):
                            raise DataTableError(
                                f"IPython magic line {exc.lineno} in .ipynb cell {idx} contains non-newline line-break characters"
                            ) from exc
                        if stripped_line.rstrip(" \t\r\n").endswith("\\"):
                            raise DataTableError(
                                f"IPython magic line {exc.lineno} in .ipynb cell {idx} uses unsupported line continuation"
                            ) from exc
                        if "{" in stripped_line or "}" in stripped_line:
                            raise DataTableError(
                                f"IPython magic line {exc.lineno} in .ipynb cell {idx} contains expression interpolation"
                            ) from exc
                        replacement_stmt = "pass"
                        rest_parsed = False
                        if stripped_line.startswith("%%"):
                            cell_magic_m = re.match(r"^%%([A-Za-z_][A-Za-z0-9_]*)\b", stripped_line)
                            cm_name = cell_magic_m.group(1) if cell_magic_m else ""
                            if exc.lineno == 1 and cm_name in _PYTHON_BODY_CELL_MAGICS:
                                if any(
                                    re.search(rf"\b{re.escape(v)}\b", stripped_line)
                                    for v in (target_set | _FORBIDDEN_DYNAMIC_NAMES)
                                ):
                                    raise DataTableError(
                                        f"IPython magic line {exc.lineno} in .ipynb cell {idx} references/assigns a target variable"
                                    ) from exc
                                magic_lines_in_cell.append((cm_name, stripped_line))
                            elif (
                                exc.lineno == 1
                                and cm_name in _SKIP_NON_PYTHON_CELL_MAGICS
                                and not any(re.search(rf"\b{re.escape(v)}\b", src_text) for v in target_set)
                            ):
                                return {}, False
                            else:
                                raise DataTableError(
                                    f"IPython cell magic in .ipynb cell {idx} is not supported for static variable extraction"
                                ) from exc
                        elif stripped_line.startswith("%"):
                            magic_m = re.match(r"^%([A-Za-z_][A-Za-z0-9_]*)\b", stripped_line)
                            if not magic_m:
                                raise DataTableError(
                                    f"IPython magic line {exc.lineno} in .ipynb cell {idx} is not supported for static variable extraction"
                                ) from exc
                            magic_name = magic_m.group(1)
                            if magic_name in _DISALLOWED_IPYTHON_LINE_MAGICS:
                                raise DataTableError(
                                    f"IPython magic %{magic_name} in .ipynb cell {idx} is forbidden"
                                ) from exc
                            if magic_name in ("time", "timeit", "prun"):
                                rest = stripped_line[magic_m.end() :].strip()
                                if rest:
                                    try:
                                        rest_tree = ast.parse(rest, mode="exec")
                                    except SyntaxError:
                                        rest_parsed = False
                                    else:
                                        if _collect_written_names_in_node(rest_tree) & target_set:
                                            raise DataTableError(
                                                f"IPython magic line {exc.lineno} in .ipynb cell {idx} references/assigns a target variable"
                                            ) from exc
                                        replacement_stmt = rest
                                        rest_parsed = True
                            if not rest_parsed:
                                if magic_name in _PYTHON_EXEC_LINE_MAGICS and any(
                                    re.search(rf"\b{re.escape(v)}\b", stripped_line)
                                    for v in (target_set | _FORBIDDEN_DYNAMIC_NAMES)
                                ):
                                    raise DataTableError(
                                        f"IPython magic line {exc.lineno} in .ipynb cell {idx} references/assigns a target variable"
                                    ) from exc
                                magic_lines_in_cell.append((magic_name, stripped_line))
                        else:
                            magic_lines_in_cell.append(("!", stripped_line))
                        if not rest_parsed and "=" in stripped_line and any(
                            re.search(rf"\b{re.escape(v)}\b", stripped_line) for v in target_set
                        ):
                            raise DataTableError(
                                f"IPython magic line {exc.lineno} in .ipynb cell {idx} references/assigns a target variable"
                            ) from exc
                        indent = bad_line[: len(bad_line) - len(stripped_line)]
                        newline = "\n" if bad_line.endswith(("\n", "\r")) else ""
                        lines[exc.lineno - 1] = f"{indent}{replacement_stmt}{newline}"
                        replaced_magic_lines.add(exc.lineno)
                        cur_src = "".join(lines)
                        continue
                raise DataTableError(f"Failed to parse Python AST in .ipynb cell {idx}: {exc}") from exc
            except (RecursionError, MemoryError, ValueError) as exc:
                raise HostileInputError(f"Notebook cell {idx} AST parsing exceeded safety limits: {exc}") from exc
        if replaced_magic_lines:
            _check_cell_token_cap(cur_src, idx, max_tokens=max_cell_tokens)
        _check_ast_bounds(tree, max_nodes=max_ast_nodes, max_depth=max_ast_depth)
        cell_trees[idx] = tree
        if magic_lines_in_cell:
            cell_magic_lines[idx] = magic_lines_in_cell
        has_star_import = any(
            isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names)
            for n in ast.walk(tree)
        )
        _check_forbidden_dynamic_calls(tree, idx)
        return _collect_cell_assignments(tree, target_set, idx), has_star_import

    found_exprs: dict[str, ast.expr] = {}
    target_def_cell: dict[str, int] = {}
    if "cell" in sel:
        cell_idx = sel["cell"]
        found_exprs, _ = _parse_code_cell(cell_idx, strict_syntax=True)
        missing = [v for v in target_vars if v not in found_exprs]
        if missing:
            raise DataTableError(f"Variable(s) {missing} not assigned statically in .ipynb cell {cell_idx}")
        for v in target_vars:
            target_def_cell[v] = cell_idx
        for other_idx, cell in enumerate(cells):
            if other_idx == cell_idx or not isinstance(cell, dict) or cell.get("cell_type") != "code":
                continue
            other_found, other_star = _parse_code_cell(other_idx, strict_syntax=False)
            if other_star and other_idx > cell_idx:
                raise DataTableError(
                    f"Star import in .ipynb cell {other_idx} after pinned cell {cell_idx} may overwrite target variable(s)"
                )
            conflicting = [v for v in target_vars if v in other_found]
            if conflicting:
                raise DataTableError(
                    f"Variable(s) {conflicting} assigned/modified in .ipynb cell {other_idx}; "
                    f"cannot pin cell {cell_idx}"
                )
    else:
        matches_by_var: dict[str, list[tuple[int, ast.expr]]] = {v: [] for v in target_vars}
        star_cells: list[int] = []
        for idx, cell in enumerate(cells):
            if not isinstance(cell, dict) or cell.get("cell_type") != "code":
                continue
            cell_found, has_star = _parse_code_cell(idx, strict_syntax=False)
            if has_star:
                star_cells.append(idx)
            for v, expr in cell_found.items():
                matches_by_var[v].append((idx, expr))
        for v in target_vars:
            hits = matches_by_var[v]
            if not hits:
                raise DataTableError(f"Variable {v!r} not assigned statically in any .ipynb code cell")
            if len(hits) > 1:
                hit_cells = [c_i for c_i, _ in hits]
                raise DataTableError(
                    f"Ambiguous: variable {v!r} assigned in multiple .ipynb cells {hit_cells}; specify 'cell=<idx>'"
                )
            def_idx, expr = hits[0]
            if any(star_idx > def_idx for star_idx in star_cells):
                raise DataTableError(
                    f"Star import in .ipynb cell after cell {def_idx} may overwrite variable {v!r}"
                )
            found_exprs[v] = expr
            target_def_cell[v] = def_idx

    target_kinds = {name: _infer_target_static_kind(expr) for name, expr in found_exprs.items()}
    _validate_ipynb_honest_safety(
        cell_trees=cell_trees,
        target_def_cell=target_def_cell,
        target_kinds=target_kinds,
        vars_targets=vars_targets,
        cell_magic_lines=cell_magic_lines,
    )

    max_elements = max_rows * max_cols + max_cols + 1024
    eval_state = {"elements": 0}

    if "var" in sel:
        vname = sel["var"]
        val = _eval_static_ipynb_expr(found_exprs[vname], max_elements=max_elements, state=eval_state)
        return _table_from_single_value(val, var_name=vname, max_rows=max_rows, max_cols=max_cols)

    # Paired 1D array variables (`vars=a,b,...`)
    col_dict: dict[str, list[Any]] = {}
    for vname in target_vars:
        val = _eval_static_ipynb_expr(found_exprs[vname], max_elements=max_elements, state=eval_state)
        if not isinstance(val, list) or not all(_is_scalar_cell(x) for x in val):
            raise DataTableError(
                f"Variable {vname!r} in .ipynb 'vars=' selector must be a 1D list/array of scalar literals"
            )
        col_dict[vname] = val
    return _table_from_dict_of_columns(col_dict, max_rows=max_rows, max_cols=max_cols)


def _normalize_stat_metric(stat_metric: Any) -> str:
    if not isinstance(stat_metric, str):
        return ""
    norm = _normalize_text(stat_metric).lower()
    return re.sub(r"[\s-]+", "_", norm)


def _is_signed_stat_metric(stat_metric: Any) -> bool:
    return _normalize_stat_metric(stat_metric) in SIGNED_STAT_METRICS


def _is_unsigned_stat_metric(stat_metric: Any) -> bool:
    return _normalize_stat_metric(stat_metric) in UNSIGNED_STAT_METRICS


def _table_is_signed_summary(columns: Mapping[str, Any]) -> bool:
    stat_metric = columns.get("stat_metric")
    if isinstance(columns.get("effect_value"), str) and _normalize_text(columns["effect_value"]):
        return not _is_unsigned_stat_metric(stat_metric)
    if isinstance(columns.get("z_score"), str) and _normalize_text(columns["z_score"]):
        return stat_metric is None or _normalize_stat_metric(stat_metric) in Z_SCORE_STAT_METRICS
    if isinstance(columns.get("stat_value"), str) and _normalize_text(columns["stat_value"]):
        return _is_signed_stat_metric(stat_metric)
    return False


def record_is_signed_summary(rec: Mapping[str, Any]) -> bool:
    """Fail-closed signedness check for a Stage-1 author summary record."""
    if rec.get("is_signed_summary") is False or rec.get("is_signed_summary") == 0:
        return False
    stat_metric = rec.get("stat_metric")
    if rec.get("effect_value") is not None:
        return not _is_unsigned_stat_metric(stat_metric)
    if rec.get("z_score") is not None:
        return stat_metric is None or _normalize_stat_metric(stat_metric) in Z_SCORE_STAT_METRICS
    if rec.get("stat_value") is not None:
        return _is_signed_stat_metric(stat_metric)
    if rec.get("p_value") is not None or rec.get("p_adjust") is not None:
        return False
    return bool(rec.get("is_signed_summary"))


def _validate_columns_spec(columns: Any) -> list[str]:
    """Validate `table_spec['columns']` for full or partial author summary tables."""
    errs: list[str] = []
    if not isinstance(columns, Mapping):
        return ["columns must be a mapping"]
    feat_col = columns.get("feature")
    if not isinstance(feat_col, str) or not _normalize_text(feat_col):
        errs.append("columns.feature must be a non-empty string")

    for opt_key in ("effect_value", "se", "p_value", "p_adjust", "z_score", "stat_value", "stat_metric", "author_hit_flag"):
        val = columns.get(opt_key)
        if val is not None and (not isinstance(val, str) or not _normalize_text(val)):
            errs.append(f"columns.{opt_key} must be a non-empty string or null")

    mapped_quant = [
        k for k in QUANTITATIVE_COLUMN_KEYS
        if isinstance(columns.get(k), str) and bool(_normalize_text(columns[k]))
    ]
    if not mapped_quant:
        errs.append(
            "columns must map at least one quantitative summary column "
            "(effect_value, p_value, p_adjust, z_score, or stat_value)"
        )

    has_effect = isinstance(columns.get("effect_value"), str) and bool(_normalize_text(columns["effect_value"]))
    eff_metric = columns.get("effect_metric")
    if has_effect:
        if not isinstance(eff_metric, str) or _normalize_text(eff_metric) not in VALID_EFFECT_METRICS:
            errs.append(
                f"columns.effect_metric must be one of {sorted(VALID_EFFECT_METRICS)} when effect_value is mapped"
            )
    elif eff_metric is not None:
        if not isinstance(eff_metric, str) or _normalize_text(eff_metric) not in VALID_EFFECT_METRICS:
            errs.append(
                f"columns.effect_metric must be null or one of {sorted(VALID_EFFECT_METRICS)}"
            )

    has_z = isinstance(columns.get("z_score"), str) and bool(_normalize_text(columns["z_score"]))
    has_stat = isinstance(columns.get("stat_value"), str) and bool(_normalize_text(columns["stat_value"]))
    if has_z and has_stat:
        errs.append("columns cannot map both z_score and stat_value; specify one")
    stat_metric = columns.get("stat_metric")
    if stat_metric is not None:
        if not (has_z or has_stat):
            errs.append("columns.stat_metric requires columns.z_score or columns.stat_value")
        elif has_z and _normalize_stat_metric(stat_metric) not in Z_SCORE_STAT_METRICS:
            errs.append(
                f"columns.z_score cannot be paired with stat_metric {stat_metric!r} "
                f"(expected one of {sorted(Z_SCORE_STAT_METRICS)})"
            )
    return errs


def _validate_summary_rows(
    rows: list[dict[str, Any]],
    columns: Mapping[str, Any],
    *,
    context_label: str = "claim_evidence",
    require_direction_check: bool = True,
) -> list[str]:
    errs: list[str] = []
    table_signed = _table_is_signed_summary(columns)
    mapped_cols = {
        k: (isinstance(columns.get(k), str) and bool(_normalize_text(columns[k])))
        for k in ("effect_value", "se", "p_value", "p_adjust", "z_score", "stat_value")
    }
    mapped_quant_keys = [k for k in QUANTITATIVE_COLUMN_KEYS if mapped_cols.get(k, False)]
    col_eff_metric = columns.get("effect_metric")
    has_col_eff_metric = isinstance(col_eff_metric, str) and bool(_normalize_text(col_eff_metric))
    col_stat_metric = columns.get("stat_metric")
    has_col_stat_metric = isinstance(col_stat_metric, str) and bool(_normalize_text(col_stat_metric))
    has_z = mapped_cols["z_score"]
    has_stat = mapped_cols["stat_value"]

    for idx, row in enumerate(rows):
        if not isinstance(row, Mapping):
            errs.append(f"{context_label}[{idx}] must be a mapping")
            continue
        for key in ("effect_value", "se", "p_value", "p_adjust", "z_score", "stat_value"):
            if not _is_finite_number(row.get(key)):
                errs.append(f"{context_label} {key} {str(row.get(key))[:40]!r} is not a finite number")
            elif row.get(key) is not None and not mapped_cols[key]:
                errs.append(f"{context_label}[{idx}]: {key} supplied without columns.{key} mapping")
        for pkey in ("p_value", "p_adjust"):
            pval = row.get(pkey)
            if pval is not None and _is_finite_number(pval):
                fval = float(pval)
                if not (0.0 <= fval <= 1.0):
                    errs.append(f"{context_label} {pkey} {fval!r} is outside [0, 1]")
        if row.get("effect_value") is not None and row.get("effect_metric") is None:
            errs.append(f"{context_label}[{idx}]: effect_value requires non-null effect_metric")
        row_eff_metric = row.get("effect_metric")
        if row_eff_metric is not None:
            if not has_col_eff_metric:
                errs.append(f"{context_label}[{idx}]: effect_metric supplied without columns.effect_metric")
            elif _normalize_text(str(row_eff_metric)) != _normalize_text(str(col_eff_metric)):
                errs.append(
                    f"{context_label}[{idx}]: effect_metric {row_eff_metric!r} does not match "
                    f"columns.effect_metric {col_eff_metric!r}"
                )
        row_stat_metric = row.get("stat_metric")
        if row_stat_metric is not None:
            if not (has_z or has_stat):
                errs.append(
                    f"{context_label}[{idx}]: stat_metric supplied without columns.z_score or columns.stat_value"
                )
            elif has_col_stat_metric:
                if _normalize_text(str(row_stat_metric)) != _normalize_text(str(col_stat_metric)):
                    errs.append(
                        f"{context_label}[{idx}]: stat_metric {row_stat_metric!r} does not match "
                        f"columns.stat_metric {col_stat_metric!r}"
                    )
            elif has_z:
                if _normalize_stat_metric(row_stat_metric) not in Z_SCORE_STAT_METRICS:
                    errs.append(
                        f"{context_label}[{idx}]: stat_metric {row_stat_metric!r} is incompatible with z_score column"
                    )
            else:
                errs.append(f"{context_label}[{idx}]: stat_metric supplied without columns.stat_metric")

        has_quant = any(row.get(k) is not None for k in mapped_quant_keys)
        if not has_quant:
            errs.append(
                f"{context_label}[{idx}] must carry at least one mapped quantitative value "
                f"({', '.join(mapped_quant_keys) or 'none mapped'})"
            )
        if require_direction_check:
            da = row.get("direction_agreement")
            if da in ("agrees", "disagrees"):
                effective_stat_metric = row_stat_metric if row_stat_metric is not None else col_stat_metric
                row_signed = (
                    (row.get("effect_value") is not None and not _is_unsigned_stat_metric(effective_stat_metric))
                    or (
                        row.get("z_score") is not None
                        and (
                            effective_stat_metric is None
                            or _normalize_stat_metric(effective_stat_metric) in Z_SCORE_STAT_METRICS
                        )
                    )
                    or (row.get("stat_value") is not None and _is_signed_stat_metric(effective_stat_metric))
                )
                if not table_signed or not row_signed:
                    errs.append(
                        f"{context_label}[{idx}]: unsigned author summary (no effect_value or signed statistic) "
                        f"cannot assert directional direction_agreement={da!r}"
                    )
    return errs


def _validate_claim_evidence_rows(
    claim_rows: list[dict[str, Any]],
    columns: Mapping[str, Any],
    *,
    context_label: str = "claim_evidence",
) -> list[str]:
    return _validate_summary_rows(
        claim_rows,
        columns,
        context_label=context_label,
        require_direction_check=True,
    )


def _row_rank_tiebreak(r: dict[str, Any]) -> float:
    if r.get("effect_value") is not None:
        return -abs(float(r["effect_value"]))
    if r.get("z_score") is not None:
        return -abs(float(r["z_score"]))
    if r.get("stat_value") is not None:
        return -abs(float(r["stat_value"]))
    if r.get("p_value") is not None:
        return float(r["p_value"])
    return 0.0


def _extract_top_unclaimed(
    emitted_rows: list[dict[str, Any]],
    *,
    claimed_feature_ids: set[str],
    has_p_adjust: bool,
    has_p_value: bool,
    has_author_hit_flag: bool,
    has_z_score: bool = False,
    has_stat_value: bool = False,
    stat_metric: str | None = None,
    max_rows: int = MAX_TOP_UNCLAIMED_ROWS,
) -> list[dict[str, Any]]:
    """Extract noise-resistant top_unclaimed[] rows (<= 50) per design note §7."""
    eligible = [r for r in emitted_rows if r["feature_id"] not in claimed_feature_ids]
    stat_is_z = (
        has_stat_value
        and isinstance(stat_metric, str)
        and _normalize_stat_metric(stat_metric) in Z_SCORE_STAT_METRICS
    )
    if has_p_adjust:
        filtered = [r for r in eligible if r["p_adjust"] is not None and r["p_adjust"] <= 0.05]
        filtered.sort(
            key=lambda r: (
                r["p_adjust"],
                _row_rank_tiebreak(r),
                r["feature_id"].encode("utf-8"),
                r["source_row_index"],
            )
        )
    elif has_p_value:
        filtered = [r for r in eligible if r["p_value"] is not None and r["p_value"] <= 0.001]
        filtered.sort(
            key=lambda r: (
                r["p_value"],
                _row_rank_tiebreak(r),
                r["feature_id"].encode("utf-8"),
                r["source_row_index"],
            )
        )
    elif has_author_hit_flag:
        filtered = [r for r in eligible if r.get("_author_hit", False)]
        filtered.sort(
            key=lambda r: (
                _row_rank_tiebreak(r),
                r["feature_id"].encode("utf-8"),
                r["source_row_index"],
            )
        )
    elif has_z_score:
        filtered = [
            r for r in eligible
            if r.get("z_score") is not None
            and math.erfc(abs(float(r["z_score"])) / math.sqrt(2.0)) <= P_VALUE_TWO_SIDED_001_Z_CUTOFF
        ]
        filtered.sort(
            key=lambda r: (
                -abs(float(r["z_score"])),
                r["feature_id"].encode("utf-8"),
                r["source_row_index"],
            )
        )
    elif stat_is_z:
        filtered = [
            r for r in eligible
            if r.get("stat_value") is not None
            and math.erfc(abs(float(r["stat_value"])) / math.sqrt(2.0)) <= P_VALUE_TWO_SIDED_001_Z_CUTOFF
        ]
        filtered.sort(
            key=lambda r: (
                -abs(float(r["stat_value"])),
                r["feature_id"].encode("utf-8"),
                r["source_row_index"],
            )
        )
    else:
        return []

    top: list[dict[str, Any]] = []
    for rank, r in enumerate(filtered[:max_rows], start=1):
        entry: dict[str, Any] = {
            "rank": rank,
            "feature_id": r["feature_id"],
            "feature_label": r["feature_label"],
            "effect_metric": r["effect_metric"],
            "effect_value": r["effect_value"],
            "se": r["se"],
            "p_value": r["p_value"],
            "p_adjust": r["p_adjust"],
            "source_row_index": r["source_row_index"],
        }
        if has_z_score:
            entry["z_score"] = r.get("z_score")
        if has_stat_value:
            entry["stat_value"] = r.get("stat_value")
        if (has_z_score or has_stat_value) and r.get("stat_metric") is not None:
            entry["stat_metric"] = r["stat_metric"]
        top.append(entry)
    return top


def ingest_table(
    table_spec: dict[str, Any],
    input_path: str | Path,
    *,
    claim_evidence: list[dict[str, Any]] | None = None,
    feature_map: dict[str, str] | Callable[[str], tuple[str, str] | None] | None = None,
    repo_root: Path | None = None,
    max_raw_bytes: int = MAX_RAW_BYTES,
    max_zip_members: int = MAX_ZIP_MEMBERS,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
    max_excel_sheets: int = MAX_EXCEL_SHEETS,
    max_table_rows: int = MAX_TABLE_ROWS,
    max_table_cols: int = MAX_TABLE_COLS,
    max_notebook_bytes: int = MAX_NOTEBOOK_BYTES,
    emitted_out: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run Stage 1 declarative ingest on a local table file and return the complete `tables[]` record."""
    source = table_spec["source"]
    columns = table_spec["columns"]
    col_errs = _validate_columns_spec(columns)
    if col_errs:
        raise DataTableError("; ".join(col_errs))
    row_filters = table_spec.get("row_filters", {})
    drop_blank_feature = bool(row_filters.get("drop_blank_feature", True))
    dup_policy = row_filters.get("duplicate_feature_policy", "error")
    if dup_policy not in ("error", "keep_lowest_p"):
        raise DataTableError(f"Unsupported duplicate_feature_policy: {dup_policy!r}")

    validate_source_uri(
        source["source_uri"],
        source["kind"],
        source.get("repository"),
        accession=source.get("accession"),
    )

    path = Path(input_path)
    raw_bytes = _read_regular_file_bounded(path, max_raw_bytes, f"Input file {path.name}")
    if len(raw_bytes) == 0:
        raise DataTableError(f"Input table file is empty: {path}")
    input_sha256 = _sha256_bytes(raw_bytes)

    archive_member = source.get("archive_member")
    archive_member_sha256: str | None = None
    effective_name = path.name
    payload_bytes = raw_bytes

    if archive_member is not None or path.name.lower().endswith(".zip"):
        if not archive_member:
            raise DataTableError("source.archive_member is required for .zip inputs")
        payload_bytes, archive_member_sha256 = _extract_zip_member(
            raw_bytes,
            archive_member,
            max_zip_members=max_zip_members,
            max_decompressed_bytes=max_decompressed_bytes,
        )
        effective_name = archive_member

    if effective_name.lower().endswith(".gz"):
        with gzip.GzipFile(fileobj=io.BytesIO(payload_bytes), mode="rb") as gz:
            payload_bytes = _stream_read_bounded(
                gz, min(max_decompressed_bytes, MAX_SUPPLEMENT_MEMBER_BYTES), f"Gzip stream {effective_name!r}"
            )

    fmt = _detect_file_format(effective_name, source.get("sheet"), payload_bytes=payload_bytes)
    uncached_formulas: set[tuple[int, int]] = set()
    if fmt == "ipynb":
        if not source.get("sheet"):
            raise DataTableError("source.sheet selector is required for Jupyter Notebook (.ipynb) inputs")
        if source.get("cell_range") is not None:
            raise DataTableError("source.cell_range is only supported for Excel (.xlsx) inputs")
        header, raw_rows = _read_ipynb_rows(
            payload_bytes,
            selector=source["sheet"],
            encoding=source.get("encoding") or "utf-8",
            max_notebook_bytes=max_notebook_bytes,
            max_rows=max_table_rows,
            max_cols=max_table_cols,
        )
    elif fmt == "xlsx":
        if not source.get("sheet"):
            raise DataTableError("source.sheet is required for Excel (.xlsx) inputs")
        header, raw_rows, uncached_formulas = _read_excel_rows(
            payload_bytes,
            sheet=source["sheet"],
            cell_range=source.get("cell_range"),
            max_excel_sheets=max_excel_sheets,
            max_decompressed_bytes=max_decompressed_bytes,
            max_rows=max_table_rows,
            max_cols=max_table_cols,
        )
    else:
        encoding = source.get("encoding") or "utf-8"
        delimiter = "," if fmt == "csv" else "\t"
        header, raw_rows = _read_delimited_rows(
            payload_bytes,
            delimiter=delimiter,
            encoding=encoding,
            max_rows=max_table_rows,
            max_cols=max_table_cols,
        )

    col_index: dict[str, int] = {}
    for idx, name in enumerate(header):
        if name not in col_index:
            col_index[name] = idx

    def _require_col(col_name: str, role: str) -> int:
        norm = _normalize_text(col_name)
        if norm not in col_index:
            raise DataTableError(f"Declared {role} column {col_name!r} not found in table header {header}")
        return col_index[norm]

    feat_idx = _require_col(columns["feature"], "feature")
    eff_idx = _require_col(columns["effect_value"], "effect_value") if columns.get("effect_value") else None
    se_idx = _require_col(columns["se"], "se") if columns.get("se") else None
    p_idx = _require_col(columns["p_value"], "p_value") if columns.get("p_value") else None
    padj_idx = _require_col(columns["p_adjust"], "p_adjust") if columns.get("p_adjust") else None
    z_idx = _require_col(columns["z_score"], "z_score") if columns.get("z_score") else None
    stat_idx = _require_col(columns["stat_value"], "stat_value") if columns.get("stat_value") else None
    flag_idx = _require_col(columns["author_hit_flag"], "author_hit_flag") if columns.get("author_hit_flag") else None

    raw_effect_metric = columns.get("effect_metric")
    effect_metric: str | None = None
    if raw_effect_metric is not None:
        effect_metric_raw = _normalize_text(str(raw_effect_metric))
        effect_metric = re.sub(r"[\t\r\n]+", " ", effect_metric_raw)

    raw_stat_metric = columns.get("stat_metric")
    stat_metric: str | None = None
    if raw_stat_metric is not None:
        stat_metric_raw = _normalize_text(str(raw_stat_metric))
        stat_metric = re.sub(r"[\t\r\n]+", " ", stat_metric_raw)
    elif z_idx is not None:
        stat_metric = "z_score"
    stat_is_unsigned = _is_unsigned_stat_metric(stat_metric)
    has_stat_cols = (z_idx is not None) or (stat_idx is not None)
    decimal_sep = source.get("decimal_separator") or "."
    feature_namespace = table_spec["feature_namespace"]
    taxon = table_spec["taxon"]

    if feature_map is None:
        reg_index = _build_registry_feature_index(taxon, repo_root=repo_root)

        def _lookup_feature(raw_symbol: str) -> tuple[str, str] | None:
            return reg_index.get(raw_symbol.lower())
    elif callable(feature_map):
        _lookup_feature = feature_map
    else:
        ci_map = {k.lower(): (v, k) for k, v in feature_map.items()}

        def _lookup_feature(raw_symbol: str) -> tuple[str, str] | None:
            return ci_map.get(raw_symbol.lower())

    by_reason: dict[str, int] = {k: 0 for k in EXCLUSION_REASONS}
    blank_feature_count = 0
    total_source_rows = len(raw_rows)
    mapped_feature_rows = 0
    valid_rows: list[dict[str, Any]] = []

    needed_indices = [
        i for i in (feat_idx, eff_idx, se_idx, p_idx, padj_idx, z_idx, stat_idx, flag_idx) if i is not None
    ]
    min_row_len = max(needed_indices) + 1

    for src_row_idx, row_vals in raw_rows:
        if all(v is None or (isinstance(v, str) and not v.strip()) for v in row_vals):
            if drop_blank_feature:
                blank_feature_count += 1
            else:
                by_reason["parse_error"] += 1
            continue

        if len(row_vals) < min_row_len:
            by_reason["parse_error"] += 1
            continue

        def _cell(i: int | None) -> Any:
            if i is None or i >= len(row_vals):
                return None
            return row_vals[i]

        # Check uncached formula in any used column
        if any((src_row_idx, ci) in uncached_formulas for ci in needed_indices):
            by_reason["parse_error"] += 1
            continue

        raw_feat = _cell(feat_idx)
        if _is_excel_date_mangled_feature(raw_feat, feature_namespace):
            by_reason["excel_date_mangled_feature"] += 1
            continue

        feat_str = "" if raw_feat is None else _normalize_text(str(raw_feat))
        if not feat_str:
            if drop_blank_feature:
                blank_feature_count += 1
            else:
                by_reason["parse_error"] += 1
            continue
        if any(ch in feat_str for ch in ("\t", "\r", "\n")):
            by_reason["parse_error"] += 1
            continue

        mapped = _lookup_feature(feat_str)
        if mapped is None:
            by_reason["unmapped_feature"] += 1
            continue
        canonical_id, canonical_label = mapped
        if any(ch in canonical_id for ch in ("\t", "\r", "\n")):
            by_reason["parse_error"] += 1
            continue

        eff_val: float | None = None
        if eff_idx is not None:
            eff_val, eff_err = _parse_numeric_cell(_cell(eff_idx), decimal_separator=decimal_sep)
            if eff_err == "parse_error":
                by_reason["parse_error"] += 1
                continue
            if eff_err == "non_finite" or eff_val is None:
                by_reason["non_finite_effect"] += 1
                continue

        z_val: float | None = None
        if z_idx is not None:
            z_val, z_err = _parse_numeric_cell(_cell(z_idx), decimal_separator=decimal_sep)
            if z_err == "parse_error":
                by_reason["parse_error"] += 1
                continue
            if z_err == "non_finite" or z_val is None:
                by_reason["non_finite_effect"] += 1
                continue

        stat_val: float | None = None
        if stat_idx is not None:
            stat_val, stat_err = _parse_numeric_cell(_cell(stat_idx), decimal_separator=decimal_sep)
            if stat_err == "parse_error":
                by_reason["parse_error"] += 1
                continue
            if stat_err == "non_finite" or stat_val is None or (stat_is_unsigned and stat_val < 0.0):
                by_reason["non_finite_effect"] += 1
                continue

        se_val: float | None = None
        if se_idx is not None:
            se_val, se_err = _parse_numeric_cell(_cell(se_idx), decimal_separator=decimal_sep)
            if se_err == "parse_error":
                by_reason["parse_error"] += 1
                continue
            if se_err == "non_finite":
                by_reason["non_finite_effect"] += 1
                continue

        p_val: float | None = None
        if p_idx is not None:
            p_val, p_err = _parse_numeric_cell(_cell(p_idx), decimal_separator=decimal_sep)
            if p_err == "parse_error":
                by_reason["parse_error"] += 1
                continue
            if p_err == "non_finite" or (p_val is not None and not (0.0 <= p_val <= 1.0)):
                by_reason["non_finite_p"] += 1
                continue

        padj_val: float | None = None
        if padj_idx is not None:
            padj_val, padj_err = _parse_numeric_cell(_cell(padj_idx), decimal_separator=decimal_sep)
            if padj_err == "parse_error":
                by_reason["parse_error"] += 1
                continue
            if padj_err == "non_finite" or (padj_val is not None and not (0.0 <= padj_val <= 1.0)):
                by_reason["non_finite_p"] += 1
                continue

        # If p_value/p_adjust column is declared and all declared p-columns are missing (NA) on this row:
        if (p_idx is not None or padj_idx is not None) and p_val is None and padj_val is None:
            by_reason["non_finite_p"] += 1
            continue

        mapped_feature_rows += 1
        row_rec: dict[str, Any] = {
            "feature_id": canonical_id,
            "feature_label": canonical_label,
            "effect_metric": effect_metric,
            "effect_value": eff_val,
            "se": se_val,
            "p_value": p_val,
            "p_adjust": padj_val,
            "source_row_index": src_row_idx,
            "_author_hit": _is_truthy_flag(_cell(flag_idx)) if flag_idx is not None else False,
        }
        if z_idx is not None:
            row_rec["z_score"] = z_val
        if stat_idx is not None:
            row_rec["stat_value"] = stat_val
        if has_stat_cols and stat_metric is not None:
            row_rec["stat_metric"] = stat_metric
        valid_rows.append(row_rec)

    # Duplicate feature handling
    by_feat: dict[str, list[dict[str, Any]]] = {}
    for row in valid_rows:
        by_feat.setdefault(row["feature_id"], []).append(row)

    emitted_rows: list[dict[str, Any]] = []
    for fid, group in by_feat.items():
        if len(group) == 1:
            emitted_rows.append(group[0])
        elif dup_policy == "error":
            raise DataTableError(
                f"Duplicate feature_id {fid!r} found ({len(group)} rows) with duplicate_feature_policy='error'"
            )
        else:
            def _dup_rank(r: dict[str, Any]) -> tuple[float, float, int]:
                sig = r["p_adjust"] if r["p_adjust"] is not None else (r["p_value"] if r["p_value"] is not None else math.inf)
                return (sig, _row_rank_tiebreak(r), r["source_row_index"])

            group.sort(key=_dup_rank)
            emitted_rows.append(group[0])
            by_reason["duplicate_feature"] += len(group) - 1

    # Canonical sort: feature_id UTF-8 ascending, then source_row_index integer ascending
    emitted_rows.sort(key=lambda r: (r["feature_id"].encode("utf-8"), r["source_row_index"]))

    # Streaming canonical TSV SHA-256
    hasher = hashlib.sha256()
    if has_stat_cols:
        hasher.update(CANONICAL_HEADER_WITH_STAT.encode("utf-8"))
        for r in emitted_rows:
            line = (
                f"{r['feature_id']}\t"
                f"{'' if r['effect_metric'] is None else r['effect_metric']}\t"
                f"{'' if r['effect_value'] is None else format_float_sigfigs(r['effect_value'])}\t"
                f"{'' if r['se'] is None else format_float_sigfigs(r['se'])}\t"
                f"{'' if r['p_value'] is None else format_float_sigfigs(r['p_value'])}\t"
                f"{'' if r['p_adjust'] is None else format_float_sigfigs(r['p_adjust'])}\t"
                f"{'' if stat_metric is None else stat_metric}\t"
                f"{'' if r.get('z_score') is None else format_float_sigfigs(r['z_score'])}\t"
                f"{'' if r.get('stat_value') is None else format_float_sigfigs(r['stat_value'])}\t"
                f"{r['source_row_index']}\n"
            )
            hasher.update(line.encode("utf-8"))
    else:
        hasher.update(CANONICAL_HEADER.encode("utf-8"))
        for r in emitted_rows:
            line = (
                f"{r['feature_id']}\t"
                f"{'' if r['effect_metric'] is None else r['effect_metric']}\t"
                f"{'' if r['effect_value'] is None else format_float_sigfigs(r['effect_value'])}\t"
                f"{'' if r['se'] is None else format_float_sigfigs(r['se'])}\t"
                f"{'' if r['p_value'] is None else format_float_sigfigs(r['p_value'])}\t"
                f"{'' if r['p_adjust'] is None else format_float_sigfigs(r['p_adjust'])}\t"
                f"{r['source_row_index']}\n"
            )
            hasher.update(line.encode("utf-8"))
    output_sha256 = hasher.hexdigest()

    if blank_feature_count > 0:
        by_reason["blank_feature"] = blank_feature_count
    total_excluded = sum(by_reason.values())
    assert total_source_rows == len(emitted_rows) + total_excluded

    mapping_denom = total_source_rows - blank_feature_count
    mapping_rate = round((mapped_feature_rows / mapping_denom), 4) if mapping_denom > 0 else 0.0

    claim_rows = [dict(r) if isinstance(r, Mapping) else r for r in (claim_evidence or [])]
    if len(claim_rows) > MAX_CLAIM_EVIDENCE_ROWS:
        raise DataTableError(f"claim_evidence has {len(claim_rows)} rows, exceeding cap of {MAX_CLAIM_EVIDENCE_ROWS}")
    ce_errs = _validate_claim_evidence_rows(claim_rows, columns)
    if ce_errs:
        raise DataTableError("; ".join(ce_errs))
    claimed_fids = {r["feature_id"] for r in claim_rows}

    top_unclaimed = _extract_top_unclaimed(
        emitted_rows,
        claimed_feature_ids=claimed_fids,
        has_p_adjust=padj_idx is not None,
        has_p_value=p_idx is not None,
        has_author_hit_flag=flag_idx is not None,
        has_z_score=z_idx is not None,
        has_stat_value=stat_idx is not None,
        stat_metric=stat_metric,
    )

    if emitted_out is not None:
        emitted_out.extend(emitted_rows)

    out_columns: dict[str, Any] = {
        "feature": columns["feature"],
        "effect_metric": effect_metric,
        "effect_value": columns.get("effect_value"),
        "se": columns.get("se"),
        "p_value": columns.get("p_value"),
        "p_adjust": columns.get("p_adjust"),
        "author_hit_flag": columns.get("author_hit_flag"),
    }
    if z_idx is not None:
        out_columns["z_score"] = columns.get("z_score")
    if stat_idx is not None:
        out_columns["stat_value"] = columns.get("stat_value")
    if has_stat_cols and stat_metric is not None:
        out_columns["stat_metric"] = stat_metric

    return {
        "table_id": table_spec["table_id"],
        "stage": "author_table_only",
        "context_id": table_spec["context_id"],
        "experiment_id": table_spec["experiment_id"],
        "taxon": taxon,
        "feature_namespace": feature_namespace,
        "source": {
            "kind": source["kind"],
            "source_uri": source["source_uri"],
            "supplement_filename": source.get("supplement_filename"),
            "repository": source.get("repository"),
            "accession": source.get("accession"),
            "listed_in_section": source.get("listed_in_section"),
            "archive_member": archive_member,
            "sheet": source.get("sheet"),
            "cell_range": source.get("cell_range"),
            "encoding": source.get("encoding"),
            "decimal_separator": decimal_sep,
        },
        "columns": out_columns,
        "row_filters": {
            "drop_blank_feature": drop_blank_feature,
            "duplicate_feature_policy": dup_policy,
        },
        "low_mapping_reason": table_spec.get("low_mapping_reason"),
        "input": {
            "bytes": len(raw_bytes),
            "sha256": input_sha256,
            "archive_member_sha256": archive_member_sha256,
        },
        "output_fingerprint": {
            "canonical_format": CANONICAL_FORMAT,
            "float_sigfigs": FLOAT_SIGFIGS,
            "total_source_rows": total_source_rows,
            "emitted_rows": len(emitted_rows),
            "mapped_feature_rows": mapped_feature_rows,
            "mapping_rate": mapping_rate,
            "sha256": output_sha256,
            "claim_evidence_sha256": canonical_json_sha256(claim_rows),
            "top_unclaimed_sha256": canonical_json_sha256(top_unclaimed),
        },
        "exclusions_summary": {
            "total_excluded": total_excluded,
            "by_reason": by_reason,
        },
        "claim_evidence": claim_rows,
        "top_unclaimed": top_unclaimed,
    }


def _load_data_schema(filename: str, repo_root: Path | None = None) -> dict[str, Any]:
    root = repo_root or find_repo_root()
    schema_path = root / "schema" / "data_v0.1" / filename
    return json.loads(schema_path.read_text(encoding="utf-8"))


_JSON_SCHEMA_VALIDATOR_CACHE: dict[str, Any] = {}
_JSON_SCHEMA_VALIDATOR_CACHE_MAX = 32


def _validate_json_schema(instance: Any, schema: dict[str, Any]) -> list[str]:
    cache_key = json.dumps(schema, sort_keys=True, separators=(",", ":"))
    validator = _JSON_SCHEMA_VALIDATOR_CACHE.get(cache_key)
    if validator is None:
        validator = jsonschema.Draft202012Validator(schema)
        if len(_JSON_SCHEMA_VALIDATOR_CACHE) >= _JSON_SCHEMA_VALIDATOR_CACHE_MAX:
            _JSON_SCHEMA_VALIDATOR_CACHE.clear()
        _JSON_SCHEMA_VALIDATOR_CACHE[cache_key] = validator
    errs: list[str] = []
    for error in sorted(validator.iter_errors(instance), key=lambda e: list(e.path)):
        loc = ".".join(str(p) for p in error.path) or "$"
        errs.append(f"{loc}: {error.message}")
    return errs


def _table_checks(
    data_doc: dict[str, Any], reproduction_docs: list[dict[str, Any]], table_id: str
) -> list[tuple[str, dict[str, Any], str]]:
    """Outcome of every receipt by another account for one table: (checker login, receipt, outcome).

    Outcomes: 'agreed', 'disagreed', 'upstream' (the checker's upstream file changed or was unavailable),
    'input_differs' (the checker ran a different input file).
    """
    orig_login = str(data_doc["provenance"]["contributor"]).strip().lower()
    orig_uid = data_doc["provenance"].get("contributor_id")
    tbl = next(t for t in data_doc.get("tables", []) if t["table_id"] == table_id)
    exp_in = tbl["input"]["sha256"]
    exp_out = tbl["output_fingerprint"]["sha256"]
    exp_ce = tbl["output_fingerprint"]["claim_evidence_sha256"]
    exp_tu = tbl["output_fingerprint"]["top_unclaimed_sha256"]

    checks: list[tuple[str, dict[str, Any], str]] = []
    for rdoc in reproduction_docs:
        if rdoc.get("paper_id") != data_doc.get("paper_id"):
            continue
        rlogin = str(rdoc["provenance"]["contributor"]).strip().lower()
        ruid = rdoc["provenance"].get("contributor_id")
        if rlogin == orig_login:
            continue
        if orig_uid is not None and ruid is not None and int(orig_uid) == int(ruid):
            continue
        for rtbl in rdoc.get("tables", []):
            if rtbl.get("table_id") != table_id:
                continue
            up = rtbl.get("upstream_status")
            if up in ("upstream_file_changed", "upstream_file_unavailable") or rtbl.get("status") in (
                "upstream_file_changed",
                "upstream_file_unavailable",
            ):
                checks.append((rlogin, rdoc, "upstream"))
            elif up != "matched":
                continue
            elif rtbl.get("input_sha256") != exp_in:
                checks.append((rlogin, rdoc, "input_differs"))
            elif rtbl.get("status", "match") != "mismatch" and (
                rtbl.get("output_sha256") == exp_out
                and rtbl.get("claim_evidence_sha256") == exp_ce
                and rtbl.get("top_unclaimed_sha256") == exp_tu
            ):
                checks.append((rlogin, rdoc, "agreed"))
            else:
                checks.append((rlogin, rdoc, "disagreed"))
    return checks


def compute_verification_status(
    data_doc: dict[str, Any],
    reproduction_docs: list[dict[str, Any]],
    *,
    audit_entries: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute compile-time verification status per table_id from immutable files.

    Owner rulings (2026-12-04):
    - 0 independent reproductions -> 'not_yet_reproduced' (shown on map, marked not yet reproduced)
    - >= 1 matching independent reproduction and 0 mismatches -> 'reproduced'
    - >= 1 mismatch from another account -> 'disputed'
    - >= 2 mismatches from distinct other accounts -> flags 'replaceable_junk': True
    - Reserved: matching lab-machine audit entry -> 'audited'
    """
    audited_by_table = {
        e["table_id"]: e
        for e in (audit_entries or [])
        if e.get("paper_id") == data_doc.get("paper_id")
    }

    statuses: dict[str, dict[str, Any]] = {}
    for tbl in data_doc.get("tables", []):
        tid = tbl["table_id"]
        matching: set[str] = set()
        mismatching: set[str] = set()
        upstream_changed: set[str] = set()
        version_mismatch: set[str] = set()

        for rlogin, rdoc, outcome in _table_checks(data_doc, reproduction_docs, tid):
            if outcome == "upstream":
                upstream_changed.add(rlogin)
                continue
            if outcome == "agreed":
                matching.add(rlogin)
            elif outcome == "disagreed":
                mismatching.add(rlogin)
            else:
                continue
            versions_match = (
                rdoc.get("data_schema_version") == data_doc.get("data_schema_version")
                and rdoc.get("a4b_version") == data_doc.get("a4b_version")
                and rdoc.get("registry_version") == data_doc.get("registry_version")
            )
            if not versions_match:
                version_mismatch.add(rlogin)

        audit = audited_by_table.get(tid)
        replaceable_junk = len(mismatching) >= 2
        if audit is not None:
            if audit.get("status") == "passed":
                state = "audited"
            else:
                state = "disputed"
        elif len(mismatching) >= 1:
            state = "disputed"
        elif len(matching) >= 1:
            state = "reproduced"
        else:
            state = "not_yet_reproduced"

        statuses[tid] = {
            "table_id": tid,
            "status": state,
            "replaceable_junk": replaceable_junk,
            "matching_reproducers": sorted(matching),
            "mismatching_reproducers": sorted(mismatching),
            "upstream_changed_reproducers": sorted(upstream_changed),
            "upstream_changed_badge": bool(upstream_changed),
            "version_mismatch_reproducers": sorted(version_mismatch),
            "version_mismatch_badge": bool(version_mismatch),
            "map_label": VERIFICATION_LABELS[state],
        }
    return statuses


_XML_ENCODING_RE = re.compile(r'<\?xml[^>]*\bencoding\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)
_XML_ENTITY_RE = re.compile(r"<!ENTITY\b", re.IGNORECASE)
_RAW_CONTRIBUTOR_ID_LINE_RE = re.compile(r"^[ \t]*contributor_id:[ \t]*(.*)$")
_BLOCK_SCALAR_HEADER_RE = re.compile(r"^[^:#][^:]*:\s*[|>][+-]?\d*(?:\s+#.*)?$|^-\s*[|>][+-]?\d*(?:\s+#.*)?$")
_ACCESSION_SHAPE_BY_REPOSITORY: dict[str, re.Pattern[str]] = {
    "geo": re.compile(
        r"^(?:GS[EM]\d+|GDS\d+|GPL\d+|PRJ[NED][A-Z]\d+|[ESD]R[APRSX]\d+|SAM[NED][A-Z]?\d+)$",
        re.IGNORECASE,
    ),
    "arrayexpress": re.compile(r"^E-[A-Z]{3,8}-\d+$", re.IGNORECASE),
    "biostudies": re.compile(r"^S-[A-Z]{2,10}\d+$", re.IGNORECASE),
    "zenodo": re.compile(
        r"^(?:(?:https?://(?:dx\.)?doi\.org/|doi:\s*)?10\.5281/zenodo\.\d+|zenodo\.\d+)$",
        re.IGNORECASE,
    ),
    "figshare": re.compile(
        r"^(?:(?:https?://(?:dx\.)?doi\.org/|doi:\s*)?10\.6084/m9\.figshare\.[A-Za-z0-9._-]+|figshare\.\d+)$",
        re.IGNORECASE,
    ),
    "dryad": re.compile(
        r"^(?:(?:https?://(?:dx\.)?doi\.org/|doi:\s*)?10\.5061/dryad\.[A-Za-z0-9._/-]+|dryad\.[A-Za-z0-9._/-]+)$",
        re.IGNORECASE,
    ),
    "osf": re.compile(
        r"^(?:(?:https?://(?:dx\.)?doi\.org/|doi:\s*)?10\.17605/osf\.io/[A-Za-z0-9]{4,12}|"
        r"osf\.io/[A-Za-z0-9]{4,12})$",
        re.IGNORECASE,
    ),
    "mendeley data": re.compile(
        r"^(?:(?:https?://(?:dx\.)?doi\.org/|doi:\s*)?10\.17632/[A-Za-z0-9._-]+|"
        r"data\.mendeley\.com/datasets/[A-Za-z0-9._-]+)$",
        re.IGNORECASE,
    ),
    "github": re.compile(
        r"^(?:https?://github\.com/)?[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9._-]+(?:\.git)?$",
        re.IGNORECASE,
    ),
}


def _check_raw_contributor_ids(raw_text: str, label: str) -> list[str]:
    """Reject leading-zero/octal or non-canonical contributor_id integers before PyYAML parses them."""
    errs: list[str] = []
    in_block_indent: int | None = None
    for lineno, line in enumerate(raw_text.splitlines(), 1):
        stripped = line.lstrip(" ")
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(stripped)
        if in_block_indent is not None:
            if indent > in_block_indent:
                continue
            in_block_indent = None
        m = _RAW_CONTRIBUTOR_ID_LINE_RE.match(line)
        if m:
            val = m.group(1).split("#", 1)[0].strip(" \t")
            if val and val[0] not in ("'", '"') and not re.fullmatch(r"[1-9][0-9]*", val):
                errs.append(
                    f"{label}:{lineno}: provenance.contributor_id must be a canonical decimal positive integer, got {val!r}"
                )
            continue
        if _BLOCK_SCALAR_HEADER_RE.match(stripped):
            in_block_indent = indent
    return errs


def _classify_epmc_http_error(
    exc: urllib.error.HTTPError, pmcid: str, endpoint: str = "fullTextXML"
) -> DataTableError:
    try:
        if 300 <= exc.code < 400:
            return SourceVerificationUnavailable(
                f"Europe PMC returned unexpected redirect HTTP {exc.code} for {pmcid}; endpoint changed?"
            )
        if exc.code == 404:
            return DataTableError(
                f"{pmcid} not in Europe PMC open-access {endpoint} subset (HTTP 404); sources unverifiable"
            )
        if exc.code == 429 or exc.code >= 500:
            return SourceVerificationUnavailable(
                f"Europe PMC temporarily unavailable for {pmcid} (HTTP {exc.code})"
            )
        return DataTableError(f"Europe PMC returned HTTP {exc.code} for {pmcid} {endpoint}")
    finally:
        if exc.fp is not None:
            exc.fp.close()


def fetch_epmc_fulltext_xml(
    pmcid: str,
    *,
    timeout: float = SOURCE_XML_TIMEOUT_S,
    max_bytes: int = MAX_SOURCE_XML_BYTES,
) -> bytes:
    """Fetch read-only Europe PMC fullTextXML for `pmcid` with no redirects, total deadline, and strict 4 MB cap."""
    if not isinstance(pmcid, str) or not re.fullmatch(r"PMC[0-9]{1,12}", pmcid):
        raise DataTableError(f"Invalid PMCID for source verification: {pmcid!r}")
    url = f"{EPMC_REST_BASE}/{pmcid}/fullTextXML"
    opener = urllib.request.build_opener(_NoRedirect())
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    deadline = time.monotonic() + timeout
    try:
        with epmc_request_slot():
            with opener.open(req, timeout=timeout) as resp:
                return _stream_read_bounded(
                    resp, max_bytes, f"Europe PMC XML for {pmcid}", deadline=deadline
                )
    except urllib.error.HTTPError as exc:
        raise _classify_epmc_http_error(exc, pmcid) from exc
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        raise SourceVerificationUnavailable(
            f"Europe PMC unreachable for {pmcid}: {type(exc).__name__}: {exc}"
        ) from exc


def _validate_utf8_xml_bytes(xml_bytes: bytes, pmcid: str) -> str:
    """Enforce 4 MB cap, UTF-8-only encoding (no UTF-16/32 BOM or NUL), and zero DOCTYPE/ENTITY declarations."""
    if len(xml_bytes) > MAX_SOURCE_XML_BYTES:
        raise HostileInputError(
            f"Europe PMC XML for {pmcid} exceeds hard cap of {MAX_SOURCE_XML_BYTES} bytes"
        )
    if xml_bytes.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff", b"\xff\xfe", b"\xfe\xff")):
        raise HostileInputError(f"Europe PMC XML for {pmcid} uses forbidden UTF-16/UTF-32 BOM")
    if b"\x00" in xml_bytes:
        raise HostileInputError(f"Europe PMC XML for {pmcid} contains NUL bytes")
    try:
        xml_text = xml_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise HostileInputError(f"Europe PMC XML for {pmcid} is not valid UTF-8: {exc}") from exc
    enc_m = _XML_ENCODING_RE.search(xml_text[:512])
    if enc_m and enc_m.group(1).strip().lower() not in ("utf-8", "utf8"):
        raise HostileInputError(
            f"Europe PMC XML for {pmcid} declares unsupported encoding {enc_m.group(1)!r}"
        )
    if _XML_ENTITY_RE.search(xml_text):
        raise HostileInputError(
            f"Europe PMC XML for {pmcid} contains forbidden DOCTYPE/ENTITY declaration"
        )
    # Use Expat's StartDoctypeDeclHandler to catch internal DTD subsets even when SYSTEM/PUBLIC literals contain '>'
    expat_parser = xml.parsers.expat.ParserCreate()

    def _on_doctype(
        doctype_name: str,
        system_id: str | None,
        public_id: str | None,
        has_internal_subset: int,
    ) -> None:
        if has_internal_subset:
            raise HostileInputError(
                f"Europe PMC XML for {pmcid} contains forbidden internal DTD subset in DOCTYPE"
            )

    expat_parser.StartDoctypeDeclHandler = _on_doctype
    try:
        expat_parser.Parse(xml_bytes, True)
    except xml.parsers.expat.ExpatError as exc:
        raise HostileInputError(f"Europe PMC XML for {pmcid} is invalid XML: {exc}") from exc
    return xml_text


def _extract_xml_sources(root: ET.Element) -> tuple[set[str], list[str]]:
    """Return (exact supplement href basenames, lowercased text/link chunks) skipping citation/article-id/related trees."""
    supp_basenames: set[str] = set()
    repo_chunks: list[str] = []
    skip_tags = {"ref-list", "mixed-citation", "element-citation", "sub-article", "related-article", "article-id"}
    supp_tags = {"supplementary-material", "media", "inline-supplementary-material"}
    href_keys = ("{http://www.w3.org/1999/xlink}href", "xlink:href", "href")

    stack: list[ET.Element] = [root]
    while stack:
        elem = stack.pop()
        if elem.tail and elem.tail.strip():
            s = elem.tail.lower()
            repo_chunks.append(s)
            uq = unquote(s)
            if uq != s:
                repo_chunks.append(uq)
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag in skip_tags:
            continue
        if tag in supp_tags:
            for hk in href_keys:
                href = elem.attrib.get(hk)
                if href:
                    raw_name = unquote(Path(urlparse(href.strip()).path).name)
                    if raw_name and "/" not in raw_name and "\\" not in raw_name and raw_name not in (".", ".."):
                        supp_basenames.add(raw_name)
        if tag in ("ext-link", "uri"):
            for hk in href_keys:
                href = elem.attrib.get(hk)
                if href:
                    s = href.strip().lower()
                    repo_chunks.append(s)
                    uq = unquote(s)
                    if uq != s:
                        repo_chunks.append(uq)
        if elem.text and elem.text.strip():
            s = elem.text.lower()
            repo_chunks.append(s)
            uq = unquote(s)
            if uq != s:
                repo_chunks.append(uq)
        for child in reversed(list(elem)):
            stack.append(child)
    return supp_basenames, repo_chunks


def verify_data_sources(
    data_doc: dict[str, Any],
    *,
    source_fetcher: Callable[[str], bytes] | None = None,
    timeout: float = SOURCE_XML_TIMEOUT_S,
) -> dict[str, Any]:
    """Verify every table's declared supplement filename or repository accession against Europe PMC XML."""
    pmcid = str(data_doc.get("paper_id") or "")
    fetcher = source_fetcher or (lambda pid: fetch_epmc_fulltext_xml(pid, timeout=timeout))
    try:
        xml_bytes = fetcher(pmcid)
    except SourceVerificationUnavailable as exc:
        return {"passed": False, "not_checked": True, "reason": str(exc), "errors": [], "table_results": []}
    except urllib.error.HTTPError as exc:
        err = _classify_epmc_http_error(exc, pmcid)
        if isinstance(err, SourceVerificationUnavailable):
            return {"passed": False, "not_checked": True, "reason": str(err), "errors": [], "table_results": []}
        return {"passed": False, "not_checked": False, "reason": None, "errors": [str(err)], "table_results": []}
    except FileNotFoundError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        return {
            "passed": False,
            "not_checked": True,
            "reason": f"Europe PMC unreachable for {pmcid}: {type(exc).__name__}: {exc}",
            "errors": [],
            "table_results": [],
        }
    except (HostileInputError, DataTableError) as exc:
        return {"passed": False, "not_checked": False, "reason": None, "errors": [str(exc)], "table_results": []}

    try:
        xml_text = _validate_utf8_xml_bytes(xml_bytes, pmcid)
        root = ET.fromstring(xml_text)
        ids = article_ids(xml_bytes)
    except (HostileInputError, ET.ParseError, ValueError) as exc:
        return {
            "passed": False,
            "not_checked": False,
            "reason": None,
            "errors": [f"Europe PMC XML for {pmcid} is invalid: {exc}"],
            "table_results": [],
        }

    errors: list[str] = []
    table_results: list[dict[str, str]] = []
    xml_pmcid = ids.get("pmcid")
    if xml_pmcid != pmcid:
        errors.append(
            f"Europe PMC XML PMCID {xml_pmcid!r} does not match data.yaml paper_id {pmcid!r}"
        )
        return {"passed": False, "not_checked": False, "reason": None, "errors": errors, "table_results": []}

    def _norm_id_token(val: str) -> str:
        s = val.strip().lower()
        return re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", s)

    own_ids_norm = {
        _norm_id_token(str(v))
        for v in (pmcid, ids.get("pmcid"), ids.get("pmid"), ids.get("doi"))
        if v
    }

    supp_basenames, repo_chunks = _extract_xml_sources(root)
    github_commit_results: dict[tuple[str, str, str], tuple[str, str]] = {}
    not_checked_reason: str | None = None
    for tbl in data_doc.get("tables", []):
        tid = tbl["table_id"]
        src = tbl["source"]
        kind = src.get("kind")
        if kind == "pmc_supplement":
            raw_fn = str(src.get("supplement_filename") or "").strip()
            if (
                not raw_fn
                or "/" in raw_fn
                or "\\" in raw_fn
                or raw_fn in (".", "..")
                or ".." in Path(raw_fn).parts
            ):
                msg = f"table {tid}: supplement_filename {raw_fn!r} must be a plain filename without path components"
                errors.append(msg)
                table_results.append({"table_id": tid, "kind": str(kind), "status": "failed", "detail": msg})
            elif raw_fn not in supp_basenames:
                msg = (
                    f"table {tid}: supplement_filename {raw_fn!r} not found as an exact xlink:href basename in {pmcid} "
                    "Europe PMC supplementary-material/media XML"
                )
                errors.append(msg)
                table_results.append({"table_id": tid, "kind": str(kind), "status": "failed", "detail": msg})
            else:
                table_results.append({"table_id": tid, "kind": str(kind), "status": "verified", "detail": raw_fn})
        elif kind == "paper_named_repository":
            raw_acc = str(src.get("accession") or "").strip()
            repo_name = str(src.get("repository") or "").strip()
            repo_norm = repo_name.lower()
            acc_lower = raw_acc.lower()
            acc_no_doi = _norm_id_token(raw_acc)
            if acc_lower in own_ids_norm or acc_no_doi in own_ids_norm:
                msg = (
                    f"table {tid}: accession {raw_acc!r} matches the paper's own identifier "
                    "rather than an external dataset"
                )
                errors.append(msg)
                table_results.append({"table_id": tid, "kind": str(kind), "status": "failed", "detail": msg})
                continue
            repo_pat = _ACCESSION_SHAPE_BY_REPOSITORY.get(repo_norm)
            if repo_pat is None:
                msg = f"table {tid}: unsupported repository {repo_name!r} for source verification"
                errors.append(msg)
                table_results.append({"table_id": tid, "kind": str(kind), "status": "failed", "detail": msg})
                continue
            if not repo_pat.fullmatch(raw_acc):
                msg = (
                    f"table {tid}: accession {raw_acc!r} does not match expected "
                    f"{repo_name} identifier shape"
                )
                errors.append(msg)
                table_results.append({"table_id": tid, "kind": str(kind), "status": "failed", "detail": msg})
                continue
            candidates = {c for c in (acc_lower, acc_no_doi) if c}
            if repo_norm == "github":
                gh_slug = re.sub(r"^https?://github\.com/", "", acc_lower)
                gh_slug = re.sub(r"\.git$", "", gh_slug)
                uri_str = str(src.get("source_uri") or "")
                try:
                    validate_source_uri(uri_str, str(kind), repo_name, paper_id=pmcid, accession=raw_acc)
                except SourcePolicyError as exc:
                    msg = f"table {tid}: {exc}"
                    errors.append(msg)
                    table_results.append({"table_id": tid, "kind": str(kind), "status": "failed", "detail": msg})
                    continue
                patterns = [
                    re.compile(
                        r"(?<![a-z0-9_.-])(?:www\.)?github\.com/"
                        + re.escape(gh_slug)
                        + r"(?:\.git)?(?=$|[^a-z0-9_.-]|\.(?![a-z0-9_.-]))"
                    )
                ]
            else:
                patterns = [re.compile(r"(?<![a-z0-9])" + re.escape(c) + r"(?![a-z0-9])") for c in candidates]
            if not any(pat.search(chunk) for pat in patterns for chunk in repo_chunks):
                msg = f"table {tid}: accession {raw_acc!r} not found with token boundaries in {pmcid} Europe PMC full text"
                errors.append(msg)
                table_results.append({"table_id": tid, "kind": str(kind), "status": "failed", "detail": msg})
            elif repo_norm == "github" and (urlparse(uri_str).hostname or "").lower() == "raw.githubusercontent.com":
                gh_owner, gh_repo, gh_sha = _raw_github_parts(uri_str)
                gh_key = (gh_owner.lower(), gh_repo.lower(), gh_sha.lower())
                if gh_key not in github_commit_results:
                    try:
                        verify_github_commit_reachable(gh_owner, gh_repo, gh_sha, timeout=timeout)
                    except GitHubAuthError:
                        raise
                    except SourceVerificationUnavailable as exc:
                        github_commit_results[gh_key] = ("not_checked", str(exc))
                    except DataTableError as exc:
                        github_commit_results[gh_key] = ("failed", str(exc))
                    else:
                        github_commit_results[gh_key] = ("verified", raw_acc)
                gh_status, gh_detail = github_commit_results[gh_key]
                if gh_status == "not_checked":
                    if not_checked_reason is None:
                        not_checked_reason = gh_detail
                    table_results.append(
                        {"table_id": tid, "kind": str(kind), "status": "not_checked", "detail": gh_detail}
                    )
                    continue
                if gh_status == "failed":
                    msg = f"table {tid}: {gh_detail}"
                    errors.append(msg)
                    table_results.append(
                        {"table_id": tid, "kind": str(kind), "status": "failed", "detail": msg}
                    )
                    continue
                table_results.append({"table_id": tid, "kind": str(kind), "status": "verified", "detail": raw_acc})
            else:
                table_results.append({"table_id": tid, "kind": str(kind), "status": "verified", "detail": raw_acc})
        else:
            msg = f"table {tid}: unsupported source.kind {kind!r} for source verification"
            errors.append(msg)
            table_results.append({"table_id": tid, "kind": str(kind), "status": "failed", "detail": msg})

    if not errors and not_checked_reason is not None:
        return {
            "passed": False,
            "not_checked": True,
            "reason": not_checked_reason,
            "errors": [],
            "table_results": table_results,
        }

    return {
        "passed": not errors,
        "not_checked": False,
        "reason": None,
        "errors": errors,
        "table_results": table_results,
    }


AGREEMENT_MIN_CHECKS = 3


def _load_checked_yaml(path: Path, max_bytes: int, schema: dict[str, Any], label: str) -> dict[str, Any]:
    try:
        doc = _safe_load_no_aliases(_read_regular_file_bounded(path, max_bytes, label).decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
        raise DataTableError(f"{label}: failed to parse: {exc}") from exc
    errs = _validate_json_schema(doc, schema)
    if errs:
        raise DataTableError(f"{label}: {'; '.join(errs)}")
    return doc


def _is_finite_number(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, TypeError, ValueError):
        return False


def contributor_agreement(papers_root: Path, *, only_dirs: set[Path] | None = None) -> dict[int, dict[str, Any]]:
    """Count, per data contributor, how other accounts' receipts compare with their tables.

    One check is one (table, receipt by another account) pair. Raises DataTableError on any
    data.yaml or receipt that cannot be read, fails its schema or does not pass `check_data_entry`.
    With `only_dirs`, paper folders not in the set (resolved paths) are not read.
    """
    data_schema = _load_data_schema("data.schema.json")
    repro_schema = _load_data_schema("reproduction.schema.json")
    counts = {"agreed": "agreed", "disagreed": "disagreed", "upstream": "not_comparable", "input_differs": "not_comparable"}
    result: dict[int, dict[str, Any]] = {}
    if only_dirs is not None:
        resolved_root = Path(papers_root).resolve()
        data_paths = sorted(
            pdir / "data.yaml"
            for pdir in only_dirs
            if pdir.parent.parent.resolve() == resolved_root
            and ((pdir / "data.yaml").exists() or (pdir / "data.yaml").is_symlink())
        )
    else:
        data_paths = sorted(Path(papers_root).glob("*/*/data.yaml"))
    for data_path in data_paths:
        pdir = data_path.parent
        if only_dirs is not None and pdir.resolve() not in only_dirs:
            continue
        try:
            verdict = check_data_entry(pdir)
            if not verdict["passed"]:
                raise DataTableError(f"{pdir}: data entry does not pass its check: {'; '.join(verdict['errors'])}")
            data_doc = _load_checked_yaml(data_path, MAX_DATA_YAML_BYTES, data_schema, str(data_path))
            receipts = [
                _load_checked_yaml(p, MAX_REPRODUCTION_YAML_BYTES, repro_schema, str(p))
                for p in sorted((pdir / "reproductions").glob("*.yaml"))
            ]
        except DataTableError:
            raise
        except (ValueError, OSError) as exc:
            raise DataTableError(f"{pdir}: {exc}") from exc
        prov = data_doc["provenance"]
        entry = result.setdefault(
            int(prov["contributor_id"]),
            {"login": prov["contributor"], "checked": 0, "agreed": 0, "disagreed": 0, "not_comparable": 0},
        )
        entry["login"] = prov["contributor"]
        for tbl in data_doc["tables"]:
            for _, _, outcome in _table_checks(data_doc, receipts, tbl["table_id"]):
                entry[counts[outcome]] += 1
                entry["checked"] += 1
    return result


def check_data_entry(
    paper_dir: str | Path,
    *,
    repo_root: Path | None = None,
    verify_sources: bool = False,
    source_fetcher: Callable[[str], bytes] | None = None,
    table_id: str | None = None,
) -> dict[str, Any]:
    """Validate `data.yaml` and any `reproductions/*.yaml` in a paper directory."""
    pdir = Path(paper_dir)
    errors: list[str] = []
    warnings: list[str] = []
    orphaned_claims: list[dict[str, str]] = []
    reproduction_docs: list[dict[str, Any]] = []

    def _fail_early(err_list: list[str]) -> dict[str, Any]:
        return {
            "passed": False,
            "not_checked": False,
            "reason": None,
            "sources_checked": False,
            "source_checks": [],
            "errors": err_list,
            "warnings": warnings,
            "orphaned_claims": orphaned_claims,
            "verification_status": {},
        }

    data_path = pdir / "data.yaml"
    if not data_path.exists() and not data_path.is_symlink():
        return _fail_early([f"Missing data.yaml in {pdir}"])

    try:
        raw_data = _read_regular_file_bounded(data_path, MAX_DATA_YAML_BYTES, "data.yaml")
    except ValueError as exc:
        return _fail_early([str(exc)])

    try:
        raw_data_text = raw_data.decode("utf-8")
        data_doc = _safe_load_no_aliases(raw_data_text)
    except (UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
        return _fail_early([f"Failed to parse data.yaml: {exc}"])

    errors.extend(_check_raw_contributor_ids(raw_data_text, "data.yaml"))

    data_schema = _load_data_schema("data.schema.json", repo_root=repo_root)
    schema_errs = _validate_json_schema(data_doc, data_schema)
    errors.extend(f"data.yaml {e}" for e in schema_errs)

    if not isinstance(data_doc, dict) or schema_errs:
        return _fail_early(errors)

    # Paper ID must match folder name
    if data_doc["paper_id"] != pdir.name:
        errors.append(
            f"data.yaml paper_id {data_doc['paper_id']!r} does not match folder name {pdir.name!r}"
        )

    # Check claims.yaml if present (skipped_method_performance_claims & orphaned claim_ids)
    claims_path = pdir / "claims.yaml"
    known_claim_ids: set[str] | None = None
    if claims_path.exists():
        try:
            claims_bytes = _read_regular_file_bounded(claims_path, MAX_CLAIMS_YAML_BYTES, "claims.yaml")
            claims_doc = _safe_load_no_aliases(claims_bytes.decode("utf-8"))
            raw_claims = claims_doc.get("claims") if isinstance(claims_doc, dict) else []
            claims_list = raw_claims if isinstance(raw_claims, list) else []
            known_claim_ids = {
                cid
                for c in claims_list
                if isinstance(c, dict)
                for cid in (c.get("claim_id") if c.get("claim_id") is not None else c.get("id"),)
                if isinstance(cid, str) and cid
            }
            method_perf_count = sum(
                1 for c in claims_list
                if isinstance(c, dict) and c.get("claim_kind") == "method_performance"
            )
            if data_doc["skipped_method_performance_claims"] != method_perf_count:
                errors.append(
                    f"skipped_method_performance_claims={data_doc['skipped_method_performance_claims']} "
                    f"does not match method_performance claims in claims.yaml ({method_perf_count})"
                )
        except (ValueError, UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
            errors.append(f"Failed to read claims.yaml: {exc}")

    seen_table_ids: set[str] = set()
    total_slice_rows = 0
    for tbl in data_doc["tables"]:
        tid = tbl["table_id"]
        if tid in seen_table_ids:
            errors.append(f"Duplicate table_id {tid!r} in data.yaml")
        seen_table_ids.add(tid)
        total_slice_rows += len(tbl["claim_evidence"]) + len(tbl["top_unclaimed"])

        src = tbl["source"]
        try:
            validate_source_uri(
                src["source_uri"],
                src["kind"],
                src.get("repository"),
                paper_id=data_doc["paper_id"],
                accession=src.get("accession"),
            )
        except SourcePolicyError as exc:
            errors.append(f"table {tid}: {exc}")

        if src["kind"] == "pmc_supplement":
            if not src.get("supplement_filename"):
                errors.append(f"table {tid}: pmc_supplement requires supplement_filename")
        elif src["kind"] == "paper_named_repository":
            for req_field in ("repository", "accession", "listed_in_section"):
                if not src.get(req_field):
                    errors.append(f"table {tid}: paper_named_repository requires {req_field}")

        fp = tbl["output_fingerprint"]
        exc_sum = tbl["exclusions_summary"]
        by_reason_sum = sum(exc_sum["by_reason"].values())
        if exc_sum["total_excluded"] != by_reason_sum:
            errors.append(
                f"table {tid}: exclusions_summary.total_excluded ({exc_sum['total_excluded']}) "
                f"!= sum(by_reason) ({by_reason_sum})"
            )
        if fp["total_source_rows"] != fp["emitted_rows"] + exc_sum["total_excluded"]:
            errors.append(
                f"table {tid}: total_source_rows ({fp['total_source_rows']}) "
                f"!= emitted_rows ({fp['emitted_rows']}) + total_excluded ({exc_sum['total_excluded']})"
            )

        if not _is_finite_number(fp["mapping_rate"]):
            errors.append(
                f"table {tid}: output_fingerprint.mapping_rate {str(fp['mapping_rate'])[:40]!r} is not a finite number"
            )
        elif fp["mapping_rate"] < 0.50:
            if not tbl.get("low_mapping_reason"):
                errors.append(
                    f"table {tid}: mapping_rate {fp['mapping_rate']} < 0.50 requires low_mapping_reason"
                )
        elif fp["mapping_rate"] < 0.80:
            warnings.append(f"MARK table {tid}: mapping_rate {fp['mapping_rate']} < 0.80")

        for col_err in _validate_columns_spec(tbl["columns"]):
            errors.append(f"table {tid}: {col_err}")

        errors.extend(
            _validate_summary_rows(
                tbl["claim_evidence"],
                tbl["columns"],
                context_label=f"table {tid} claim_evidence",
                require_direction_check=True,
            )
        )
        errors.extend(
            _validate_summary_rows(
                tbl["top_unclaimed"],
                tbl["columns"],
                context_label=f"table {tid} top_unclaimed",
                require_direction_check=False,
            )
        )

        ce_hash = canonical_json_sha256(tbl["claim_evidence"])
        if fp["claim_evidence_sha256"] != ce_hash:
            errors.append(
                f"table {tid}: claim_evidence_sha256 mismatch (recorded {fp['claim_evidence_sha256']}, "
                f"computed {ce_hash})"
            )
        tu_hash = canonical_json_sha256(tbl["top_unclaimed"])
        if fp["top_unclaimed_sha256"] != tu_hash:
            errors.append(
                f"table {tid}: top_unclaimed_sha256 mismatch (recorded {fp['top_unclaimed_sha256']}, "
                f"computed {tu_hash})"
            )

        if known_claim_ids is not None:
            for ce in tbl["claim_evidence"]:
                cid = ce["claim_id"]
                if cid not in known_claim_ids:
                    orphaned_claims.append({
                        "table_id": tid,
                        "claim_id": cid,
                        "status": "orphaned",
                    })
                    warnings.append(f"ORPHANED table {tid}: claim_id {cid!r} not found in claims.yaml")

    if total_slice_rows > MAX_TOTAL_SLICE_ROWS_PER_PAPER:
        errors.append(
            f"data.yaml has {total_slice_rows} total claim_evidence + top_unclaimed rows, "
            f"exceeding paper cap of {MAX_TOTAL_SLICE_ROWS_PER_PAPER}"
        )
    if table_id is not None:
        if not isinstance(table_id, str) or not table_id.strip():
            errors.append("table_id must be a non-empty string")
        elif table_id not in seen_table_ids:
            errors.append(f"table_id {table_id!r} not found in data.yaml")

    # Validate reproductions/*.yaml
    repro_dir = pdir / "reproductions"
    if repro_dir.exists() or repro_dir.is_symlink():
        if repro_dir.is_symlink() or not repro_dir.is_dir():
            errors.append("reproductions must be a regular directory")
        else:
            repro_schema = _load_data_schema("reproduction.schema.json", repo_root=repo_root)
            orig_login = data_doc["provenance"]["contributor"].strip().lower()
            orig_uid = data_doc["provenance"]["contributor_id"]
            seen_logins: set[str] = set()
            seen_uids: set[int] = set()
            entries = sorted(repro_dir.iterdir())
            non_regular_entries: set[Path] = set()
            for rpath in entries:
                if rpath.is_symlink() or not rpath.is_file():
                    errors.append(
                        f"reproductions/{rpath.name}: must be a regular file (symlinks and directories are refused)"
                    )
                    non_regular_entries.add(rpath)
            yaml_entries = [p for p in entries if p not in non_regular_entries and p.name.endswith(".yaml")]
            if len(yaml_entries) > MAX_REPRODUCTION_FILES:
                errors.append(
                    f"reproductions/ has {len(yaml_entries)} files, exceeding cap of {MAX_REPRODUCTION_FILES}"
                )

            for rpath in entries:
                if rpath in non_regular_entries:
                    continue
                if not rpath.name.endswith(".yaml"):
                    errors.append(f"reproductions/{rpath.name}: only .yaml files are permitted")
                    continue
                stem = rpath.stem
                if stem != stem.lower() or not _LOGIN_LOWER_RE.fullmatch(stem):
                    errors.append(
                        f"reproductions/{rpath.name}: filename must be lowercase GitHub login"
                    )
                if stem.lower() in seen_logins:
                    errors.append(f"reproductions/{rpath.name}: duplicate reproducer login {stem.lower()!r}")
                seen_logins.add(stem.lower())

                try:
                    rbytes = _read_regular_file_bounded(
                        rpath, MAX_REPRODUCTION_YAML_BYTES, f"reproductions/{rpath.name}"
                    )
                except ValueError as exc:
                    errors.append(str(exc))
                    continue

                try:
                    rtext = rbytes.decode("utf-8")
                    rdoc = _safe_load_no_aliases(rtext)
                except (UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
                    errors.append(f"reproductions/{rpath.name}: failed to parse YAML: {exc}")
                    continue

                errors.extend(_check_raw_contributor_ids(rtext, f"reproductions/{rpath.name}"))

                r_errs = _validate_json_schema(rdoc, repro_schema)
                if r_errs:
                    errors.extend(f"reproductions/{rpath.name} {e}" for e in r_errs)
                    continue

                if rdoc["paper_id"] != pdir.name:
                    errors.append(
                        f"reproductions/{rpath.name}: paper_id {rdoc['paper_id']!r} != {pdir.name!r}"
                    )
                rlogin = rdoc["provenance"]["contributor"].strip().lower()
                if rlogin != stem:
                    errors.append(
                        f"reproductions/{rpath.name}: provenance.contributor {rlogin!r} != filename {stem!r}"
                    )
                if rlogin == orig_login:
                    errors.append(
                        f"reproductions/{rpath.name}: self-reproduction by {rlogin!r} is forbidden"
                    )
                ruid = rdoc["provenance"]["contributor_id"]
                if int(orig_uid) == int(ruid):
                    errors.append(
                        f"reproductions/{rpath.name}: self-reproduction by contributor_id {ruid} is forbidden"
                    )
                if int(ruid) in seen_uids:
                    errors.append(
                        f"reproductions/{rpath.name}: duplicate contributor_id {ruid}"
                    )
                seen_uids.add(int(ruid))
                receipt_table_ids: set[str] = set()
                for rtbl in rdoc["tables"]:
                    if rtbl["table_id"] not in seen_table_ids:
                        errors.append(
                            f"reproductions/{rpath.name}: unknown table_id {rtbl['table_id']!r}"
                        )
                    if rtbl["table_id"] in receipt_table_ids:
                        errors.append(
                            f"reproductions/{rpath.name}: table_id {rtbl['table_id']!r} listed more than once"
                        )
                    receipt_table_ids.add(rtbl["table_id"])
                reproduction_docs.append(rdoc)

    verification_status = compute_verification_status(data_doc, reproduction_docs)
    not_checked = False
    reason: str | None = None
    sources_checked = False
    source_checks: list[dict[str, str]] = []
    if verify_sources and not errors:
        src_res = verify_data_sources(data_doc, source_fetcher=source_fetcher)
        if src_res["not_checked"]:
            not_checked = True
            reason = src_res["reason"]
        else:
            sources_checked = True
            source_checks = src_res.get("table_results", [])
            errors.extend(src_res["errors"])

    return {
        "passed": (not errors) and (not not_checked),
        "not_checked": not_checked,
        "reason": reason,
        "sources_checked": sources_checked,
        "source_checks": source_checks,
        "errors": errors,
        "warnings": warnings,
        "orphaned_claims": orphaned_claims,
        "verification_status": verification_status,
    }


def _validate_reproduction_target(pdir: Path, login_lower: str) -> Path:
    """Validate reproductions/ dir, symlink safety, case collisions, and MAX_REPRODUCTION_FILES cap."""
    repro_dir = pdir / "reproductions"
    if repro_dir.is_symlink() or (repro_dir.exists() and not repro_dir.is_dir()):
        raise DataTableError("reproductions must be a regular directory")
    out_path = repro_dir / f"{login_lower}.yaml"
    if out_path.is_symlink():
        raise DataTableError(f"reproductions/{out_path.name} is a symlink; refused")
    if repro_dir.is_dir():
        entries = sorted(repro_dir.iterdir())
        if out_path.exists() and not out_path.is_file():
            raise DataTableError(f"reproductions/{out_path.name} is not a regular file; refused")
        yaml_entries = [p for p in entries if p.is_file() and not p.is_symlink() and p.name.endswith(".yaml")]
        if any(p.name.lower() == out_path.name and p != out_path for p in yaml_entries):
            raise DataTableError(f"reproductions/ already contains a case-colliding receipt for {login_lower!r}")
        if not out_path.exists() and len(yaml_entries) >= MAX_REPRODUCTION_FILES:
            raise DataTableError(
                f"reproductions/ already has {len(yaml_entries)} files, reaching cap of {MAX_REPRODUCTION_FILES}"
            )
    return out_path


def reproduce_data_entry(
    paper_dir: str | Path,
    *,
    contributor: str,
    contributor_id: int,
    agent: str = "a4b-cli",
    model: str = "unknown",
    table_files: dict[str, str | Path] | None = None,
    fetch_remote: bool = False,
    feature_map: dict[str, str] | Callable[[str], tuple[str, str] | None] | None = None,
    repo_root: Path | None = None,
    write_receipt: bool = True,
    reproduced_at: str | None = None,
) -> tuple[dict[str, Any], Path | None]:
    """Re-run declarative ingest for every table in `paper_dir/data.yaml` and write a reproduction receipt."""
    pdir = Path(paper_dir)
    login_lower = contributor.strip().lower()
    if not _LOGIN_LOWER_RE.fullmatch(login_lower):
        raise DataTableError(f"Invalid GitHub login: {contributor!r}")
    if isinstance(contributor_id, bool) or not isinstance(contributor_id, int) or contributor_id < 1:
        raise DataTableError(f"contributor_id must be a positive integer GitHub user ID, got {contributor_id!r}")

    data_path = pdir / "data.yaml"
    try:
        raw_data_text = _read_regular_file_bounded(data_path, MAX_DATA_YAML_BYTES, "data.yaml").decode("utf-8")
        raw_id_errs = _check_raw_contributor_ids(raw_data_text, "data.yaml")
        if raw_id_errs:
            raise DataTableError(raw_id_errs[0])
        data_doc = _safe_load_no_aliases(raw_data_text)
    except (UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
        raise DataTableError(f"Failed to parse data.yaml: {exc}") from exc
    orig_login = str(data_doc["provenance"]["contributor"]).strip().lower()
    if login_lower == orig_login:
        raise DataTableError(f"Contributor {login_lower!r} cannot reproduce their own data.yaml")
    orig_uid = data_doc["provenance"].get("contributor_id")
    if orig_uid is None or isinstance(orig_uid, bool) or not isinstance(orig_uid, int) or orig_uid < 1:
        raise DataTableError("data.yaml provenance.contributor_id is missing or invalid")
    if int(orig_uid) == int(contributor_id):
        raise DataTableError(f"Contributor ID {contributor_id} cannot reproduce their own data.yaml")

    if write_receipt:
        _validate_reproduction_target(pdir, login_lower)

    files_map = {k: Path(v) for k, v in (table_files or {}).items()}
    receipt_tables: list[dict[str, Any]] = []

    for tbl in data_doc["tables"]:
        tid = tbl["table_id"]
        exp_in = tbl["input"]["sha256"]
        exp_out = tbl["output_fingerprint"]["sha256"]
        exp_ce = tbl["output_fingerprint"]["claim_evidence_sha256"]
        exp_tu = tbl["output_fingerprint"]["top_unclaimed_sha256"]

        local_path = files_map.get(tid)
        tmp_bytes_path: Path | None = None
        if local_path is None:
            if not fetch_remote:
                receipt_tables.append({
                    "table_id": tid,
                    "upstream_status": "upstream_file_unavailable",
                    "status": "upstream_file_unavailable",
                    "fetch_error": "no local table file provided and fetch_remote=False",
                    "input_sha256": None,
                    "output_sha256": None,
                    "claim_evidence_sha256": None,
                    "top_unclaimed_sha256": None,
                })
                continue
            try:
                src = tbl["source"]
                if src["kind"] == "pmc_supplement" and src.get("archive_member") is None:
                    fetched = read_supplement_member(
                        fetch_epmc_supplement_zip(data_doc["paper_id"]), src["supplement_filename"]
                    )
                else:
                    fetched = fetch_allowlisted_source(
                        src["source_uri"],
                        src["kind"],
                        src.get("repository"),
                        paper_id=data_doc.get("paper_id"), accession=src.get("accession"),
                    )
            except GitHubAuthError:
                raise
            except (urllib.error.URLError, OSError, DataTableError) as exc:
                receipt_tables.append({
                    "table_id": tid,
                    "upstream_status": "upstream_file_unavailable",
                    "status": "upstream_file_unavailable",
                    "fetch_error": f"{type(exc).__name__}: {exc}"[:512],
                    "input_sha256": None,
                    "output_sha256": None,
                    "claim_evidence_sha256": None,
                    "top_unclaimed_sha256": None,
                })
                continue
            src_path = Path(src.get("supplement_filename") or urlparse(src["source_uri"]).path)
            if src_path.name.lower().endswith(".gz") and len(src_path.suffixes) >= 2:
                suffix = "".join(src_path.suffixes[-2:])
            else:
                suffix = src_path.suffix or ".tsv"
            tf = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
            tf.write(fetched)
            tf.close()
            local_path = Path(tf.name)
            tmp_bytes_path = local_path

        try:
            raw_bytes = read_regular_file(local_path)
            got_in = _sha256_bytes(raw_bytes)
            if got_in != exp_in:
                receipt_tables.append({
                    "table_id": tid,
                    "upstream_status": "upstream_file_changed",
                    "status": "upstream_file_changed",
                    "input_sha256": got_in,
                    "output_sha256": None,
                    "claim_evidence_sha256": None,
                    "top_unclaimed_sha256": None,
                })
                continue

            recomputed = ingest_table(
                tbl,
                local_path,
                claim_evidence=tbl["claim_evidence"],
                feature_map=feature_map,
                repo_root=repo_root,
            )
            got_out = recomputed["output_fingerprint"]["sha256"]
            got_ce = recomputed["output_fingerprint"]["claim_evidence_sha256"]
            got_tu = recomputed["output_fingerprint"]["top_unclaimed_sha256"]
            matched = (got_out == exp_out and got_ce == exp_ce and got_tu == exp_tu)
            receipt_tables.append({
                "table_id": tid,
                "upstream_status": "matched",
                "status": "match" if matched else "mismatch",
                "holder_proof": holder_proof(raw_bytes, contributor_id),
                "input_sha256": got_in,
                "output_sha256": got_out,
                "claim_evidence_sha256": got_ce,
                "top_unclaimed_sha256": got_tu,
            })
        finally:
            if tmp_bytes_path is not None and tmp_bytes_path.exists():
                tmp_bytes_path.unlink()

    ts = reproduced_at or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    provenance: dict[str, Any] = {
        "contributor": login_lower,
        "contributor_id": int(contributor_id),
        "agent": agent,
        "model": model,
        "reproduced_at": ts,
    }

    receipt: dict[str, Any] = {
        "data_schema_version": DATA_SCHEMA_VERSION,
        "paper_id": data_doc["paper_id"],
        "a4b_version": data_doc["a4b_version"],
        "registry_version": data_doc["registry_version"],
        "provenance": provenance,
        "tables": receipt_tables,
    }

    out_path: Path | None = None
    if write_receipt:
        out_path = _validate_reproduction_target(pdir, login_lower)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        serialized = yaml.safe_dump(receipt, sort_keys=False).encode("utf-8")
        if len(serialized) > MAX_REPRODUCTION_YAML_BYTES:
            raise DataTableError(
                f"Reproduction receipt is {len(serialized)} bytes, exceeding cap of {MAX_REPRODUCTION_YAML_BYTES}"
            )
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=out_path.parent,
                prefix=f".{login_lower}.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = Path(fh.name)
                fh.write(serialized)
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, out_path)
            tmp_path = None
        finally:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    return receipt, out_path


def epmc_supplement_uri(pmcid: str) -> str:
    return f"{EPMC_REST_BASE}/{pmcid}/supplementaryFiles"


PMC_MIRROR_BASE = "https://pmc-oa-opendata.s3.amazonaws.com"


def source_uri_is_gate_citable(source_uri: str, pmcid: str, supplement_filename: str | None) -> bool:
    if source_uri == epmc_supplement_uri(pmcid):
        return True
    if not supplement_filename:
        return False
    mirror = re.escape(f"{PMC_MIRROR_BASE}/{pmcid}.") + "[1-9][0-9]*/" + re.escape(supplement_filename)
    return re.fullmatch(mirror, source_uri, re.ASCII) is not None


class _DeadlineRawSocket(io.RawIOBase):
    """Raw socket reader that enforces a total monotonic wall-clock deadline across every recv call."""

    def __init__(self, sock: Any, deadline: float) -> None:
        self._sock = sock
        self._raw = sock.makefile("rb", buffering=0)
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, b: bytearray | memoryview) -> int:  # type: ignore[override]
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("HTTP response exceeded total deadline")
        self._sock.settimeout(remaining)
        return int(self._raw.readinto(b))

    def close(self) -> None:
        try:
            self._raw.close()
        finally:
            super().close()


class _DeadlineSocketProxy:
    """Proxy passed to ``http.client.HTTPResponse`` so ``makefile('rb')`` returns a deadline-bound reader."""

    def __init__(self, sock: Any, deadline: float) -> None:
        self._sock = sock
        self._deadline = deadline

    def makefile(self, mode: str = "rb") -> io.BufferedReader:
        return io.BufferedReader(_DeadlineRawSocket(self._sock, self._deadline))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sock, name)


def _make_deadline_handlers(deadline: float) -> tuple[urllib.request.HTTPHandler, urllib.request.HTTPSHandler]:
    """Build urllib HTTP/HTTPS handlers enforcing ``deadline`` across connect, headers, and body."""

    class _DeadlineHTTPResponse(http.client.HTTPResponse):
        def __init__(self, sock: Any, *args: Any, **kwargs: Any) -> None:
            super().__init__(_DeadlineSocketProxy(sock, deadline), *args, **kwargs)  # type: ignore[arg-type]

    class _DeadlineHTTPConnection(http.client.HTTPConnection):
        response_class = _DeadlineHTTPResponse

        def connect(self) -> None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("HTTP connect exceeded total deadline")
            self.timeout = remaining
            super().connect()

    class _DeadlineHTTPSConnection(http.client.HTTPSConnection):
        response_class = _DeadlineHTTPResponse

        def connect(self) -> None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("HTTPS connect exceeded total deadline")
            self.timeout = remaining
            super().connect()

    class _DeadlineHTTPHandler(urllib.request.HTTPHandler):
        handler_order = 400

        def do_open(self, http_class: Any, req: urllib.request.Request, **http_conn_args: Any) -> Any:
            return super().do_open(_DeadlineHTTPConnection, req, **http_conn_args)

    class _DeadlineHTTPSHandler(urllib.request.HTTPSHandler):
        handler_order = 400

        def do_open(self, http_class: Any, req: urllib.request.Request, **http_conn_args: Any) -> Any:
            return super().do_open(_DeadlineHTTPSConnection, req, **http_conn_args)

    return _DeadlineHTTPHandler(), _DeadlineHTTPSHandler()


def fetch_epmc_supplement_zip(
    pmcid: str,
    *,
    timeout: float = SUPPLEMENT_TIMEOUT_S,
    max_bytes: int = MAX_SUPPLEMENT_ZIP_BYTES,
) -> bytes:
    """Fetch the Europe PMC supplementary-files package for `pmcid`: fixed host, no redirects, byte cap.

    Each attempt has its own deadline. A timeout or connection error is retried once; an HTTP error status is not."""
    if not isinstance(pmcid, str) or not re.fullmatch(r"PMC[0-9]{1,12}", pmcid):
        raise DataTableError(f"Invalid PMCID for supplement fetch: {pmcid!r}")
    req = urllib.request.Request(epmc_supplement_uri(pmcid), headers={"User-Agent": USER_AGENT})
    for attempt in (1, 2):
        deadline = time.monotonic() + timeout
        attempt_opener = urllib.request.build_opener(_NoRedirect(), *_make_deadline_handlers(deadline))
        try:
            with epmc_request_slot():
                with attempt_opener.open(req, timeout=timeout) as resp:
                    return _stream_read_bounded(
                        resp, max_bytes, f"Europe PMC supplement package for {pmcid}", deadline=deadline
                    )
        except urllib.error.HTTPError as exc:
            raise _classify_epmc_http_error(exc, pmcid, "supplementaryFiles") from exc
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            if attempt == 2:
                raise SourceVerificationUnavailable(
                    f"Europe PMC unreachable for {pmcid}: {type(exc).__name__}: {exc}"
                ) from exc


def _is_plain_filename(name: Any) -> bool:
    return (
        isinstance(name, str)
        and 0 < len(name) <= 255
        and "/" not in name
        and "\\" not in name
        and name not in (".", "..")
        and not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name)
    )


def read_supplement_member(zip_bytes: bytes, name: str) -> bytes:
    """Return the bytes of the single member named exactly `name`, refusing zip bombs and hostile member names."""
    if not _is_plain_filename(name):
        raise DataTableError(f"supplement_filename {name!r} must be a plain filename")
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise HostileInputError(f"Corrupt supplement package: {exc}") from exc
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_SUPPLEMENT_MEMBERS:
            raise HostileInputError(
                f"Supplement package has {len(infos)} members, exceeding cap of {MAX_SUPPLEMENT_MEMBERS}"
            )
        if sum(i.file_size for i in infos) > MAX_SUPPLEMENT_TOTAL_BYTES:
            raise HostileInputError(
                f"Supplement package declares more than {MAX_SUPPLEMENT_TOTAL_BYTES} uncompressed bytes"
            )
        for info in infos:
            _check_zip_member_name(info.filename)
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise HostileInputError(f"Supplement package contains symlink member: {info.filename!r}")
        matches = [i for i in infos if i.filename == name]
        if len(matches) != 1 or matches[0].is_dir():
            raise DataTableError(f"Supplement package has {len(matches)} file members named {name!r}")
        info = matches[0]
        if info.file_size > MAX_SUPPLEMENT_MEMBER_BYTES:
            raise HostileInputError(f"Supplement member {name!r} exceeds cap of {MAX_SUPPLEMENT_MEMBER_BYTES} bytes")
        try:
            with zf.open(info, "r") as fp:
                return _stream_read_bounded(fp, MAX_SUPPLEMENT_MEMBER_BYTES, f"Supplement member {name!r}")
        except (RuntimeError, NotImplementedError, zipfile.BadZipFile) as exc:
            raise HostileInputError(f"Supplement member {name!r} cannot be read: {exc}") from exc


def _close_or_both_none(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return math.isclose(a, b, rel_tol=RECOMPUTE_REL_TOL, abs_tol=0.0)


def _claim_row_problems(tid: str, claim_rows: list[dict[str, Any]], emitted: list[dict[str, Any]]) -> list[str]:
    by_key = {(r["feature_id"], r["source_row_index"]): r for r in emitted}
    problems: list[str] = []
    for ce in claim_rows:
        where = f"table {tid} claim_evidence {ce['claim_id']} row {ce['source_row_index']}"
        row = by_key.get((ce["feature_id"], ce["source_row_index"]))
        if row is None:
            problems.append(f"{where}: feature {ce['feature_id']} is not in the authors' table at that row")
            continue
        if ce["feature_label"] != row["feature_label"] or ce["effect_metric"] != row["effect_metric"]:
            problems.append(f"{where}: feature label or effect metric differs from the authors' table")
        for key in ("effect_value", "se", "p_value", "p_adjust", "z_score", "stat_value"):
            if not _close_or_both_none(ce.get(key), row.get(key)):
                problems.append(f"{where}: {key} {ce.get(key)!r} differs from the authors' table value {row.get(key)!r}")
        if ce.get("stat_metric") is not None and ce.get("stat_metric") != row.get("stat_metric"):
            problems.append(
                f"{where}: stat_metric {ce.get('stat_metric')!r} differs from the authors' table {row.get('stat_metric')!r}"
            )
    return problems


def recompute_data_dir(
    paper_dir: str | Path,
    holder_id: int,
    *,
    fetcher: Callable[[str], bytes] | None = None,
    feature_map: dict[str, str] | Callable[[str], tuple[str, str] | None] | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Recompute every table of `paper_dir/data.yaml` from the Europe PMC copy of the authors' file.

    Returns {"status": "ok" | "fail" | "flag" | "not_checked", "reasons": [...], "paper_id", "tables": [...]}.
    Each table entry carries the recomputed hashes and the holder proof for `holder_id`."""
    out: dict[str, Any] = {"status": "fail", "reasons": [], "paper_id": None, "tables": []}

    def _end(status: str, *reasons: str) -> dict[str, Any]:
        out["status"] = status
        out["reasons"] = list(reasons)
        return out

    try:
        raw = _read_regular_file_bounded(Path(paper_dir) / "data.yaml", MAX_DATA_YAML_BYTES, "data.yaml")
        doc = _safe_load_no_aliases(raw.decode("utf-8"))
    except (ValueError, OSError, yaml.YAMLError, RecursionError) as exc:
        return _end("fail", f"data.yaml cannot be read: {type(exc).__name__}")
    schema_errs = _validate_json_schema(doc, _load_data_schema("data.schema.json", repo_root=repo_root))
    if schema_errs:
        return _end("fail", f"data.yaml does not match the schema: {schema_errs[0]}")
    out["paper_id"] = doc["paper_id"]

    unsupported = [
        t["table_id"] for t in doc["tables"]
        if t["source"]["kind"] != "pmc_supplement" or t["source"].get("archive_member") is not None
    ]
    if unsupported:
        return _end(
            "flag",
            "recompute_data_dir only supports plain Europe PMC supplementary files "
            f"(not repositories or archive members): {', '.join(unsupported)}",
        )

    wrong_uri = [
        t["table_id"] for t in doc["tables"]
        if not source_uri_is_gate_citable(t["source"]["source_uri"], doc["paper_id"], t["source"].get("supplement_filename"))
    ]
    if wrong_uri:
        return _end(
            "fail",
            f"source_uri must be {epmc_supplement_uri(doc['paper_id'])} or "
            f"{PMC_MIRROR_BASE}/{doc['paper_id']}.<version>/<supplement_filename> "
            f"for every recomputed table: {', '.join(wrong_uri)}",
        )

    fetch = fetcher or fetch_epmc_supplement_zip
    try:
        package = fetch(doc["paper_id"])
    except SourceVerificationUnavailable:
        return _end("not_checked", "Europe PMC supplementary files could not be fetched (network, HTTP 429/5xx or redirect)")
    except (DataTableError, urllib.error.URLError, OSError) as exc:
        return _end("fail", f"Europe PMC supplementary files were refused: {type(exc).__name__}")

    registry_indexes: dict[str, dict[str, tuple[str, str]]] = {}

    def _feature_map_for(taxon: str) -> Any:
        if feature_map is not None:
            return feature_map
        if taxon not in registry_indexes:
            registry_indexes[taxon] = _build_registry_feature_index(taxon, repo_root=repo_root)
        index = registry_indexes[taxon]
        return lambda symbol: index.get(symbol.lower())

    problems: list[str] = []
    with tempfile.TemporaryDirectory(prefix="a4b_recompute_") as td:
        for tbl in doc["tables"]:
            tid = tbl["table_id"]
            name = tbl["source"]["supplement_filename"]
            try:
                member = read_supplement_member(package, name)
            except DataTableError as exc:
                problems.append(f"table {tid}: {exc}")
                continue
            file_sha = _sha256_bytes(member)
            if file_sha != tbl["input"]["sha256"] or len(member) != tbl["input"]["bytes"]:
                problems.append(f"table {tid}: the authors' file does not match the declared input hash")
                continue
            path = Path(td) / name
            path.write_bytes(member)
            emitted: list[dict[str, Any]] = []
            try:
                rec = ingest_table(
                    tbl, path, claim_evidence=tbl["claim_evidence"],
                    feature_map=_feature_map_for(tbl["taxon"]), repo_root=repo_root, emitted_out=emitted,
                )
            except DataTableError as exc:
                problems.append(f"table {tid}: recomputation failed: {str(exc)[:200]}")
                continue
            path.unlink()
            for section in ("input", "output_fingerprint", "exclusions_summary"):
                if rec[section] != tbl[section]:
                    problems.append(f"table {tid}: recomputed {section} differs from the declared one")
            problems.extend(_claim_row_problems(tid, tbl["claim_evidence"], emitted))
            fp = rec["output_fingerprint"]
            out["tables"].append({
                "table_id": tid,
                "input_sha256": rec["input"]["sha256"],
                "output_sha256": fp["sha256"],
                "claim_evidence_sha256": fp["claim_evidence_sha256"],
                "top_unclaimed_sha256": fp["top_unclaimed_sha256"],
                "holder_proof": holder_proof(member, holder_id),
            })
    if problems:
        return _end("fail", *problems[:20])
    return _end("ok")


def stage1_tables_and_observations_for_dirs(
    paper_dirs: list[Path] | tuple[Path, ...] | set[Path],
    *,
    repo_root: Path | None = None,
    excluded_out: list[dict[str, str]] | None = None,
    claim_statuses: Mapping[str, str] | None = None,
    strict: bool = False,
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    dict[tuple[str, str], list[dict[str, Any]]],
    list[dict[str, str]],
]:
    """Collect validated Stage-1 `data.yaml` tables, normalized rows, and claim evidence.

    Refuses symlinks, malformed `data.yaml`, schema mismatches, or missing schemas cleanly: when `strict=True`,
    raises `DataTableError` on any invalid entry instead of skipping it.
    """
    table_rows: list[dict[str, Any]] = []
    obs_rows: list[dict[str, Any]] = []
    evidence: dict[tuple[str, str], list[dict[str, Any]]] = {}
    excluded: list[dict[str, str]] = []

    for raw_dir in sorted({Path(d) for d in paper_dirs}, key=lambda p: str(p)):
        if raw_dir.is_symlink():
            reason = f"paper folder {raw_dir} is a symlink (refused)"
            if strict:
                raise DataTableError(reason)
            excluded.append({"paper_id": raw_dir.name, "folder": str(raw_dir), "reason": reason})
            continue
        data_path = raw_dir / "data.yaml"
        if not data_path.exists() and not data_path.is_symlink():
            continue
        verdict = check_data_entry(raw_dir, repo_root=repo_root)
        if not verdict["passed"]:
            reason = "; ".join(verdict["errors"])
            if strict:
                raise DataTableError(f"{raw_dir}: {reason}")
            excluded.append({"paper_id": raw_dir.name, "folder": str(raw_dir), "reason": reason})
            continue
        raw_bytes = _read_regular_file_bounded(data_path, MAX_DATA_YAML_BYTES, "data.yaml")
        data_doc = _safe_load_no_aliases(raw_bytes.decode("utf-8"))
        paper_id = str(data_doc["paper_id"])
        statuses = verdict.get("verification_status") or {}
        for tbl in data_doc.get("tables") or ():
            tid = str(tbl["table_id"])
            stage = str(tbl.get("stage") or "author_table_only")
            tstatus = str((statuses.get(tid) or {}).get("status") or "not_yet_reproduced")
            cols = tbl.get("columns") or {}
            src = tbl.get("source") or {}
            fp = tbl.get("output_fingerprint") or {}
            is_signed = _table_is_signed_summary(cols)
            ce_list = list(tbl.get("claim_evidence") or ())
            tu_list = list(tbl.get("top_unclaimed") or ())
            table_rows.append({
                "paper_id": paper_id,
                "table_id": tid,
                "stage": stage,
                "evidence_tier": "author_summary",
                "context_id": tbl.get("context_id"),
                "experiment_id": tbl.get("experiment_id"),
                "taxon": tbl.get("taxon"),
                "feature_namespace": tbl.get("feature_namespace"),
                "source_kind": src.get("kind"),
                "source_uri": src.get("source_uri"),
                "verification_status": tstatus,
                "effect_metric": cols.get("effect_metric"),
                "has_effect_value": int(bool(cols.get("effect_value"))),
                "has_z_score": int(bool(cols.get("z_score"))),
                "has_stat_value": int(bool(cols.get("stat_value"))),
                "has_p_value": int(bool(cols.get("p_value"))),
                "has_p_adjust": int(bool(cols.get("p_adjust"))),
                "is_signed_summary": int(is_signed),
                "columns_json": json.dumps(cols, sort_keys=True),
                "emitted_rows": int(fp.get("emitted_rows") or 0),
                "mapped_feature_rows": int(fp.get("mapped_feature_rows") or 0),
                "mapping_rate": float(fp.get("mapping_rate") or 0.0),
                "output_sha256": fp.get("sha256"),
                "n_claim_evidence": len(ce_list),
                "n_top_unclaimed": len(tu_list),
            })
            for ce in ce_list:
                raw_cid = str(ce["claim_id"])
                cid = qualified_id(paper_id, raw_cid)
                claim_vstat = (
                    claim_statuses.get(cid, claim_statuses.get(raw_cid))
                    if claim_statuses is not None
                    else None
                )
                effective_vstat = "disputed" if claim_vstat == "disputed" else tstatus
                stat_metric_val = ce.get("stat_metric") if ce.get("stat_metric") is not None else cols.get("stat_metric")
                if stat_metric_val is None and ce.get("z_score") is not None:
                    stat_metric_val = "z_score"
                rec: dict[str, Any] = {
                    "source": "stage1_data_table",
                    "stage": stage,
                    "evidence_tier": "author_summary",
                    "paper_id": paper_id,
                    "claim_id": cid,
                    "raw_claim_id": raw_cid,
                    "table_id": tid,
                    "context_id": tbl.get("context_id"),
                    "experiment_id": tbl.get("experiment_id"),
                    "taxon": tbl.get("taxon"),
                    "feature_id": ce.get("feature_id"),
                    "feature_label": ce.get("feature_label"),
                    "stage1_verification_status": tstatus,
                    "verification_status": effective_vstat,
                    "direction_agreement": str(ce["direction_agreement"]),
                    "link_type": ce.get("link_type"),
                    "variable_match": ce.get("variable_match"),
                    "context_match": ce.get("context_match"),
                    "modality_match": ce.get("modality_match"),
                    "effect_metric": ce.get("effect_metric"),
                    "effect_value": ce.get("effect_value"),
                    "se": ce.get("se"),
                    "p_value": ce.get("p_value"),
                    "p_adjust": ce.get("p_adjust"),
                    "z_score": ce.get("z_score"),
                    "stat_value": ce.get("stat_value"),
                    "stat_metric": stat_metric_val,
                    "is_signed_summary": is_signed,
                    "source_row_index": ce.get("source_row_index"),
                }
                if claim_vstat is not None:
                    rec["claim_verification_status"] = claim_vstat
                evidence.setdefault((paper_id, cid), []).append(rec)
                obs_rows.append({
                    "paper_id": paper_id,
                    "table_id": tid,
                    "stage": stage,
                    "evidence_tier": "author_summary",
                    "row_kind": "claim_evidence",
                    "claim_id": cid,
                    "rank": None,
                    "feature_id": ce.get("feature_id"),
                    "feature_label": ce.get("feature_label"),
                    "context_id": tbl.get("context_id"),
                    "experiment_id": tbl.get("experiment_id"),
                    "taxon": tbl.get("taxon"),
                    "effect_metric": ce.get("effect_metric"),
                    "effect_value": ce.get("effect_value"),
                    "se": ce.get("se"),
                    "p_value": ce.get("p_value"),
                    "p_adjust": ce.get("p_adjust"),
                    "z_score": ce.get("z_score"),
                    "stat_value": ce.get("stat_value"),
                    "stat_metric": stat_metric_val,
                    "is_signed_summary": int(is_signed),
                    "direction_agreement": str(ce["direction_agreement"]),
                    "link_type": ce.get("link_type"),
                    "variable_match": ce.get("variable_match"),
                    "context_match": ce.get("context_match"),
                    "modality_match": ce.get("modality_match"),
                    "source_row_index": ce.get("source_row_index"),
                    "stage1_verification_status": tstatus,
                    "verification_status": effective_vstat,
                })
            for tu in tu_list:
                stat_metric_val = tu.get("stat_metric") if tu.get("stat_metric") is not None else cols.get("stat_metric")
                if stat_metric_val is None and tu.get("z_score") is not None:
                    stat_metric_val = "z_score"
                obs_rows.append({
                    "paper_id": paper_id,
                    "table_id": tid,
                    "stage": stage,
                    "evidence_tier": "author_summary",
                    "row_kind": "top_unclaimed",
                    "claim_id": None,
                    "rank": tu.get("rank"),
                    "feature_id": tu.get("feature_id"),
                    "feature_label": tu.get("feature_label"),
                    "context_id": tbl.get("context_id"),
                    "experiment_id": tbl.get("experiment_id"),
                    "taxon": tbl.get("taxon"),
                    "effect_metric": tu.get("effect_metric"),
                    "effect_value": tu.get("effect_value"),
                    "se": tu.get("se"),
                    "p_value": tu.get("p_value"),
                    "p_adjust": tu.get("p_adjust"),
                    "z_score": tu.get("z_score"),
                    "stat_value": tu.get("stat_value"),
                    "stat_metric": stat_metric_val,
                    "is_signed_summary": int(is_signed),
                    "direction_agreement": None,
                    "link_type": None,
                    "variable_match": None,
                    "context_match": None,
                    "modality_match": None,
                    "source_row_index": tu.get("source_row_index"),
                    "stage1_verification_status": tstatus,
                    "verification_status": tstatus,
                })

    if excluded_out is not None:
        excluded_out.extend(excluded)
    return table_rows, obs_rows, evidence, excluded


def stage1_claim_evidence_for_dirs(
    paper_dirs: list[Path] | tuple[Path, ...] | set[Path],
    *,
    repo_root: Path | None = None,
    excluded_out: list[dict[str, str]] | None = None,
    claim_statuses: Mapping[str, str] | None = None,
    strict: bool = False,
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Collect validated Stage-1 `data.yaml` claim_evidence rows keyed by `(paper_id, qualified_claim_id)`.

    Only folders whose `data.yaml` passes `check_data_entry` are read; invalid entries are excluded (and
    recorded in `excluded_out` when given) unless `strict=True`, which raises `DataTableError`.
    """
    _, _, evidence, _ = stage1_tables_and_observations_for_dirs(
        paper_dirs,
        repo_root=repo_root,
        excluded_out=excluded_out,
        claim_statuses=claim_statuses,
        strict=strict,
    )
    return evidence
