"""Paper text comes from NCBI's PMC mirror; Europe PMC is used only for a paper the mirror does not hold."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from a4b import paper_text  # noqa: E402
from a4b.paper_text import EPMC_SOURCE, PaperTextError  # noqa: E402

REAL_VERSIONS = paper_text._mirror_versions
PMCID = "PMC123"


@pytest.fixture(autouse=True)
def real_mirror_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(paper_text, "_mirror_versions", REAL_VERSIONS)
    monkeypatch.setattr(paper_text, "PAUSE_SECONDS", 0)
    monkeypatch.delenv(paper_text.CACHE_ENV, raising=False)


def article(marker: str, pmcid: str = PMCID) -> bytes:
    return (
        f'<article><front><article-meta><article-id pub-id-type="pmcid">{pmcid}</article-id>'
        f'<permissions><license xlink:href="https://creativecommons.org/licenses/by/4.0/" '
        f'xmlns:xlink="http://www.w3.org/1999/xlink"/></permissions></article-meta></front>'
        f"<body><sec><title>Results</title><p>{marker} words of the paper.</p></sec></body></article>"
    ).encode()


def listing(*prefixes: str) -> bytes:
    body = "".join(f"<CommonPrefixes><Prefix>{p}</Prefix></CommonPrefixes>" for p in prefixes)
    return (
        '<?xml version="1.0" encoding="UTF-8"?><ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        f"<Name>pmc-oa-opendata</Name><Prefix>{PMCID}.</Prefix><KeyCount>1</KeyCount><IsTruncated>false</IsTruncated>"
        f"{body}</ListBucketResult>"
    ).encode()


def meta(version: int, xml: bytes, pmcid: str = PMCID, **extra: Any) -> bytes:
    doc = {"pmcid": pmcid, "version": version, "license_code": "CC BY", "is_retracted": False,
           "xml_url": f"s3://pmc-oa-opendata/{pmcid}.{version}/{pmcid}.{version}.xml?md5={hashlib.md5(xml).hexdigest()}"}
    doc.update(extra)
    return json.dumps(doc).encode()


class Net:
    """A fake of paper_text._http_get: URL -> bytes, or an exception to raise. Unknown URLs fail the test."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, routes: dict[str, bytes | Exception]) -> None:
        self.routes, self.calls = routes, []
        monkeypatch.setattr(paper_text, "_http_get", self.get)

    def get(self, url: str) -> bytes:
        self.calls.append(url)
        reply = self.routes[url]
        if isinstance(reply, Exception):
            raise reply
        return reply

    def europepmc_calls(self) -> list[str]:
        return [u for u in self.calls if u.startswith(paper_text.REST)]


LIST = f"{paper_text.MIRROR}/?list-type=2&prefix={PMCID}.&delimiter=/"
EPMC = f"{paper_text.REST}/{PMCID}/fullTextXML"


def mirror_routes(*versions: int, xml_by_version: dict[int, bytes] | None = None) -> dict[str, bytes | Exception]:
    routes: dict[str, bytes | Exception] = {LIST: listing(*(f"{PMCID}.{v}/" for v in versions))}
    for v in versions:
        xml = (xml_by_version or {}).get(v, article(f"mirror version {v}"))
        base = f"{paper_text.MIRROR}/{PMCID}.{v}/{PMCID}.{v}"
        routes[f"{base}.json"], routes[f"{base}.xml"] = meta(v, xml), xml
    return routes


def test_highest_version_is_chosen_by_number_not_by_text(monkeypatch: pytest.MonkeyPatch) -> None:
    net = Net(monkeypatch, mirror_routes(1, 2, 10))
    record = paper_text.fetch_open_access_bundle(PMCID)
    assert record.source == "pmc-mirror:PMC123.10"
    assert "mirror version 10 words" in record.text
    assert net.calls[0] == LIST and net.europepmc_calls() == []
    assert record.licence_code == "CC BY" and record.ids == {"pmcid": PMCID}
    assert record.cc_urls == ["https://creativecommons.org/licenses/by/4.0/"]


def test_empty_listing_falls_back_to_europe_pmc(monkeypatch: pytest.MonkeyPatch) -> None:
    net = Net(monkeypatch, {LIST: listing(), EPMC: article("epmc")})
    record = paper_text.fetch_open_access_bundle(PMCID)
    assert record.source == EPMC_SOURCE and "epmc words" in record.text and record.licence_code is None
    assert net.calls == [LIST, EPMC]


def test_a_listing_for_another_pmcid_is_a_fault_not_a_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    routes = {LIST: listing("PMC1234.3/", "PMC1230.1/"), EPMC: article("epmc")}
    net = Net(monkeypatch, routes)
    with pytest.raises(PaperTextError, match="the PMC mirror failed after 3 tries"):
        paper_text.fetch_open_access_bundle(PMCID)
    assert net.europepmc_calls() == []
    routes.update(mirror_routes(1))
    routes[LIST] = listing("PMC1234.3/", f"{PMCID}.1/")
    net.calls.clear()
    with pytest.raises(PaperTextError, match="the PMC mirror failed"):
        paper_text.fetch_open_access_bundle(PMCID)


def test_the_listing_request_ends_in_a_dot_after_the_pmcid(monkeypatch: pytest.MonkeyPatch) -> None:
    net = Net(monkeypatch, {LIST: listing(), EPMC: article("epmc")})
    paper_text.fetch_open_access_bundle(PMCID)
    assert "prefix=PMC123.&" in net.calls[0] and "prefix=PMC123&" not in net.calls[0]


def bad_json(version: int = 1) -> dict[str, bytes | Exception]:
    routes = mirror_routes(version)
    routes[f"{paper_text.MIRROR}/{PMCID}.{version}/{PMCID}.{version}.json"] = b"{not json"
    return routes


def md5_mismatch() -> dict[str, bytes | Exception]:
    routes = mirror_routes(1)
    routes[f"{paper_text.MIRROR}/{PMCID}.1/{PMCID}.1.xml"] = article("tampered")
    return routes


def no_md5() -> dict[str, bytes | Exception]:
    routes = mirror_routes(1)
    routes[f"{paper_text.MIRROR}/{PMCID}.1/{PMCID}.1.json"] = json.dumps({"pmcid": PMCID, "version": 1}).encode()
    return routes


def wrong_paper() -> dict[str, bytes | Exception]:
    routes = mirror_routes(1)
    xml = article("x")
    routes[f"{paper_text.MIRROR}/{PMCID}.1/{PMCID}.1.json"] = meta(1, xml, pmcid="PMC999")
    return routes


def json_names_another_paper_with_a_matching_md5() -> dict[str, bytes | Exception]:
    routes = mirror_routes(1)
    xml = routes[f"{paper_text.MIRROR}/{PMCID}.1/{PMCID}.1.xml"]
    assert isinstance(xml, bytes)
    routes[f"{paper_text.MIRROR}/{PMCID}.1/{PMCID}.1.json"] = meta(1, xml, pmcid="PMC999")
    return routes


def json_names_another_version_with_a_matching_md5() -> dict[str, bytes | Exception]:
    routes = mirror_routes(1)
    xml = routes[f"{paper_text.MIRROR}/{PMCID}.1/{PMCID}.1.xml"]
    assert isinstance(xml, bytes)
    routes[f"{paper_text.MIRROR}/{PMCID}.1/{PMCID}.1.json"] = meta(2, xml)
    return routes


def licence_code_not_text() -> dict[str, bytes | Exception]:
    routes = mirror_routes(1)
    xml = routes[f"{paper_text.MIRROR}/{PMCID}.1/{PMCID}.1.xml"]
    assert isinstance(xml, bytes)
    routes[f"{paper_text.MIRROR}/{PMCID}.1/{PMCID}.1.json"] = meta(1, xml, license_code=["CC BY"])
    return routes


def xml_without_text() -> dict[str, bytes | Exception]:
    empty = b"<article><front><article-meta></article-meta></front><body></body></article>"
    return mirror_routes(1, xml_by_version={1: empty})


def network_error() -> dict[str, bytes | Exception]:
    return {LIST: OSError("connection reset")}


def listing_not_a_listing() -> dict[str, bytes | Exception]:
    return {LIST: article("html in place of a listing")}


def xml_missing() -> dict[str, bytes | Exception]:
    routes = mirror_routes(1)
    del routes[f"{paper_text.MIRROR}/{PMCID}.1/{PMCID}.1.xml"]
    return routes


@pytest.mark.parametrize("make", [
    bad_json, md5_mismatch, no_md5, wrong_paper, network_error, listing_not_a_listing,
    json_names_another_paper_with_a_matching_md5, json_names_another_version_with_a_matching_md5, licence_code_not_text,
    xml_without_text,
])
def test_a_mirror_failure_fails_without_asking_europe_pmc(monkeypatch: pytest.MonkeyPatch, make: Any) -> None:
    routes = make()
    routes[EPMC] = article("epmc")
    net = Net(monkeypatch, routes)
    with pytest.raises(PaperTextError, match="the PMC mirror failed after 3 tries"):
        paper_text.fetch_open_access_bundle(PMCID)
    assert net.europepmc_calls() == []
    assert net.calls.count(LIST) == paper_text.TRIES


def test_a_listed_version_whose_xml_cannot_be_read_fails_without_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    routes = xml_missing()
    routes[f"{paper_text.MIRROR}/{PMCID}.1/{PMCID}.1.xml"] = OSError("HTTP Error 404")
    routes[EPMC] = article("epmc")
    net = Net(monkeypatch, routes)
    with pytest.raises(PaperTextError, match="mirror failed"):
        paper_text.fetch_open_access_article(PMCID, None)
    assert net.europepmc_calls() == []


def test_a_mirror_failure_that_clears_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    routes = mirror_routes(1)
    net = Net(monkeypatch, routes)
    good = routes[LIST]
    state = {"n": 0}
    original = net.get

    def flaky(url: str) -> bytes:
        state["n"] += 1
        if state["n"] == 1:
            raise OSError("timed out")
        return original(url)

    monkeypatch.setattr(paper_text, "_http_get", flaky)
    assert paper_text.fetch_open_access_bundle(PMCID).source == "pmc-mirror:PMC123.1" and good


def test_the_source_is_recorded_in_the_cache_and_returned(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    Net(monkeypatch, mirror_routes(2))
    cache = tmp_path / "cache"
    first = paper_text.fetch_open_access_record(PMCID, cache)
    assert (first.where, first.source) == ("fetched", "pmc-mirror:PMC123.2")
    assert paper_text.source_path(PMCID, cache).read_text(encoding="utf-8") == "pmc-mirror:PMC123.2"
    net = Net(monkeypatch, {LIST: listing(f"{PMCID}.2/")})
    second = paper_text.fetch_open_access_record(PMCID, cache)
    assert (second.where, second.source, second.text) == ("cache", "pmc-mirror:PMC123.2", first.text) and net.calls == [LIST]


def test_a_cache_entry_from_before_sources_were_recorded_is_replaced(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    paper_text.cache_path(PMCID, cache).write_text("old europe pmc text\n", encoding="utf-8")
    paper_text.ids_path(PMCID, cache).write_text(json.dumps({"pmcid": PMCID}), encoding="utf-8")
    Net(monkeypatch, mirror_routes(1))
    record = paper_text.fetch_open_access_record(PMCID, cache)
    assert record.where == "fetched" and "old europe pmc" not in record.text
    assert paper_text.cache_path(PMCID, cache).read_text(encoding="utf-8") == record.text


def test_a_cached_europe_pmc_text_is_not_mixed_with_the_mirror(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    Net(monkeypatch, {LIST: listing(), EPMC: article("epmc")})
    first = paper_text.fetch_open_access_record(PMCID, cache)
    assert first.source == EPMC_SOURCE
    net = Net(monkeypatch, {LIST: listing()})
    again = paper_text.fetch_open_access_record(PMCID, cache)
    assert (again.where, again.source) == ("cache", EPMC_SOURCE) and net.calls == [LIST]
    net = Net(monkeypatch, mirror_routes(3))
    later = paper_text.fetch_open_access_record(PMCID, cache)
    assert (later.where, later.source) == ("fetched", "pmc-mirror:PMC123.3") and "mirror version 3" in later.text
    assert paper_text.source_path(PMCID, cache).read_text(encoding="utf-8") == "pmc-mirror:PMC123.3"


def test_a_cached_europe_pmc_text_is_not_used_when_the_mirror_cannot_be_listed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    Net(monkeypatch, {LIST: listing(), EPMC: article("epmc")})
    paper_text.fetch_open_access_record(PMCID, cache)
    Net(monkeypatch, {LIST: OSError("down")})
    with pytest.raises(PaperTextError, match="the PMC mirror failed"):
        paper_text.fetch_open_access_record(PMCID, cache)


def test_a_stamp_for_another_paper_is_ignored(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    Net(monkeypatch, mirror_routes(1))
    paper_text.fetch_open_access_record(PMCID, cache)
    paper_text.source_path(PMCID, cache).write_text("pmc-mirror:PMC999.1", encoding="utf-8")
    net = Net(monkeypatch, mirror_routes(1))
    assert paper_text.fetch_open_access_record(PMCID, cache).where == "fetched" and net.calls


NS = 'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"'


def raw_listing(inner: str = "", prefix: str = f"{PMCID}.", truncated: str = "<IsTruncated>false</IsTruncated>",
                namespace: str = NS) -> bytes:
    return (f'<?xml version="1.0" encoding="UTF-8"?><ListBucketResult {namespace}><Name>pmc-oa-opendata</Name>'
            f"<Prefix>{prefix}</Prefix>{truncated}{inner}</ListBucketResult>").encode()


def folder(name: str) -> str:
    return f"<CommonPrefixes><Prefix>{name}</Prefix></CommonPrefixes>"


def key(name: str) -> str:
    return f"<Contents><Key>{name}</Key></Contents>"


FAULTY_LISTINGS = {
    "version 0 only": raw_listing(folder(f"{PMCID}.0/")),
    "zero-padded version": raw_listing(folder(f"{PMCID}.01/")),
    "another paper's version beside this paper's": raw_listing(folder(f"{PMCID}.1/") + folder("PMC999.1/")),
    "keys without a version folder": raw_listing(key(f"{PMCID}.1/{PMCID}.1.xml") + key(f"{PMCID}.1/{PMCID}.1.json")),
    "a root key that is not a folder": raw_listing(key(f"{PMCID}.1.tar")),
    "version folder without the slash": raw_listing(folder(f"{PMCID}.1")),
    "echoed prefix of another paper": raw_listing(folder("PMC999.1/"), prefix="PMC999."),
    "empty echoed prefix on a root listing": raw_listing(folder("PMC1.1/") + folder("oa_comm/"), prefix=""),
    "no echoed prefix": raw_listing(folder(f"{PMCID}.1/"), prefix="").replace(b"<Prefix></Prefix>", b""),
    "IsTruncated missing": raw_listing(folder(f"{PMCID}.1/"), truncated=""),
    "IsTruncated true": raw_listing(folder(f"{PMCID}.1/"), truncated="<IsTruncated>true</IsTruncated>"),
    "truncated and empty": raw_listing(truncated="<IsTruncated>true</IsTruncated>"),
    "no namespace": raw_listing(folder(f"{PMCID}.1/"), namespace=""),
    "another namespace": raw_listing(folder(f"{PMCID}.1/"), namespace='xmlns="urn:other"'),
    "empty listing with no namespace": raw_listing(namespace=""),
    "empty listing in another namespace": raw_listing(namespace='xmlns="urn:other"'),
    "URL-encoded names": raw_listing("<EncodingType>url</EncodingType>" + folder(f"{PMCID}.1%2F")),
    "UTF-16 body": raw_listing().decode().replace('encoding="UTF-8"', 'encoding="UTF-16"').encode("utf-16"),
    "an Error document": b"<Error><Code>AccessDenied</Code></Error>",
    "an HTML page": b"<html><body>Service Unavailable</body></html>",
    "not XML": b"Service Unavailable",
    "an empty body": b"",
}


@pytest.mark.parametrize("body", FAULTY_LISTINGS.values(), ids=FAULTY_LISTINGS.keys())
def test_a_listing_that_is_not_exactly_this_papers_versions_is_a_fault(monkeypatch: pytest.MonkeyPatch, body: bytes) -> None:
    net = Net(monkeypatch, {LIST: body, EPMC: article("epmc")})
    with pytest.raises(PaperTextError, match="the PMC mirror failed after 3 tries"):
        paper_text.fetch_open_access_bundle(PMCID)
    assert net.europepmc_calls() == [] and net.calls.count(LIST) == paper_text.TRIES


def test_a_listing_that_names_nothing_is_the_only_empty_one(monkeypatch: pytest.MonkeyPatch) -> None:
    Net(monkeypatch, {LIST: raw_listing()})
    assert paper_text._mirror_versions(PMCID) == []
    Net(monkeypatch, {LIST: raw_listing(folder(f"{PMCID}.2/") + folder(f"{PMCID}.10/"))})
    assert paper_text._mirror_versions(PMCID) == [2, 10]
    Net(monkeypatch, {LIST: raw_listing(key(f"{PMCID}.3/") + folder(f"{PMCID}.1/"))})
    assert paper_text._mirror_versions(PMCID) == [1, 3]


def test_an_http_error_or_redirect_on_the_listing_is_a_fault(monkeypatch: pytest.MonkeyPatch) -> None:
    for failure in (OSError("HTTP Error 503"), OSError("HTTP Error 301: refused redirect")):
        net = Net(monkeypatch, {LIST: failure, EPMC: article("epmc")})
        with pytest.raises(PaperTextError, match="the PMC mirror failed"):
            paper_text.fetch_open_access_bundle(PMCID)
        assert net.europepmc_calls() == []


# a cached mirror text is checked against the mirror once per read

def test_a_cached_mirror_text_is_listed_once_and_served_while_the_version_is_current(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    Net(monkeypatch, mirror_routes(2))
    paper_text.fetch_open_access_record(PMCID, cache)
    net = Net(monkeypatch, {LIST: listing(f"{PMCID}.1/", f"{PMCID}.2/")})
    again = paper_text.fetch_open_access_record(PMCID, cache)
    assert (again.where, again.source) == ("cache", "pmc-mirror:PMC123.2") and net.calls == [LIST]


def test_a_cached_mirror_text_is_refetched_when_the_mirror_has_a_newer_version(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    Net(monkeypatch, mirror_routes(1))
    first = paper_text.fetch_open_access_record(PMCID, cache)
    net = Net(monkeypatch, mirror_routes(1, 2))
    later = paper_text.fetch_open_access_record(PMCID, cache)
    assert (later.where, later.source) == ("fetched", "pmc-mirror:PMC123.2")
    assert "mirror version 2 words" in later.text and later.text != first.text
    assert paper_text.source_path(PMCID, cache).read_text(encoding="utf-8") == "pmc-mirror:PMC123.2"
    assert paper_text.cache_path(PMCID, cache).read_text(encoding="utf-8") == later.text
    assert net.calls.count(LIST) == 2
    net = Net(monkeypatch, {LIST: listing(f"{PMCID}.1/", f"{PMCID}.2/")})
    assert paper_text.fetch_open_access_record(PMCID, cache).where == "cache" and net.calls == [LIST]


def test_a_cached_mirror_text_is_never_served_when_the_mirror_cannot_be_listed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    Net(monkeypatch, mirror_routes(1))
    paper_text.fetch_open_access_record(PMCID, cache)
    for body in (OSError("down"), raw_listing(truncated="<IsTruncated>true</IsTruncated>")):
        net = Net(monkeypatch, {LIST: body})
        with pytest.raises(PaperTextError, match="the PMC mirror failed after 3 tries"):
            paper_text.fetch_open_access_record(PMCID, cache)
        assert net.calls == [LIST] * paper_text.TRIES


def test_a_cached_mirror_text_is_replaced_by_europe_pmc_when_the_mirror_no_longer_lists_the_paper(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    Net(monkeypatch, mirror_routes(1))
    paper_text.fetch_open_access_record(PMCID, cache)
    Net(monkeypatch, {LIST: listing(), EPMC: article("epmc")})
    record = paper_text.fetch_open_access_record(PMCID, cache)
    assert (record.where, record.source) == ("fetched", EPMC_SOURCE)


def test_the_stamp_is_removed_before_the_new_text_is_written(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    Net(monkeypatch, mirror_routes(1))
    paper_text.fetch_open_access_record(PMCID, cache)
    Net(monkeypatch, mirror_routes(1, 2))
    stamp = paper_text.source_path(PMCID, cache.resolve())
    real_replace = paper_text.os.replace

    def replace(src: Any, dst: Any) -> None:
        if Path(dst) == stamp:
            raise OSError("disk full")
        real_replace(src, dst)

    monkeypatch.setattr(paper_text.os, "replace", replace)
    with pytest.raises(PaperTextError, match="the text cache cannot be used"):
        paper_text.fetch_open_access_record(PMCID, cache)
    assert paper_text._cached_record(PMCID, cache.resolve()) is None


# the licence check reads the mirror JSON's license_code and the mirror XML's licence URLs

from a4b import paper_check_v02  # noqa: E402

OA_CCBY = {"access_status": "open_access_reuse", "license": "CC-BY-4.0"}
BY_URL = ["https://creativecommons.org/licenses/by/4.0/"]
MIRROR = "the PMC mirror"


def test_licence_passes_when_json_xml_and_entry_agree() -> None:
    assert paper_check_v02.verify_epmc_licence(OA_CCBY, "CC BY", BY_URL, origin=MIRROR) == []
    assert paper_check_v02.verify_epmc_licence({**OA_CCBY, "license": "CC0-1.0"}, "CC0", [], origin=MIRROR) == []


@pytest.mark.parametrize("code", [None, "", "CC BY-NC", "CC BY-SA", "CC BY-ND", "NO-CC CODE", "CC BY-NC-ND"])
def test_licence_refuses_a_missing_or_non_reuse_json_code(code: str | None) -> None:
    problems = paper_check_v02.verify_epmc_licence(OA_CCBY, code, BY_URL, origin=MIRROR)
    assert problems and problems[0].startswith(f"paper.yaml: {MIRROR} reports licence")


def test_licence_refuses_when_the_xml_urls_disagree_with_the_json() -> None:
    problems = paper_check_v02.verify_epmc_licence(OA_CCBY, "CC BY", ["https://creativecommons.org/licenses/by-nc/4.0/"], origin=MIRROR)
    assert problems and "non-reuse Creative Commons URL" in problems[0]


def test_licence_refuses_when_the_entry_names_another_family() -> None:
    problems = paper_check_v02.verify_epmc_licence({**OA_CCBY, "license": "CC0-1.0"}, "CC BY", BY_URL, origin=MIRROR)
    assert problems and "does not match" in problems[0] and MIRROR in problems[0]


def _checked_entry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, licence_code: str | None, extra_meta: str = "",
                   seed_cache: bool = False) -> dict[str, Any]:
    import test_kan155_paper_check as kan155

    xml = kan155._article("PMC0000001").replace(b"</article-meta>", extra_meta.encode() + b"</article-meta>")
    pm = "PMC0000001"
    base = f"{paper_text.MIRROR}/{pm}.1/{pm}.1"
    doc = json.loads(meta(1, xml, pmcid=pm))
    doc["license_code"] = licence_code
    routes: dict[str, bytes | Exception] = {
        f"{paper_text.MIRROR}/?list-type=2&prefix={pm}.&delimiter=/": raw_listing(folder(f"{pm}.1/"), prefix=f"{pm}."),
        f"{base}.json": json.dumps(doc).encode(), f"{base}.xml": xml,
    }
    net = Net(monkeypatch, routes)
    if seed_cache:
        cache = tmp_path / "textcache"
        paper_text.fetch_open_access_record(pm, cache)
        monkeypatch.setenv(paper_text.CACHE_ENV, str(cache))
        net.calls.clear()
    monkeypatch.setattr(paper_check_v02, "fetch_epmc_licence", lambda pmcid: pytest.fail("the Europe PMC licence call was made"))
    out = paper_check_v02.check_entry(kan155.make_entry(tmp_path, kan155._set_paper_id(kan155.PMCID, kan155.PMCID)), verify_licence=True)
    assert net.europepmc_calls() == []
    if seed_cache:
        assert any(u.endswith(".json") for u in net.calls)
    return out


def test_check_entry_checks_the_licence_against_the_mirror_and_names_the_source(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    out = _checked_entry(monkeypatch, tmp_path, "CC BY")
    assert (out["result"], out["licence"], out["paper_source"]) == ("passed", "checked against the PMC mirror", "pmc-mirror:PMC0000001.1")


def test_check_entry_refuses_a_mirror_record_without_a_licence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    out = _checked_entry(monkeypatch, tmp_path, None)
    assert out["result"] == "refused" and out["licence"] == "mismatch"
    assert [e["kind"] for e in out["errors"]] == ["LICENCE"]


NC_LICENCE = ('<permissions><license xlink:href="https://creativecommons.org/licenses/by-nc/4.0/" '
              'xmlns:xlink="http://www.w3.org/1999/xlink"/></permissions>')


def test_check_entry_refuses_a_mirror_xml_that_carries_a_non_reuse_licence_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    out = _checked_entry(monkeypatch, tmp_path, "CC BY", extra_meta=NC_LICENCE)
    assert out["result"] == "refused" and out["licence"] == "mismatch"
    assert [e["kind"] for e in out["errors"]] == ["LICENCE"] and "non-reuse Creative Commons URL" in out["errors"][0]["message"]


def test_verify_licence_reads_the_mirror_bundle_even_when_a_text_cache_holds_the_paper(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    out = _checked_entry(monkeypatch, tmp_path, "CC BY", seed_cache=True)
    assert (out["result"], out["licence"], out["text_source"]) == ("passed", "checked against the PMC mirror", "fetched")


# the gate accepts the licence string the mirror path reports

def _gate_stage(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, licence: str) -> tuple[Any, list[str]]:
    import subprocess

    import test_kan199_data_gate as kan199
    from a4b import compiler as compiler_mod, normaliser as norm_mod, site as site_mod
    from a4b.registry import Registry

    repo = kan199._init_repo_with_main(tmp_path / "repo")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "check_path_leaks.py").write_text("# stub\n", encoding="utf-8")
    core = kan199._sample_core_blobs(contributor="alice-bio")
    gate = kan199.gate

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        if "check-paper" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({
                "result": "passed", "text_source": "fetched", "errors": [],
                "identity": "checked against the article's own identifiers", "licence": licence}), stderr="")
        if any("check_path_leaks.py" in t for t in cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"scanned_count": sum(t.endswith(".yaml") for t in cmd), "skipped_count": 0, "hits": []}), stderr="")
        raise AssertionError(f"unexpected subprocess command: {cmd}")

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls_, *a, **kw: object()))
    monkeypatch.setattr(norm_mod, "view_entry", lambda *a, **kw: {})
    monkeypatch.setattr(site_mod, "claims_map_input", lambda *a, **kw: ([], [], []))
    monkeypatch.setattr(site_mod, "claims_map", lambda *a, **kw: {})
    monkeypatch.setattr(site_mod, "export_site_data", lambda *a, **kw: None)
    monkeypatch.setattr(compiler_mod, "materialize_open_core_views", lambda *a, **kw: None)
    monkeypatch.setattr(gate, "_run_site_build_dry_run", lambda *a, **kw: None)
    (repo / "imports" / "open_targets_open_core" / "MONDO_0001734").mkdir(parents=True)
    (repo / "imports" / "open_targets_open_core" / "diseases.txt").write_text("MONDO_0001734\n", encoding="utf-8")
    cls = gate.FileClassification(kind="new", pmcid=kan199.PMCID, shard=kan199.SHARD, folder=kan199.FOLDER,
                                  files_by_name={k: {"filename": f"{kan199.FOLDER}/{k}"} for k in gate.ENTRY_FILES})
    return gate._stage_and_check_entry(repo, cls, core)


def test_the_gate_accepts_the_mirror_licence_string(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    out, errs = _gate_stage(monkeypatch, tmp_path, "checked against the PMC mirror")
    assert errs == [] and out is not None


@pytest.mark.parametrize("licence", ["checked against Europe PMC", "not checked: no record", "checked against nothing"])
def test_the_gate_licence_check_accepts_only_the_two_known_strings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, licence: str) -> None:
    out, errs = _gate_stage(monkeypatch, tmp_path, licence)
    if licence == "checked against Europe PMC":
        assert errs == [] and out is not None
    else:
        assert out is None and errs == [f"paper licence was not verified: {licence!r}"]
