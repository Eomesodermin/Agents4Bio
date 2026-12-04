"""KAN-182: ``a4b fetch-figures`` takes figure images from the PMC Cloud Service only, for open papers only, and
writes them outside any repository. No test touches the network; every name and byte here is invented."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import socket
from typing import Any
import urllib.error

import pytest

from a4b import figures, paper_text
from a4b.cli import main

PMCID = "PMC900000001"
BASE = figures.BASE
PREFIX = f"s3://{figures.BUCKET}/{PMCID}.2/"
IMAGES = {"plot_one.jpg": b"\xff\xd8 invented image one", "plot_two.png": b"\x89PNG invented image two"}
EXTRA = {"extra_table.xlsx": b"not a figure", "plot_one.gif": b"GIF89a thumbnail not named by the article"}
CHALLENGE = b"<!DOCTYPE html><html><head><title>Just a moment...</title></head><body>challenge</body></html>"


def _md5(body: bytes) -> str:
    return hashlib.md5(body).hexdigest()


def _xml(hrefs: tuple[str, ...] = ("plot_one.jpg", "plot_two")) -> bytes:
    figs = [f'<fig id="f1"><label>Figure 1</label><graphic xlink:href="{hrefs[0]}"/></fig>']
    figs += [f'<fig id="f{n}"><graphic xlink:href="{href}"/></fig>' for n, href in enumerate(hrefs[1:], start=2)]
    return ('<article xmlns:xlink="http://www.w3.org/1999/xlink"><body><p>Invented.</p>'
            + "".join(figs) + "</body></article>").encode()


def _listing(versions: tuple[int, ...]) -> bytes:
    keys = "".join(f"<Contents><Key>metadata/{PMCID}.{v}.json</Key></Contents>" for v in versions)
    return f'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">{keys}</ListBucketResult>'.encode()


def _service(xml: bytes | None = None, **meta_changes: Any) -> dict[str, bytes]:
    """Address -> reply for one invented paper whose latest version is 2."""
    xml = _xml() if xml is None else xml
    files = {**IMAGES, **EXTRA}
    meta = {"pmcid": PMCID, "version": 2, "is_pmc_openaccess": True, "license_code": "CC BY",
            "xml_url": f"{PREFIX}{PMCID}.2.xml?md5={_md5(xml)}",
            "media_urls": [f"{PREFIX}{name}?md5={_md5(body)}" for name, body in files.items()]}
    meta.update(meta_changes)
    replies = {f"{BASE}/?list-type=2&prefix=metadata/{PMCID}.&delimiter=/": _listing((1, 2)),
               f"{BASE}/metadata/{PMCID}.2.json": json.dumps(meta).encode(),
               f"{BASE}/{PMCID}.2/{PMCID}.2.xml": xml}
    replies.update({f"{BASE}/{PMCID}.2/{name}": body for name, body in files.items()})
    return replies


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("a test reached for the network")

    monkeypatch.setattr(paper_text, "_http_get", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(figures, "PAUSE_SECONDS", 0)


@pytest.fixture
def serve(monkeypatch: pytest.MonkeyPatch) -> Any:
    def install(replies: dict[str, bytes]) -> list[str]:
        asked: list[str] = []

        def get(url: str) -> bytes:
            asked.append(url)
            if url not in replies:
                raise urllib.error.HTTPError(url, 404, "Not Found", None, None)  # type: ignore[arg-type]
            return replies[url]

        monkeypatch.setattr(paper_text, "_http_get", get)
        return asked

    return install


def _written(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


def test_happy_path_writes_only_figure_images_and_prints_the_index(tmp_path: Path, serve: Any, capsys: pytest.CaptureFixture[str]) -> None:
    asked = serve(_service())
    out = tmp_path / "figs"
    assert main(["fetch-figures", PMCID, "--out", str(out)]) == 0
    captured = capsys.readouterr()
    index = json.loads(captured.out)
    assert index["figures"] == [{"label": "Figure 1", "files": ["plot_one.jpg"]}, {"label": "f2", "files": ["plot_two.png"]}]
    assert (index["pmcid"], index["version"], index["licence"]) == (PMCID, 2, "CC BY")
    assert index["licence_permits_reuse"] is True
    assert re.search(r"National Library of Medicine \(NLM\)\. NIH NLM NCBI PubMed Central .* was accessed on \d{4}-\d\d-\d\d from ", index["source"])
    assert captured.err == ""
    assert _written(out) == ["plot_one.jpg", "plot_two.png"]
    assert {name: (out / name).read_bytes() for name in IMAGES} == IMAGES
    assert len(asked) == len(set(asked)) == 5
    assert all(url.startswith(f"{BASE}/") for url in asked)


def test_a_second_run_downloads_no_image_again(tmp_path: Path, serve: Any) -> None:
    serve(_service())
    figures.fetch_figures(PMCID, tmp_path)
    asked = serve(_service())
    figures.fetch_figures(PMCID, tmp_path)
    assert not [url for url in asked if url.endswith((".jpg", ".png"))]


def test_a_different_file_already_there_is_not_overwritten(tmp_path: Path, serve: Any) -> None:
    serve(_service())
    (tmp_path / "plot_one.jpg").write_bytes(b"mine")
    with pytest.raises(figures.FigureError, match="not overwritten"):
        figures.fetch_figures(PMCID, tmp_path)
    assert (tmp_path / "plot_one.jpg").read_bytes() == b"mine"


@pytest.mark.parametrize("changes", [{"is_pmc_openaccess": False}, {"is_pmc_openaccess": None},
                                     {"is_pmc_openaccess": "false"}, {"is_pmc_openaccess": 1},
                                     {"is_pmc_openaccess": False, "license_code": "CC BY-NC"}])
def test_a_paper_the_service_does_not_list_as_open_access_is_refused(changes: dict, tmp_path: Path, serve: Any, capsys: pytest.CaptureFixture[str]) -> None:
    asked = serve(_service(**changes))
    out = tmp_path / "figs"
    assert main(["fetch-figures", PMCID, "--out", str(out)]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "PMC Open Access Subset" in captured.err
    assert len(asked) == 2 and not out.exists()


@pytest.mark.parametrize("code, shown", [("CC BY-NC", "CC BY-NC"), ("CC BY-ND", "CC BY-ND"), ("TDM", "TDM"),
                                         (None, "unknown"), ("", "unknown")])
def test_a_licence_that_does_not_permit_reuse_is_fetched_and_marked_for_reading_only(code: Any, shown: str, tmp_path: Path, serve: Any, capsys: pytest.CaptureFixture[str]) -> None:
    serve(_service(license_code=code))
    out = tmp_path / "figs"
    assert main(["fetch-figures", PMCID, "--out", str(out)]) == 0
    captured = capsys.readouterr()
    index = json.loads(captured.out)
    assert (index["licence"], index["licence_permits_reuse"]) == (shown, False)
    assert "for reading only and must not be copied into the repository or shared" in captured.err
    assert len(captured.err.splitlines()) == 1 and _written(out) == ["plot_one.jpg", "plot_two.png"]


def test_a_paper_whose_metadata_has_no_licence_field_is_fetched_with_licence_unknown(tmp_path: Path, serve: Any, capsys: pytest.CaptureFixture[str]) -> None:
    replies = _service()
    meta = json.loads(replies[f"{BASE}/metadata/{PMCID}.2.json"])
    del meta["license_code"]
    replies[f"{BASE}/metadata/{PMCID}.2.json"] = json.dumps(meta).encode()
    serve(replies)
    assert main(["fetch-figures", PMCID, "--out", str(tmp_path / "figs")]) == 0
    index = json.loads(capsys.readouterr().out)
    assert (index["licence"], index["licence_permits_reuse"]) == ("unknown", False)


@pytest.mark.parametrize("code, permits", [("CC0", True), ("CC BY", True), ("CC BY-SA", False)])
def test_a_reuse_licence_is_marked_as_permitting_reuse(code: str, permits: bool, tmp_path: Path, serve: Any) -> None:
    serve(_service(license_code=code))
    assert figures.fetch_figures(PMCID, tmp_path / "figs")["licence_permits_reuse"] is permits


def test_a_paper_the_service_does_not_list_is_refused(tmp_path: Path, serve: Any, capsys: pytest.CaptureFixture[str]) -> None:
    replies = _service()
    replies[f"{BASE}/?list-type=2&prefix=metadata/{PMCID}.&delimiter=/"] = _listing(())
    asked = serve(replies)
    assert main(["fetch-figures", PMCID, "--out", str(tmp_path / "figs")]) == 1
    assert "does not offer this paper" in capsys.readouterr().err
    assert len(asked) == 1


def test_an_out_folder_inside_a_git_repository_is_refused_before_any_request(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    out = tmp_path / "repo" / "a" / "figs"
    assert main(["fetch-figures", PMCID, "--out", str(out)]) == 1
    err = capsys.readouterr().err
    assert "inside a git repository" in err and "must not be committed" in err
    assert not out.exists()


@pytest.mark.parametrize("name", ["../escape.jpg", "sub/inner.jpg", ".hidden.jpg", "/abs.jpg"])
def test_a_file_name_that_would_leave_the_folder_is_refused_and_nothing_is_written(name: str, tmp_path: Path, serve: Any, capsys: pytest.CaptureFixture[str]) -> None:
    body = b"invented"
    replies = _service(xml=_xml((name,)))
    meta = json.loads(replies[f"{BASE}/metadata/{PMCID}.2.json"])
    meta["media_urls"].append(f"{PREFIX}{name}?md5={_md5(body)}")
    replies[f"{BASE}/metadata/{PMCID}.2.json"] = json.dumps(meta).encode()
    replies[f"{BASE}/{PMCID}.2/{name}"] = body
    asked = serve(replies)
    out = tmp_path / "deep" / "figs"
    assert main(["fetch-figures", PMCID, "--out", str(out)]) == 4
    assert "unsafe file name" in capsys.readouterr().err
    assert len(asked) == 3 and not out.exists()


def test_a_media_address_outside_the_paper_prefix_fails(tmp_path: Path, serve: Any) -> None:
    serve(_service(media_urls=[f"s3://another-bucket/{PMCID}.2/plot_one.jpg?md5={_md5(b'x')}"]))
    with pytest.raises(figures.FigureError, match="outside"):
        figures.fetch_figures(PMCID, tmp_path / "figs")
    assert not (tmp_path / "figs").exists()


def test_a_challenge_page_where_an_image_was_expected_fails_once_and_leaves_no_file(tmp_path: Path, serve: Any, capsys: pytest.CaptureFixture[str]) -> None:
    replies = _service()
    replies[f"{BASE}/{PMCID}.2/plot_one.jpg"] = CHALLENGE
    asked = serve(replies)
    out = tmp_path / "figs"
    assert main(["fetch-figures", PMCID, "--out", str(out)]) == 4
    captured = capsys.readouterr()
    assert captured.out == "" and "does not match its stated MD5" in captured.err and "not retried" in captured.err
    assert asked.count(f"{BASE}/{PMCID}.2/plot_one.jpg") == 1 and len(asked) == 4
    assert _written(out) == []


@pytest.mark.parametrize("which", ["listing", "metadata", "xml"])
def test_a_challenge_page_in_place_of_the_listing_metadata_or_xml_fails_once(which: str, tmp_path: Path, serve: Any, capsys: pytest.CaptureFixture[str]) -> None:
    replies = _service()
    url = {"listing": f"{BASE}/?list-type=2&prefix=metadata/{PMCID}.&delimiter=/",
           "metadata": f"{BASE}/metadata/{PMCID}.2.json", "xml": f"{BASE}/{PMCID}.2/{PMCID}.2.xml"}[which]
    replies[url] = CHALLENGE
    asked = serve(replies)
    out = tmp_path / "figs"
    assert main(["fetch-figures", PMCID, "--out", str(out)]) == 4
    assert "not retried" in capsys.readouterr().err
    assert asked.count(url) == 1 and asked[-1] == url and not out.exists()


def test_an_http_error_is_a_failure_that_is_not_retried(tmp_path: Path, serve: Any, capsys: pytest.CaptureFixture[str]) -> None:
    replies = _service()
    del replies[f"{BASE}/{PMCID}.2/plot_two.png"]
    asked = serve(replies)
    assert main(["fetch-figures", PMCID, "--out", str(tmp_path / "figs")]) == 4
    assert "HTTP 404" in capsys.readouterr().err
    assert asked.count(f"{BASE}/{PMCID}.2/plot_two.png") == 1


def test_a_figure_graphic_with_no_file_in_the_package_fails(tmp_path: Path, serve: Any) -> None:
    serve(_service(xml=_xml(("absent.jpg",))))
    with pytest.raises(figures.FigureError, match="matches 0 files"):
        figures.fetch_figures(PMCID, tmp_path / "figs")


def test_something_that_is_not_a_pmcid_exits_3_without_a_request(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["fetch-figures", "PMC12/../x", "--out", str(tmp_path / "figs")]) == 3
    assert "not a PMCID" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["--help"], [PMCID], [PMCID, "--out", "x", "--unknown"], [PMCID, "--out", ""],
                                  [PMCID, "--out", "  "], []])
def test_wrong_usage_and_help_exit_3_without_a_request(argv: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    try:
        code = main(["fetch-figures", *argv])
    except SystemExit as exc:
        code = exc.code
    assert code == 3 and _written(tmp_path) == []


def test_the_top_level_help_lists_the_command(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["--help"])
    assert "fetch-figures" in capsys.readouterr().out


def test_an_out_that_is_a_link_inside_a_git_repository_is_refused_before_any_request(tmp_path: Path) -> None:
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    (tmp_path / "outside").mkdir()
    link = tmp_path / "repo" / "figs_link"
    link.symlink_to(tmp_path / "outside")
    with pytest.raises(figures.FigureRefused, match="inside a git repository"):
        figures.fetch_figures(PMCID, link)
    assert _written(tmp_path / "outside") == []


def test_a_link_that_leads_into_a_git_repository_is_refused(tmp_path: Path) -> None:
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "repo")
    with pytest.raises(figures.FigureRefused, match="inside a git repository"):
        figures.fetch_figures(PMCID, link / "figs")


def test_a_symbolic_link_where_an_image_would_go_is_left_alone_and_nothing_is_downloaded(tmp_path: Path, serve: Any) -> None:
    asked = serve(_service())
    dangling = tmp_path / "plot_two.png"
    dangling.symlink_to(tmp_path / "nowhere")
    with pytest.raises(figures.FigureError, match="symbolic link"):
        figures.fetch_figures(PMCID, tmp_path)
    assert dangling.is_symlink() and os.readlink(dangling) == str(tmp_path / "nowhere")
    assert _written(tmp_path) == ["plot_two.png"] and len(asked) == 3


def test_a_conflict_on_a_later_file_is_found_before_any_image_is_downloaded(tmp_path: Path, serve: Any) -> None:
    asked = serve(_service())
    (tmp_path / "plot_two.png").write_bytes(b"mine")
    with pytest.raises(figures.FigureError, match="not overwritten"):
        figures.fetch_figures(PMCID, tmp_path)
    assert _written(tmp_path) == ["plot_two.png"] and len(asked) == 3


def _with_media(replies: dict[str, bytes], media: Any, **more: Any) -> dict[str, bytes]:
    meta = json.loads(replies[f"{BASE}/metadata/{PMCID}.2.json"])
    meta.update(media_urls=media, **more)
    replies[f"{BASE}/metadata/{PMCID}.2.json"] = json.dumps(meta).encode()
    return replies


def test_figure_names_that_differ_only_by_case_fail_and_nothing_is_written(tmp_path: Path, serve: Any, capsys: pytest.CaptureFixture[str]) -> None:
    media = [f"{PREFIX}{name}?md5={_md5(b'x')}" for name in ("Plot.jpg", "plot.jpg")]
    serve(_with_media(_service(xml=_xml(("Plot.jpg", "plot.jpg"))), media))
    out = tmp_path / "figs"
    assert main(["fetch-figures", PMCID, "--out", str(out)]) == 4
    assert "differ only by case" in capsys.readouterr().err and not out.exists()


def test_one_name_listed_twice_with_different_md5s_fails(tmp_path: Path, serve: Any, capsys: pytest.CaptureFixture[str]) -> None:
    media = [f"{PREFIX}plot_one.jpg?md5={_md5(b'other')}", f"{PREFIX}plot_one.jpg?md5={_md5(IMAGES['plot_one.jpg'])}"]
    serve(_with_media(_service(xml=_xml(("plot_one.jpg",))), media))
    assert main(["fetch-figures", PMCID, "--out", str(tmp_path / "figs")]) == 4
    assert "more than once with different MD5s" in capsys.readouterr().err


@pytest.mark.parametrize("media", [123, True, {"a": 1}])
def test_media_urls_of_the_wrong_type_is_a_clean_failure(media: Any, tmp_path: Path, serve: Any, capsys: pytest.CaptureFixture[str]) -> None:
    serve(_with_media(_service(), media))
    assert main(["fetch-figures", PMCID, "--out", str(tmp_path / "figs")]) == 4
    assert "not a string or list" in capsys.readouterr().err


def test_the_highest_version_is_chosen_by_number(tmp_path: Path, serve: Any) -> None:
    replies = _service()
    replies[f"{BASE}/?list-type=2&prefix=metadata/{PMCID}.&delimiter=/"] = _listing((2, 10))
    asked = serve(replies)
    with pytest.raises(figures.FigureError, match="HTTP 404"):
        figures.fetch_figures(PMCID, tmp_path / "figs")
    assert asked[-1] == f"{BASE}/metadata/{PMCID}.10.json"


def test_a_graphic_without_extension_that_matches_two_images_fails(tmp_path: Path, serve: Any) -> None:
    serve(_service(xml=_xml(("plot_one",))))
    with pytest.raises(figures.FigureError, match="matches 2 files"):
        figures.fetch_figures(PMCID, tmp_path / "figs")
    assert not (tmp_path / "figs").exists()


def test_a_figure_graphic_that_is_not_an_image_fails(tmp_path: Path, serve: Any) -> None:
    serve(_service(xml=_xml(("extra_table.xlsx",))))
    with pytest.raises(figures.FigureError, match="is not an image file"):
        figures.fetch_figures(PMCID, tmp_path / "figs")
    assert not (tmp_path / "figs").exists()


def test_metadata_about_another_paper_fails(tmp_path: Path, serve: Any) -> None:
    serve(_service(pmcid="PMC900000002"))
    with pytest.raises(figures.FigureError, match="not about this paper"):
        figures.fetch_figures(PMCID, tmp_path / "figs")


@pytest.mark.parametrize("xml_url", [f"{PREFIX}{PMCID}.1.xml?md5={'0' * 32}", f"{PREFIX}plot_one.jpg?md5={_md5(IMAGES['plot_one.jpg'])}", [], None])
def test_metadata_that_does_not_name_the_article_xml_of_this_version_fails(xml_url: Any, tmp_path: Path, serve: Any) -> None:
    asked = serve(_service(xml_url=xml_url))
    with pytest.raises(figures.FigureError, match="names no article XML"):
        figures.fetch_figures(PMCID, tmp_path / "figs")
    assert len(asked) == 2


def test_an_article_without_figures_fails_and_prints_no_index(tmp_path: Path, serve: Any, capsys: pytest.CaptureFixture[str]) -> None:
    serve(_service(xml=b"<article><body><p>No figures.</p></body></article>"))
    out = tmp_path / "figs"
    assert main(["fetch-figures", PMCID, "--out", str(out)]) == 4
    captured = capsys.readouterr()
    assert captured.out == "" and "names no figure image" in captured.err and not out.exists()
