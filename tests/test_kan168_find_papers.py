"""KAN-168: `a4b find-papers` wraps the Europe PMC search service.

Responses are served by a fake in the shape of the Europe PMC search response. Every paper, title and journal here is
invented, and each record carries free text to show it never reaches the output. No test touches the network.
"""

from __future__ import annotations

import http.client
import io
import json
from pathlib import Path
import re
import sys
import urllib.parse
import urllib.request

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import catalogue, cli, paper_search

ABSTRACT = "SECRET ABSTRACT TEXT"
EXPECTED_FILTERS = ('OPEN_ACCESS:y AND IN_EPMC:y AND HAS_FT:y AND (LICENSE:"cc0" OR LICENSE:"cc by") AND '
                    'PUB_TYPE:"research-article" AND NOT PUB_TYPE:review AND NOT PUB_TYPE:"retracted publication" '
                    'AND NOT SRC:PPR')


def _record(n: int, **over) -> dict:
    record = {
        "id": str(90000000 + n), "source": "MED", "pmid": str(90000000 + n), "pmcid": f"PMC0000{n:03d}",
        "doi": f"10.9999/fake.{n}", "title": f"FAKE title number {n}.", "pubYear": "2099",
        "journalInfo": {"journal": {"title": "Invented Journal of Fixtures"}}, "license": "cc by",
        "hasSuppl": "Y", "hasData": "N", "hasTMAccessionNumbers": "Y",
        "abstractText": ABSTRACT, "affiliation": ABSTRACT, "authorString": ABSTRACT,
    }
    record.update(over)
    return record


def _body(*records, **envelope):
    return json.dumps({"hitCount": len(records), "resultList": {"result": list(records)}, **envelope}).encode()


class FakeEPMC:
    def __init__(self, records, hit_count=None):
        self.records, self.hit_count, self.calls = records, hit_count, []

    def __call__(self, url):
        params = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()}
        self.calls.append(params)
        start = 0 if params["cursorMark"] == "*" else int(params["cursorMark"])
        page = self.records[start:start + int(params["pageSize"])]
        return json.dumps({"hitCount": len(self.records) if self.hit_count is None else self.hit_count,
                           "nextCursorMark": str(start + len(page)), "resultList": {"result": page}}).encode()


@pytest.fixture
def papers_root(tmp_path):
    entry = tmp_path / "papers" / "PMC0000" / "PMC0000002"
    entry.mkdir(parents=True)
    (entry / "paper.yaml").write_text("paper_id: PMC0000002\n")
    return tmp_path / "papers"


@pytest.fixture
def empty_root(tmp_path):
    (tmp_path / "papers").mkdir()
    return tmp_path / "papers"


@pytest.fixture
def serve(monkeypatch):
    monkeypatch.setattr(paper_search.time, "sleep", lambda seconds: None)

    def install(responder):
        monkeypatch.setattr(catalogue, "http_get", responder)
        return responder
    return install


class _Body(io.BytesIO):
    """A response stream that remembers how far it had been read when it was closed."""
    def close(self):
        self.read_to = self.tell()
        super().close()


class _Socket:
    def __init__(self, raw):
        self.file = _Body(raw)

    def makefile(self, mode):
        return self.file


@pytest.fixture
def https(monkeypatch):
    """Answer every request below urllib with the raw HTTP response given, and record the connections made."""
    monkeypatch.setattr(paper_search.time, "sleep", lambda seconds: None)
    seen = []

    def install(raw):
        class Connection:
            sock = None

            def __init__(self, scheme, host):
                seen.append((scheme, host))

            def set_debuglevel(self, level):
                pass

            def request(self, method, url, body=None, headers=None, **kwargs):
                seen.append(("headers", headers))

            def getresponse(self):
                sock = _Socket(raw)
                seen.append(("body", sock.file))
                response = http.client.HTTPResponse(sock)
                response.begin()
                return response

            def close(self):
                pass

        for handler, method, scheme in ((urllib.request.HTTPSHandler, "https_open", "https"),
                                        (urllib.request.HTTPHandler, "http_open", "http")):
            monkeypatch.setattr(handler, method, lambda self, req, scheme=scheme: self.do_open(
                lambda host, **kwargs: Connection(scheme, host), req))
        return seen
    return install


def _http(status, body=b"", headers=()):
    head = "".join(f"{k}: {v}\r\n" for k, v in [*headers, ("Content-Length", len(body))])
    return f"HTTP/1.1 {status}\r\n{head}\r\n".encode() + body


def _run(capsys, *argv):
    code = cli.main(["find-papers", "--offline", "--order", "relevance", *argv])
    out = capsys.readouterr()
    return code, out.out, out.err


def test_query_for_a_topic(serve, papers_root, capsys):
    fake = serve(FakeEPMC([_record(1)]))
    code, out, _ = _run(capsys, "fake topic OR other", "--papers-root", str(papers_root))
    assert code == 0
    assert fake.calls[0]["query"] == f"(fake topic OR other) AND {EXPECTED_FILTERS}"
    assert fake.calls[0]["resultType"] == "core" and fake.calls[0]["format"] == "json"
    assert "email" not in fake.calls[0]
    assert "PMC0000001" in out and "Invented Journal of Fixtures" in out and "FAKE title number 1." in out


def test_query_for_a_set_and_listing(serve, papers_root, capsys):
    fake = serve(FakeEPMC([_record(1)]))
    sets = paper_search.load_sets()
    name, entry = next(iter(sets.items()))
    code, _, _ = _run(capsys, "--set", name, "--papers-root", str(papers_root))
    assert code == 0
    assert fake.calls[0]["query"] == f"({entry['query']}) AND {EXPECTED_FILTERS}"

    code, out, _ = _run(capsys, "--list-sets")
    assert code == 0 and name in out and entry["description"] in out
    assert len(fake.calls) == 1

    code, out, err = _run(capsys, "--set", "no_such_set", "--papers-root", str(papers_root))
    assert code != 0 and out == "" and "no_such_set" in err


def test_the_ageing_set_is_shipped_and_listed_as_json(serve, papers_root, capsys):
    fake = serve(FakeEPMC([_record(1)]))
    code, out, _ = _run(capsys, "--list-sets", "--json")
    sets = json.loads(out)
    assert code == 0 and sets == paper_search.load_sets() and "ageing" in sets
    assert set(sets["ageing"]) == {"query", "description"}
    code, _, _ = _run(capsys, "--set", "ageing", "--papers-root", str(papers_root))
    assert code == 0 and fake.calls[0]["query"] == f"({sets['ageing']['query']}) AND {EXPECTED_FILTERS}"


def test_paging_stops_at_limit(serve, empty_root, capsys, monkeypatch):
    monkeypatch.setattr(paper_search, "PAGE_SIZE", 2)
    fake = serve(FakeEPMC([_record(n) for n in range(1, 10)]))
    code, out, _ = _run(capsys, "fake topic", "--limit", "5", "--json", "--papers-root", str(empty_root))
    result = json.loads(out)
    assert code == 0
    assert [c["pageSize"] for c in fake.calls] == ["2", "2", "1"]
    assert [c["cursorMark"] for c in fake.calls] == ["*", "2", "4"]
    assert result["hit_count"] == 9 and result["shown"] == 5 and len(result["papers"]) == 5


def test_paging_stops_when_results_run_out(serve, papers_root, capsys, monkeypatch):
    monkeypatch.setattr(paper_search, "PAGE_SIZE", 2)
    fake = serve(FakeEPMC([_record(n) for n in range(1, 4)]))
    code, out, _ = _run(capsys, "fake topic", "--limit", "50", "--json", "--papers-root", str(papers_root))
    result = json.loads(out)
    assert code == 0 and (result["shown"], result["entered"], result["page_cap_reached"]) == (2, 1, False)
    assert len(fake.calls) == 2


class ScriptedEPMC:
    """Serves the given pages in order and fails the test on a request past the last one."""
    def __init__(self, *pages):
        self.pages, self.calls = list(pages), []

    def __call__(self, url):
        self.calls.append(url)
        assert len(self.calls) <= len(self.pages), "a request past the last page"
        return self.pages[len(self.calls) - 1]


@pytest.mark.parametrize("pages", [
    [_body(_record(1), hitCount=5, nextCursorMark="*")],
    [_body(_record(1), hitCount=5)],
    [_body(_record(1), hitCount=5, nextCursorMark=None)],
    [_body(_record(1), hitCount=5, nextCursorMark="")],
    [_body(_record(1), hitCount=5, nextCursorMark="a"), _body(hitCount=5, nextCursorMark="b")],
], ids=["cursor repeated", "no cursor", "null cursor", "empty cursor", "empty page with a new cursor"])
def test_paging_stops_before_the_hit_count_when_the_service_has_no_next_page(serve, papers_root, capsys, pages):
    fake = serve(ScriptedEPMC(*pages))
    code, out, _ = _run(capsys, "fake topic", "--limit", "5", "--json", "--papers-root", str(papers_root))
    assert code == 0 and json.loads(out)["shown"] == 1 and len(fake.calls) == len(pages)


def test_pages_are_paced(serve, papers_root, capsys, monkeypatch):
    monkeypatch.setattr(paper_search, "PAGE_SIZE", 2)
    serve(FakeEPMC([_record(n) for n in range(1, 6)]))
    pauses = []
    monkeypatch.setattr(paper_search.time, "sleep", pauses.append)
    code, _, _ = _run(capsys, "fake topic", "--limit", "5", "--papers-root", str(papers_root))
    assert code == 0 and pauses == [catalogue.EPMC_PAUSE] * 2


@pytest.mark.parametrize("topic", ["", "   "])
def test_an_empty_topic_is_refused(serve, papers_root, capsys, topic):
    fake = serve(FakeEPMC([_record(1)]))
    code, out, err = _run(capsys, topic, "--papers-root", str(papers_root))
    assert code == 2 and out == "" and "the topic is empty" in err
    assert fake.calls == []


def test_the_topic_is_sent_without_surrounding_space(serve, papers_root, capsys):
    fake = serve(FakeEPMC([_record(1)]))
    code, _, _ = _run(capsys, "  fake topic  ", "--papers-root", str(papers_root))
    assert code == 0 and fake.calls[0]["query"] == f"(fake topic) AND {EXPECTED_FILTERS}"


@pytest.mark.parametrize("journal_info", ["absent", None, {}, {"journal": None}, {"journal": {}}])
def test_missing_fields_are_shown_as_a_dash(serve, papers_root, capsys, journal_info):
    record = _record(1, pmid=None, doi=None)
    if journal_info == "absent":
        del record["journalInfo"]
    else:
        record["journalInfo"] = journal_info
    serve(FakeEPMC([record]))
    code, out, _ = _run(capsys, "fake topic", "--papers-root", str(papers_root))
    header, row = (re.split(r"  +", line) for line in out.strip().splitlines()[-2:])
    assert code == 0
    assert [row[header.index(c)] for c in ("pmid", "doi", "journal")] == ["-", "-", "-"]


def test_paging_stops_on_an_empty_page(serve, papers_root, capsys, monkeypatch):
    monkeypatch.setattr(paper_search, "PAGE_SIZE", 2)
    fake = serve(FakeEPMC([_record(n) for n in range(1, 4)], hit_count=40))
    code, out, _ = _run(capsys, "fake topic", "--limit", "50", "--json", "--papers-root", str(papers_root))
    result = json.loads(out)
    assert code == 0 and (result["shown"], result["entered"], result["page_cap_reached"]) == (2, 1, False)
    assert len(fake.calls) == 3


def test_entered_papers_are_marked_and_listed_last(serve, papers_root, capsys):
    serve(FakeEPMC([_record(1), _record(2), _record(3)]))
    code, out, _ = _run(capsys, "fake topic", "--json", "--papers-root", str(papers_root))
    result = json.loads(out)
    assert [(p["pmcid"], p["status"]) for p in result["papers"]] == [
        ("PMC0000001", "open"), ("PMC0000003", "open"), ("PMC0000002", "entered")]
    assert result["entered"] == 1

    code, out, _ = _run(capsys, "fake topic", "--papers-root", str(papers_root))
    assert "3 hits; 2 open papers shown, 1 already entered skipped and not listed." in out
    assert [line.split()[0] for line in out.strip().splitlines()[2:]] == ["pmcid", "PMC0000001", "PMC0000003"]


def _entered(tmp_path, *ns):
    for n in ns:
        entry = tmp_path / "papers" / "PMC0000" / f"PMC0000{n:03d}"
        entry.mkdir(parents=True)
        (entry / "paper.yaml").write_text(f"paper_id: PMC0000{n:03d}\n")
    (tmp_path / "papers").mkdir(exist_ok=True)
    return str(tmp_path / "papers")


def test_the_limit_counts_open_papers_and_entered_ones_are_skipped(serve, tmp_path, capsys):
    root = _entered(tmp_path, 2, 4)
    serve(FakeEPMC([_record(n) for n in range(1, 8)]))
    code, out, _ = _run(capsys, "fake topic", "--limit", "3", "--json", "--papers-root", root)
    result = json.loads(out)
    assert code == 0 and (result["shown"], result["entered"], result["page_cap_reached"]) == (3, 2, False)
    assert [(p["pmcid"][-1], p["status"]) for p in result["papers"]] == [
        ("1", "open"), ("3", "open"), ("5", "open"), ("2", "entered"), ("4", "entered")]
    code, out, _ = _run(capsys, "fake topic", "--limit", "3", "--papers-root", root)
    assert "7 hits; 3 open papers shown, 2 already entered skipped and not listed." in out and "Stopped" not in out
    assert [line.split()[0] for line in out.strip().splitlines()[2:]] == ["pmcid", "PMC0000001", "PMC0000003",
                                                                         "PMC0000005"]


def test_paging_goes_on_past_entered_papers_with_full_pages(serve, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(paper_search, "PAGE_SIZE", 3)
    root = _entered(tmp_path, 1, 2, 3)
    fake = serve(FakeEPMC([_record(n) for n in range(1, 7)]))
    code, out, _ = _run(capsys, "fake topic", "--limit", "1", "--json", "--papers-root", root)
    result = json.loads(out)
    assert code == 0 and [p["pmcid"] for p in result["papers"] if p["status"] == "open"] == ["PMC0000004"]
    assert [(c["pageSize"], c["cursorMark"]) for c in fake.calls] == [("1", "*"), ("3", "1")]


def test_the_page_cap_is_said_in_the_table_and_the_json(serve, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(paper_search, "PAGE_SIZE", 2)
    monkeypatch.setattr(paper_search, "MAX_PAGES", 2)
    root = _entered(tmp_path, 1, 2, 3, 4)
    fake = serve(FakeEPMC([_record(n) for n in range(1, 7)]))
    code, out, _ = _run(capsys, "fake topic", "--limit", "1", "--json", "--papers-root", root)
    result = json.loads(out)
    assert code == 0 and (result["shown"], result["entered"], result["page_cap_reached"]) == (0, 3, True)
    assert len(fake.calls) == 2
    code, out, _ = _run(capsys, "fake topic", "--limit", "1", "--papers-root", root)
    assert out.strip().splitlines()[1:] == [
        "Europe PMC reports 6 hits; 0 open papers shown, 3 already entered skipped and not listed.",
        "Stopped at the cap of 2 pages with fewer open papers than asked for; later hits were not read."]


def test_finding_the_last_open_paper_on_the_last_allowed_page_is_not_a_cap(serve, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(paper_search, "PAGE_SIZE", 2)
    monkeypatch.setattr(paper_search, "MAX_PAGES", 2)
    fake = serve(FakeEPMC([_record(n) for n in range(1, 7)]))
    code, out, _ = _run(capsys, "fake topic", "--limit", "2", "--json", "--papers-root", _entered(tmp_path, 1))
    result = json.loads(out)
    assert code == 0 and (result["shown"], result["page_cap_reached"]) == (2, False) and len(fake.calls) == 2


def test_entered_papers_are_found_by_any_identifier_in_paper_yaml(serve, tmp_path, capsys):
    root = tmp_path / "papers"
    entries = {
        "PMID9000/PMID90000001": 'paper_id: "PMID90000001"\npmid: "PMID:90000001"\npmcid: null\ndoi: null\n',
        "DOI_10_9999/DOI_10_9999_fake_2": 'paper_id: "DOI_10_9999_fake_2"\npmid: null\npmcid: null\ndoi: "10.9999/FAKE.2"\n',
        "PMID9000/PMID90000003": 'paper_id: "PMID90000003"\npmid: null\npmcid: "pmc0000003"\ndoi: null\n',
        "DOI_10_9999/DOI_10_9999_fake_4": 'paper_id: "DOI_10_9999_fake_4"\ndoi: "https://doi.org/10.9999/fake.4"\n',
    }
    for folder, text in entries.items():
        (root / folder).mkdir(parents=True)
        (root / folder / "paper.yaml").write_text(text)
    serve(FakeEPMC([_record(n) for n in range(1, 6)]))
    code, out, _ = _run(capsys, "fake topic", "--json", "--papers-root", str(root))
    status = {p["pmcid"]: p["status"] for p in json.loads(out)["papers"]}
    assert code == 0 and status == {"PMC0000001": "entered", "PMC0000002": "entered", "PMC0000003": "entered",
                                    "PMC0000004": "entered", "PMC0000005": "open"}


@pytest.mark.parametrize("kind", ["symlink", "folder", "bad yaml", "not a mapping"])
def test_an_unreadable_entered_paper_stops_the_search(serve, tmp_path, capsys, kind):
    paper = tmp_path / "papers" / "PMC0000" / "PMC0000002" / "paper.yaml"
    paper.parent.mkdir(parents=True)
    outside = tmp_path / "outside.yaml"
    outside.write_text("paper_id: PMC0000002\n")
    if kind == "symlink":
        paper.symlink_to(outside)
    elif kind == "folder":
        paper.mkdir()
    else:
        paper.write_text("paper_id: [unclosed\n" if kind == "bad yaml" else "- a\n")
    fake = serve(FakeEPMC([_record(1)]))
    code, out, err = _run(capsys, "fake topic", "--papers-root", str(tmp_path / "papers"))
    assert code == 2 and out == "" and "entered paper" in err and "PMC0000002" in err
    assert fake.calls == []


def test_only_whitelisted_fields_reach_the_output(serve, papers_root, capsys):
    serve(FakeEPMC([_record(1)]))
    _, as_json, _ = _run(capsys, "fake topic", "--json", "--papers-root", str(papers_root))
    _, as_text, _ = _run(capsys, "fake topic", "--papers-root", str(papers_root))
    assert ABSTRACT not in as_json and ABSTRACT not in as_text
    assert json.loads(as_json)["papers"][0] == {
        "pmcid": "PMC0000001", "pmid": "90000001", "doi": "10.9999/fake.1", "year": "2099",
        "journal": "Invented Journal of Fixtures", "title": "FAKE title number 1.", "licence": "cc by",
        "access_status": "open_access_reuse", "preprint": False,
        "has_suppl": True, "has_data": False, "has_accessions": True, "status": "open"}


def test_true_zero_hits_is_said_plainly(serve, papers_root, capsys):
    serve(FakeEPMC([]))
    code, out, _ = _run(capsys, "fake topic", "--papers-root", str(papers_root))
    assert code == 0 and "Europe PMC reports 0 hits; 0 open papers shown, 0 already entered" in out


@pytest.mark.parametrize("error", [OSError, http.client.HTTPException])
def test_network_error_exits_non_zero(serve, papers_root, capsys, error):
    def down(url):
        raise error("FAKE network down")
    serve(down)
    code, out, err = _run(capsys, "fake topic", "--papers-root", str(papers_root))
    assert code == 2 and out == ""
    assert "could not be reached" in err and "FAKE network down" in err


@pytest.mark.parametrize("body", [
    b"<html>not json</html>",
    b"[]",
    json.dumps({"resultList": {"result": []}}).encode(),
    json.dumps({"hitCount": 3, "resultList": {}}).encode(),
    json.dumps({"hitCount": "3", "resultList": {"result": []}}).encode(),
    json.dumps({"hitCount": 3, "resultList": {"result": []}}).encode(),
    json.dumps({"hitCount": 1, "resultList": {"result": [_record(1, pmcid=None)]}}).encode(),
    json.dumps({"hitCount": 1, "resultList": {"result": [_record(1, license="cc by-nc")]}}).encode(),
    json.dumps({"hitCount": 1, "resultList": {"result": [_record(1, license="cc by-nd")]}}).encode(),
    json.dumps({"hitCount": 1, "resultList": {"result": [_record(1, license="cc by-nc-sa")]}}).encode(),
    _body(_record(1), hitCount=-1),
    _body(_record(1), hitCount=True),
    _body(_record(1), hitCount=3, nextCursorMark=123),
    _body("not a record"),
    _body(_record(1, pmcid=["PMC0000001"])),
    _body(_record(1, pmcid="NOT_A_PMC")),
    _body(_record(1, journalInfo="bad")),
    _body(_record(1, journalInfo={"journal": "bad"})),
    _body(_record(1, journalInfo={"journal": {"title": 3}})),
    _body(_record(1, title=12345)),
    _body(_record(1, pubYear=2099)),
    _body(_record(1, doi="10.9999/fake.1\nopen  PMC0000009")),
    _body(_record(1, pmid="9000\t0001")),
    _body(_record(1, doi="10.9999/fake.1\x1b[2J")),
])
def test_malformed_response_exits_non_zero(serve, papers_root, capsys, body):
    serve(lambda url: body)
    code, out, err = _run(capsys, "fake topic", "--papers-root", str(papers_root))
    assert code == 2 and out == ""
    assert "unexpected response" in err


@pytest.mark.parametrize("pmcid", [None, ""])
def test_a_result_without_a_pmcid_is_named_as_such(serve, papers_root, capsys, pmcid):
    serve(lambda url: _body(_record(1, pmcid=pmcid)))
    code, out, err = _run(capsys, "fake topic", "--papers-root", str(papers_root))
    assert code == 2 and out == "" and "has no PMCID" in err


def test_journal_and_title_are_cleaned_to_one_line_of_text(serve, papers_root, capsys):
    serve(FakeEPMC([_record(1, journalInfo={"journal": {"title": "Invented &amp; <i>Fixture</i>\nJournal\x1b[31m"}},
                           title="FAKE <i>title</i> &amp;\nnumber\x00 1.")]))
    _, as_json, _ = _run(capsys, "fake topic", "--json", "--papers-root", str(papers_root))
    paper = json.loads(as_json)["papers"][0]
    assert paper["journal"] == "Invented & Fixture Journal[31m" and paper["title"] == "FAKE title & number 1."
    _, as_text, _ = _run(capsys, "fake topic", "--papers-root", str(papers_root))
    assert len(as_text.strip().splitlines()) == 4


def test_identifiers_are_trimmed_and_empty_ones_shown_as_missing(serve, papers_root, capsys):
    serve(FakeEPMC([_record(1, doi=" 10.9999/fake.1 ", pmid="", pubYear="2099\n")]))
    _, as_json, _ = _run(capsys, "fake topic", "--json", "--papers-root", str(papers_root))
    paper = json.loads(as_json)["papers"][0]
    assert (paper["doi"], paper["pmid"], paper["year"]) == ("10.9999/fake.1", None, "2099")


def test_a_page_longer_than_asked_is_cut_to_the_limit(serve, empty_root, capsys):
    serve(lambda url: _body(*[_record(n) for n in range(1, 5)]))
    code, out, _ = _run(capsys, "fake topic", "--limit", "2", "--json", "--papers-root", str(empty_root))
    result = json.loads(out)
    assert code == 0 and result["shown"] == 2
    assert [p["pmcid"] for p in result["papers"]] == ["PMC0000001", "PMC0000002"]


@pytest.mark.parametrize("topic", [
    "alpha) OR (beta", "alpha (beta", "alpha)", '"unclosed phrase', "alpha\\", '"a) OR (b" OR c)',
])
def test_a_topic_that_could_leave_its_parentheses_is_refused(serve, papers_root, capsys, topic):
    fake = serve(FakeEPMC([_record(1)]))
    code, out, err = _run(capsys, topic, "--papers-root", str(papers_root))
    assert code == 2 and out == "" and "the topic" in err
    assert fake.calls == []


@pytest.mark.parametrize("topic", [
    '"exact phrase" AND (alpha OR beta)', '"a ) inside quotes" OR x', 'say \\"hi\\"', "a\\(b", "TITLE:(a OR (b c))",
])
def test_paired_topic_syntax_is_sent_as_written(serve, papers_root, capsys, topic):
    fake = serve(FakeEPMC([_record(1)]))
    code, _, _ = _run(capsys, topic, "--papers-root", str(papers_root))
    assert code == 0 and fake.calls[0]["query"] == f"({topic}) AND {EXPECTED_FILTERS}"


def test_the_service_is_asked_with_a_plain_user_agent(https, papers_root, capsys):
    seen = https(_http("200 OK", json.dumps({"hitCount": 1, "resultList": {"result": [_record(1)]}}).encode()))
    code, out, _ = _run(capsys, "fake topic", "--json", "--papers-root", str(papers_root))
    assert code == 0 and json.loads(out)["papers"][0]["pmcid"] == "PMC0000001"
    assert seen[0] == ("https", "www.ebi.ac.uk") and seen[1][1]["User-Agent"] == catalogue.USER_AGENT


def test_a_redirect_is_not_followed(https, papers_root, capsys):
    seen = https(_http("302 Found", headers=[("Location", "http://127.0.0.1:9/elsewhere")]))
    code, out, err = _run(capsys, "fake topic", "--papers-root", str(papers_root))
    assert code == 2 and out == "" and "not followed" in err
    assert [s for s in seen if s[0] in ("http", "https")] == [("https", "www.ebi.ac.uk")]


def test_a_response_over_the_byte_cap_is_refused_unread(https, papers_root, capsys, monkeypatch):
    body = json.dumps({"hitCount": 1, "resultList": {"result": [_record(1)]}}).encode()
    raw = _http("200 OK", body)
    seen = https(raw)
    monkeypatch.setattr(paper_search, "MAX_RESPONSE_BYTES", len(body))
    code, _, _ = _run(capsys, "fake topic", "--papers-root", str(papers_root))
    assert code == 0
    monkeypatch.setattr(paper_search, "MAX_RESPONSE_BYTES", 100)
    code, out, err = _run(capsys, "fake topic", "--papers-root", str(papers_root))
    assert code == 2 and out == "" and "larger than 100 bytes" in err
    last = [s[1] for s in seen if s[0] == "body"][-1]
    assert len(body) > 200 and last.read_to < len(raw)


@pytest.mark.parametrize("limit, message", [
    ("0", "at least 1"), ("-1", "at least 1"), (str(paper_search.MAX_LIMIT + 1), f"at most {paper_search.MAX_LIMIT}"),
])
def test_a_limit_out_of_range_is_refused_before_any_request(serve, papers_root, capsys, limit, message):
    fake = serve(FakeEPMC([_record(1)]))
    code, out, err = _run(capsys, "fake topic", "--limit", limit, "--papers-root", str(papers_root))
    assert code == 2 and out == "" and message in err
    assert fake.calls == []


def test_the_largest_limit_is_accepted(serve, papers_root, capsys):
    serve(FakeEPMC([_record(1)]))
    code, _, _ = _run(capsys, "fake topic", "--limit", str(paper_search.MAX_LIMIT), "--papers-root", str(papers_root))
    assert code == 0


@pytest.mark.parametrize("limit", [True, 2.0, "2"])
def test_a_limit_that_is_not_a_whole_number_is_refused(serve, papers_root, limit):
    fake = serve(FakeEPMC([_record(1)]))
    with pytest.raises(paper_search.SearchError, match="whole number"):
        paper_search.search("fake topic", limit, papers_root)
    assert fake.calls == []


def test_missing_papers_root_is_refused(serve, tmp_path, capsys):
    fake = serve(FakeEPMC([_record(1)]))
    code, out, err = _run(capsys, "fake topic", "--papers-root", str(tmp_path / "absent"))
    assert code != 0 and out == "" and "papers root not found" in err
    assert fake.calls == []


@pytest.mark.parametrize("text", [
    "",
    "- a\n- b\n",
    "sets: {}\n",
    "sets:\n  one: fake\n",
    "sets:\n  one:\n    query: fake\n",
    "sets:\n  one:\n    query: fake\n    description: ''\n",
    "sets:\n  one:\n    query: 3\n    description: fake\n",
    "sets:\n  one:\n    query: fake\n    description: fake\n    extra: fake\n",
    "sets:\n  one:\n    query: fake\n    description: fake\nother: 1\n",
    "sets: [unclosed\n",
    "sets:\n  one:\n    query: 'alpha) OR (beta'\n    description: fake\n",
    "sets:\n  '   ':\n    query: fake\n    description: fake\n",
    "sets:\n  \"one\\ttwo\":\n    query: fake\n    description: fake\n",
    "sets:\n  \"one\\ntwo\":\n    query: fake\n    description: fake\n",
])
def test_bad_sets_file_is_refused(tmp_path, text):
    path = tmp_path / "priority_sets.yaml"
    path.write_text(text)
    with pytest.raises(paper_search.SearchError):
        paper_search.load_sets(path)


def test_a_sets_file_that_is_not_utf8_is_refused(tmp_path):
    path = tmp_path / "priority_sets.yaml"
    path.write_bytes(b"sets:\n  one:\n    query: \xff\xfe\n    description: fake\n")
    with pytest.raises(paper_search.SearchError, match="not UTF-8"):
        paper_search.load_sets(path)


def test_missing_sets_file_is_refused(tmp_path):
    with pytest.raises(paper_search.SearchError, match="not found"):
        paper_search.load_sets(tmp_path / "absent.yaml")


def test_bad_sets_file_fails_the_command(serve, papers_root, capsys, monkeypatch, tmp_path):
    bad = tmp_path / "priority_sets.yaml"
    bad.write_text("sets: {}\n")
    real = paper_search.load_sets
    monkeypatch.setattr(cli, "load_sets", lambda: real(bad))
    code, out, err = _run(capsys, "--list-sets")
    assert code != 0 and out == "" and "priority_sets.yaml" in err


def test_share_alike_and_non_commercial_variants_are_not_asked_for(serve, papers_root, capsys):
    fake = serve(FakeEPMC([_record(1, license="cc by"), _record(3, license="cc0")]))
    code, out, _ = _run(capsys, "fake topic", "--json", "--papers-root", str(papers_root))
    assert code == 0 and [p["licence"] for p in json.loads(out)["papers"]] == ["cc by", "cc0"]
    query = fake.calls[0]["query"]
    assert "-sa" not in query and "-nc" not in query and "-nd" not in query
    serve(FakeEPMC([_record(1, license="cc by-sa")]))
    code, out, err = _run(capsys, "fake topic", "--papers-root", str(papers_root))
    assert code == 2 and out == "" and "'cc by-sa'" in err


@pytest.mark.parametrize("journal, expected", [
    ("bioRxiv : the preprint server for biology", True),
    ("medRxiv", True),
    ("Research square", True),
    ("ArXiv", True),
    ("Invented Journal of Fixtures", False),
    ("Invented Research Square Review", False),
    ("Invented Preprint Server", True),
    (None, False),
])
def test_preprints_are_marked_by_journal(serve, papers_root, capsys, journal, expected):
    record = _record(1, journalInfo={"journal": {"title": journal}})
    serve(FakeEPMC([record]))
    _, as_json, _ = _run(capsys, "fake topic", "--json", "--papers-root", str(papers_root))
    assert json.loads(as_json)["papers"][0]["preprint"] is expected
    _, as_text, _ = _run(capsys, "fake topic", "--papers-root", str(papers_root))
    header, row = (re.split(r"  +", line) for line in as_text.strip().splitlines()[-2:])
    assert row[header.index("preprint")] == ("yes" if expected else "no")


def test_a_paper_with_a_preprint_of_its_own_is_not_a_preprint(serve, papers_root, capsys):
    link = {"commentCorrection": [{"source": "PPR", "id": "PPR0000001", "type": "Preprint in"}]}
    serve(FakeEPMC([_record(1, commentCorrectionList=link)]))
    _, out, _ = _run(capsys, "fake topic", "--json", "--papers-root", str(papers_root))
    assert json.loads(out)["papers"][0]["preprint"] is False


def test_results_are_requested_in_relevance_order_on_every_page(serve, papers_root, capsys, monkeypatch):
    monkeypatch.setattr(paper_search, "PAGE_SIZE", 2)
    fake = serve(FakeEPMC([_record(n) for n in range(1, 6)]))
    code, _, _ = _run(capsys, "fake topic", "--limit", "5", "--papers-root", str(papers_root))
    assert code == 0 and len(fake.calls) == 3
    assert [c["sort"] for c in fake.calls] == ["SCORE desc"] * 3
