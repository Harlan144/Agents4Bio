"""Dataset inspection and Stage-1/Stage-2 execution subcommands."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys

from a4b._cli._common import CommandSpec
from a4b._common import assert_no_symlink_components, import_datasets_module, read_regular_file
from a4b.ast_guard import lint_adapter_ast


def _add_peek_file(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_pk = sub.add_parser("peek-file", help="Inspect a staged local file's headers, SHA256, and 10-row sample preview")
    p_pk.add_argument("filepath")
    return p_pk


def _run_peek_file(args: argparse.Namespace) -> int:
    sdk = import_datasets_module("a4b.sdk", "a4b peek-file")
    print(json.dumps(sdk.peek_local_file(args.filepath), indent=2))
    return 0


def _add_lint_ast(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_ast = sub.add_parser("lint-ast", help="Run Stage-1 Python AST hygiene guard on parse.py")
    p_ast.add_argument("parse_py")
    return p_ast


def _run_lint_ast(args: argparse.Namespace) -> int:
    errs = lint_adapter_ast(Path(args.parse_py))
    if errs:
        print(json.dumps({"passed": False, "errors": errs}, indent=2))
        return 1
    print(json.dumps({"passed": True, "errors": []}, indent=2))
    return 0


def _add_check_dataset(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_cd = sub.add_parser(
        "check-dataset",
        help="Validate dataset schemas, AST, and SHA256 (static by default; pass --i-wrote-this-adapter or --inside-container to execute parse.py)",
    )
    p_cd.add_argument("dataset_dir")
    p_cd.add_argument("--input-dir", default=None)
    p_cd.add_argument("--static-only", action="store_true", help="Run only static schema, AST, and SHA256 checks (default)")
    p_cd.add_argument("--i-wrote-this-adapter", action="store_true", help="Execute your own local parse.py outside a container")
    p_cd.add_argument("--inside-container", action="store_true", help="Set by isolated Apptainer/Docker worker")
    p_cd.add_argument("--timeout-seconds", type=float, default=None, help="Wall-clock timeout in seconds for adapter execution")
    p_cd.add_argument("--max-memory-gb", type=float, default=None, help="Virtual memory cap in GB (RLIMIT_AS) for adapter execution")
    p_cd.add_argument("--out-dir", default=None, help="Optional directory to write unmapped_features.csv when unresolved features exist")
    return p_cd


def _run_check_dataset(args: argparse.Namespace) -> int:
    checker = import_datasets_module("a4b.checker", "a4b check-dataset")
    exec_ok = (args.i_wrote_this_adapter or args.inside_container) and not args.static_only
    try:
        res, _ = checker.check_dataset_dir(
            args.dataset_dir,
            input_dir=args.input_dir,
            execute_untrusted=exec_ok,
            static_only=args.static_only,
            timeout_seconds=args.timeout_seconds,
            max_memory_gb=args.max_memory_gb,
            out_dir=args.out_dir,
            extract_route_c=exec_ok,
        )
    except checker.AdapterConfigError as exc:
        print(f"check-dataset failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(res.__dict__, indent=2))
    return 0 if res.passed else 1


def _add_parse_dataset(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_pd = sub.add_parser(
        "parse-dataset",
        help="Step 1 (untrusted): run parse.py and write samples/matrix Parquet plus tables_record.json",
    )
    p_pd.add_argument("dataset_dir")
    p_pd.add_argument("--input-dir", default=None)
    p_pd.add_argument("--tables-dir", required=True)
    p_pd.add_argument("--i-wrote-this-adapter", action="store_true", help="Execute your own local parse.py outside a container")
    p_pd.add_argument("--inside-container", action="store_true", help="Set by isolated Apptainer/Docker worker")
    p_pd.add_argument("--timeout-seconds", type=float, default=None, help="Wall-clock timeout in seconds for adapter execution")
    p_pd.add_argument("--max-memory-gb", type=float, default=None, help="Virtual memory cap in GB (RLIMIT_AS) for adapter execution")
    return p_pd


def _run_parse_dataset(args: argparse.Namespace) -> int:
    checker = import_datasets_module("a4b.checker", "a4b parse-dataset")
    exec_ok = args.i_wrote_this_adapter or args.inside_container
    try:
        record = checker.parse_dataset_to_tables(
            args.dataset_dir,
            args.tables_dir,
            input_dir=args.input_dir,
            execute_untrusted=exec_ok,
            timeout_seconds=args.timeout_seconds,
            max_memory_gb=args.max_memory_gb,
        )
    except checker.AdapterConfigError as exc:
        print(f"parse-dataset failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(record, indent=2))
    return 0


def _add_model_dataset(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_md = sub.add_parser(
        "model-dataset",
        help="Step 2 (trusted): validate step-1 tables, run checks and m0/m1/m2 models; never imports parse.py",
    )
    p_md.add_argument("dataset_dir")
    p_md.add_argument("--tables-dir", required=True)
    p_md.add_argument("--out-dir", required=True)
    return p_md


def _run_model_dataset(args: argparse.Namespace) -> int:
    checker = import_datasets_module("a4b.checker", "a4b model-dataset")
    models = import_datasets_module("a4b.models", "a4b model-dataset")
    receipt = models.run_models_from_tables(
        args.dataset_dir, args.tables_dir, args.out_dir, checker.hash_tables(args.tables_dir)
    )
    print(json.dumps(receipt, indent=2))
    return 0


def _add_run_dataset(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_rd = sub.add_parser("run-dataset", help="Run step 1 then step 2: m0/m1/m2 house models and float32 Parquet vectors")
    p_rd.add_argument("dataset_dir")
    p_rd.add_argument("--input-dir", default=None)
    p_rd.add_argument("--out-dir", required=True)
    p_rd.add_argument("--i-wrote-this-adapter", action="store_true", help="Execute your own local parse.py outside a container")
    p_rd.add_argument("--inside-container", action="store_true", help="Set by isolated Apptainer/Docker worker")
    p_rd.add_argument("--timeout-seconds", type=float, default=None, help="Wall-clock timeout in seconds for adapter execution")
    p_rd.add_argument("--max-memory-gb", type=float, default=None, help="Virtual memory cap in GB (RLIMIT_AS) for adapter execution")
    return p_rd


def _run_run_dataset(args: argparse.Namespace) -> int:
    checker = import_datasets_module("a4b.checker", "a4b run-dataset")
    models = import_datasets_module("a4b.models", "a4b run-dataset")
    exec_ok = args.i_wrote_this_adapter or args.inside_container
    try:
        receipt = models.run_dataset_models(
            args.dataset_dir,
            out_dir=args.out_dir,
            input_dir=args.input_dir,
            execute_untrusted=exec_ok,
            timeout_seconds=args.timeout_seconds,
            max_memory_gb=args.max_memory_gb,
            inside_container=args.inside_container,
        )
    except checker.AdapterConfigError as exc:
        print(f"run-dataset failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(receipt, indent=2))
    return 0


def _add_fetch_dataset_member(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_fdm = sub.add_parser(
        "fetch-dataset-member",
        help="Fetch one member of a remote ZIP archive over bounded HTTP Range requests and verify SHA-256",
    )
    p_fdm.add_argument("--dataset-dir", default=None, help="Dataset folder containing manifest.yaml")
    p_fdm.add_argument("--input-dir", default=None, help="Local staging directory for downloaded files")
    p_fdm.add_argument("--local-name", default=None, help="Specific manifest source local_name to fetch")
    p_fdm.add_argument("--url", default=None, help="Direct HTTPS URL to a remote ZIP archive")
    p_fdm.add_argument("--member", default=None, help="Relative member path inside the remote ZIP archive")
    p_fdm.add_argument("--out", default=None, help="Output file path for --url/--member mode")
    p_fdm.add_argument("--sha256", default=None, help="Expected 64-hex lowercase SHA-256 of the extracted member")
    p_fdm.add_argument("--expected-bytes", type=int, default=None, help="Expected uncompressed byte size")
    p_fdm.add_argument(
        "--max-bytes",
        type=int,
        default=512 * 1024 * 1024,
        help="Hard cap on extracted member bytes (default: 512 MiB)",
    )
    p_fdm.add_argument("--timeout", type=float, default=30.0, help="HTTP request timeout in seconds")
    p_fdm.add_argument("--json", action="store_true", help="Print JSON output")
    return p_fdm


def _run_fetch_dataset_member(args: argparse.Namespace) -> int:
    from a4b import data_fetch

    has_manifest_flags = any(x is not None for x in (args.dataset_dir, args.input_dir, args.local_name))
    has_direct_flags = any(
        x is not None for x in (args.url, args.member, args.out, args.sha256, args.expected_bytes)
    )
    if has_manifest_flags and has_direct_flags:
        print(
            "fetch-dataset-member: --dataset-dir/--input-dir/--local-name cannot be combined with "
            "--url/--member/--out/--sha256/--expected-bytes",
            file=sys.stderr,
        )
        return 2
    if args.max_bytes <= 0 or args.max_bytes > data_fetch.MAX_REMOTE_ARCHIVE_MEMBER_BYTES:
        print(
            f"fetch-dataset-member: --max-bytes must be between 1 and {data_fetch.MAX_REMOTE_ARCHIVE_MEMBER_BYTES}",
            file=sys.stderr,
        )
        return 2

    try:
        if has_manifest_flags:
            if not (args.dataset_dir and args.input_dir):
                print("fetch-dataset-member: manifest mode requires --dataset-dir and --input-dir", file=sys.stderr)
                return 2
            rows = data_fetch.fetch_manifest_archive_members(
                args.dataset_dir,
                args.input_dir,
                local_name=args.local_name,
                max_member_bytes=args.max_bytes,
                timeout=args.timeout,
            )
            payload: dict[str, object] = {"results": rows}
        elif has_direct_flags:
            if not (args.url and args.member and args.out):
                print("fetch-dataset-member: direct mode requires --url, --member, and --out", file=sys.stderr)
                return 2
            _, res = data_fetch.fetch_remote_zip_member(
                args.url,
                args.member,
                dest_path=args.out,
                expected_sha256=args.sha256,
                expected_bytes=args.expected_bytes,
                max_member_bytes=args.max_bytes,
                timeout=args.timeout,
            )
            payload = res.to_dict()
        else:
            print(
                "fetch-dataset-member: pass either --dataset-dir + --input-dir or --url + --member + --out",
                file=sys.stderr,
            )
            return 2
    except (data_fetch.DataFetchError, OSError, ValueError) as exc:
        print(f"fetch-dataset-member failed: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(payload, indent=2))
    elif has_manifest_flags:
        for row in payload["results"]:  # type: ignore[attr-defined]
            print(f"{row['status']}: {row['local_name']} ({row['bytes']} bytes, sha256={row['sha256']}) -> {row['dest_path']}")
    else:
        print(
            f"fetched: {payload['member_name']} ({payload['bytes']} bytes, sha256={payload['sha256']}) -> {payload['dest_path']}"
        )
    return 0


def _add_route_c_fetch(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_rcf = sub.add_parser(
        "route-c-fetch",
        help="Fetch/extract a Route C pre-quantified dataset (recount3/ARCHS4/CELLxGENE) without running parse.py",
    )
    p_rcf.add_argument("dataset_dir")
    p_rcf.add_argument("--input-dir", default=None, help="Staging directory for cached/downloaded Route C resources")
    p_rcf.add_argument("--tables-dir", default=None, help="Optional Stage-1 tables output directory for model-dataset")
    p_rcf.add_argument("--out-dir", default=None, help="Optional output directory for exclusions.csv")
    p_rcf.add_argument("--resource-path", default=None, help="Optional local pre-quantified resource path override")
    p_rcf.add_argument("--max-bytes", type=int, default=2 * 1024 * 1024 * 1024, help="Max staged/resource byte cap")
    p_rcf.add_argument("--timeout", type=float, default=60.0, help="HTTP request timeout in seconds")
    p_rcf.add_argument("--json", action="store_true", help="Print JSON output")
    return p_rcf


def _run_route_c_fetch(args: argparse.Namespace) -> int:
    route_c = import_datasets_module("a4b.route_c", "a4b route-c-fetch")
    from a4b import data_fetch

    if args.max_bytes <= 0 or args.max_bytes > data_fetch.MAX_STAGED_FILE_BYTES:
        print(
            f"route-c-fetch: --max-bytes must be between 1 and {data_fetch.MAX_STAGED_FILE_BYTES}",
            file=sys.stderr,
        )
        return 2
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        print("route-c-fetch: --timeout must be a finite positive number", file=sys.stderr)
        return 2
    try:
        if args.tables_dir is not None:
            checker = import_datasets_module("a4b.checker", "a4b route-c-fetch")
            payload = checker.parse_dataset_to_tables(
                args.dataset_dir,
                args.tables_dir,
                input_dir=args.input_dir,
                resource_path=args.resource_path,
                max_bytes=args.max_bytes,
                timeout=args.timeout,
            )
            if args.out_dir is not None:
                excl_src = Path(args.tables_dir) / route_c.EXCLUSIONS_CSV_FILE
                if excl_src.is_file() and not excl_src.is_symlink():
                    out_dir = route_c._check_regular_target_dir(args.out_dir)
                    out_dir.mkdir(parents=True, exist_ok=True)
                    (out_dir / route_c.EXCLUSIONS_CSV_FILE).write_bytes(
                        read_regular_file(
                            excl_src,
                            max_bytes=route_c.MAX_EXCLUSIONS_CSV_BYTES,
                            label=route_c.EXCLUSIONS_CSV_FILE,
                        )
                    )
        else:
            _, _, payload = route_c.extract_route_c_dataset(
                args.dataset_dir,
                input_dir=args.input_dir,
                resource_path=args.resource_path,
                out_dir=args.out_dir,
                max_bytes=args.max_bytes,
                timeout=args.timeout,
            )
    except (route_c.RouteCError, data_fetch.DataFetchError, OSError, ValueError) as exc:
        print(f"route-c-fetch failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(payload, indent=2))
    return 0


def _add_check_route_c(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_crc = sub.add_parser(
        "check-route-c",
        help="Validate a Route C dataset manifest, provenance, exclusions, and extracted tables (never runs parse.py)",
    )
    p_crc.add_argument("dataset_dir")
    p_crc.add_argument("--input-dir", default=None)
    p_crc.add_argument("--resource-path", default=None)
    p_crc.add_argument("--static-only", action="store_true", help="Run only static schema, provenance, and SHA256 checks")
    p_crc.add_argument("--out-dir", default=None, help="Optional directory to write exclusions.csv and unmapped_features.csv")
    p_crc.add_argument("--json", action="store_true", help="Print JSON output")
    return p_crc


def _run_check_route_c(args: argparse.Namespace) -> int:
    import yaml

    checker = import_datasets_module("a4b.checker", "a4b check-route-c")
    from a4b import data_fetch

    raw_ddir = Path(args.dataset_dir)
    try:
        assert_no_symlink_components(raw_ddir)
        ddir = raw_ddir.resolve()
        mpath = ddir / "manifest.yaml"
        if not mpath.exists() or mpath.is_symlink():
            res = checker.CheckResult(False, ["Missing manifest.yaml"])
            print(json.dumps(res.__dict__, indent=2))
            return 1
        manifest_bytes = read_regular_file(
            mpath, max_bytes=data_fetch.MAX_COMMITTED_SAMPLE_SHEET_BYTES, label="manifest.yaml"
        )
        manifest = yaml.safe_load(manifest_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError) as exc:
        res = checker.CheckResult(False, [f"Invalid Route C dataset or manifest.yaml: {exc}"])
        print(json.dumps(res.__dict__, indent=2))
        return 1
    if not isinstance(manifest, dict) or "route_c" not in manifest:
        res = checker.CheckResult(False, ["Dataset manifest does not declare 'route_c'"])
        print(json.dumps(res.__dict__, indent=2))
        return 1
    res, _ = checker.check_dataset_dir(
        raw_ddir,
        input_dir=args.input_dir,
        execute_untrusted=False,
        static_only=args.static_only,
        out_dir=args.out_dir,
        resource_path=args.resource_path,
    )
    print(json.dumps(res.__dict__, indent=2))
    return 0 if res.passed else 1


COMMANDS: dict[str, CommandSpec] = {
    "peek-file": (_add_peek_file, _run_peek_file),
    "lint-ast": (_add_lint_ast, _run_lint_ast),
    "check-dataset": (_add_check_dataset, _run_check_dataset),
    "parse-dataset": (_add_parse_dataset, _run_parse_dataset),
    "model-dataset": (_add_model_dataset, _run_model_dataset),
    "run-dataset": (_add_run_dataset, _run_run_dataset),
    "fetch-dataset-member": (_add_fetch_dataset_member, _run_fetch_dataset_member),
    "route-c-fetch": (_add_route_c_fetch, _run_route_c_fetch),
    "check-route-c": (_add_check_route_c, _run_check_route_c),
}
