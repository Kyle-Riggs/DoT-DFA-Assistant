"""Review Workbench over real HTTP on 127.0.0.1: rendering, actions, safety checks, and a full session."""

import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

import pytest
import yaml

from dfa_assistant.intake import RunRequest, register
from dfa_assistant.states import RunState
from dfa_assistant.store import RunStore
from dfa_assistant.truth import load_ground_truth
from dfa_assistant.workbench import make_server

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def manifest():
    with (ROOT / "fixtures" / "manifest.yaml").open(encoding="utf-8") as fh:
        return yaml.safe_load(fh)


class Client:
    def __init__(self, base, token):
        self.base, self.token = base, token

    def get(self, path, headers=None):
        req = urllib.request.Request(self.base + path, headers=headers or {})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.read(), r.headers.get("Content-Type")
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers.get("Content-Type")

    def post(self, path, token=True, headers=None, **fields):
        if token:
            fields["token"] = self.token
        data = urllib.parse.urlencode(fields).encode()
        req = urllib.request.Request(self.base + path, data=data, headers=headers or {})
        try:
            with urllib.request.urlopen(req) as r:  # follows the 303 back to the page
                return r.status, r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8")


def open_bench(tmp_path, manifest, fid):
    fx = next(f for f in manifest["fixtures"] if f["id"] == fid)
    db = tmp_path / "carrier.sqlite"
    with RunStore(db) as store:
        req = RunRequest(folder=ROOT / "fixtures" / fid, driver_class=fx["driver_class"],
                         medical_variance=fx["medical_variance"], evaluation_date="2026-06-15",
                         rule_set_path=ROOT / "rulesets" / "v1.yaml")
        run_id = register(store, req, today=date(2026, 6, 15))
        load_ground_truth(store, run_id, fx, as_candidates=True)
    server = make_server(db, run_id, reviewer="K. Riggs", report_dir=tmp_path / "reports")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address
    client = Client(f"http://{host}:{port}", server.RequestHandlerClass.wb.token)
    return server, client, db, run_id


@pytest.fixture
def bench(tmp_path, manifest):
    server, client, db, run_id = open_bench(tmp_path, manifest, "sc03-mixed-deficiencies")
    yield client, db, run_id, tmp_path
    server.shutdown()
    server.server_close()


def current_item(page):
    return re.search(r'name="item_id" value="([^"]+)"', page).group(1)


def test_binds_to_loopback_only(bench):
    client, *_ = bench
    assert client.base.startswith("http://127.0.0.1:")


def test_page_shows_the_first_value_beside_its_source_image(bench):
    client, db, run_id, _ = bench
    status, body, _ = client.get("/")
    page = body.decode()
    assert status == 200 and "DQ file review: sc03-mixed-deficiencies" in page
    assert "Confirm a value" in page and "annual-review.png" in page
    img = re.search(r"<img src='(/page/[^']+)'", page).group(1)
    status, png, ctype = client.get(img)
    assert status == 200 and ctype == "image/png" and png[:8] == b"\x89PNG\r\n\x1a\n"


def test_unreadable_files_are_offered_for_linking(bench):
    client, *_ = bench
    page = client.get("/")[1].decode()
    assert "Unreadable files" in page and "road-test.png" in page and "no_usable_text" in page


@pytest.mark.parametrize("path", ["/page/nope/1", "/page/../../etc/passwd", "/report", "/static/x.css"])
def test_unknown_paths_and_documents_are_404(bench, path):
    client, *_ = bench
    assert client.get(path)[0] == 404


def test_unreadable_document_image_is_not_served(bench):
    client, db, run_id, _ = bench
    with RunStore(db) as store:
        road = next(d for d in store.documents(run_id) if d.filename == "road-test.png")
    assert client.get(f"/page/{road.doc_id}/1")[0] == 404


def test_post_without_token_is_refused_and_changes_nothing(bench):
    client, db, run_id, _ = bench
    item = current_item(client.get("/")[1].decode())
    status, _ = client.post("/value", token=False, item_id=item, action="accept")
    assert status == 403
    with RunStore(db) as store:
        assert store.review_log(run_id) == []


def test_foreign_host_header_is_refused(bench):
    client, *_ = bench
    assert client.get("/", headers={"Host": "attacker.example"})[0] == 403
    assert client.post("/value", headers={"Host": "attacker.example"}, item_id="x", action="accept")[0] == 403


def test_reject_without_reason_shows_the_error_and_changes_nothing(bench):
    client, db, run_id, _ = bench
    item = current_item(client.get("/")[1].decode())
    status, page = client.post("/value", item_id=item, action="reject", reason="")
    assert status == 200 and "a reason is required" in page
    with RunStore(db) as store:
        assert store.review_log(run_id) == []


def test_full_review_session_through_the_browser(bench):
    client, db, run_id, tmp_path = bench
    page = client.get("/")[1].decode()
    # values: accept each in queue order
    while "Confirm a value" in page:
        status, page = client.post("/value", item_id=current_item(page), action="accept")
    assert "Review a finding" in page  # evaluation ran automatically
    # link the illegible road test while findings are in review: a new round starts
    with RunStore(db) as store:
        road = next(d for d in store.documents(run_id) if d.filename == "road-test.png")
    status, page = client.post("/link", doc_id=road.doc_id, rule_id="RS-03", reason="header reads Road Test")
    assert "linked to RS-03" in page and "round 2" in page
    # findings: reject RS-01 with a reason, accept everything else
    while "Review a finding" in page:
        item = current_item(page)
        if item.endswith("-RS-01"):
            status, page = client.post("/finding", item_id=item, action="reject", reason="filed in HR system")
        else:
            status, page = client.post("/finding", item_id=item, action="accept")
    assert "All findings reviewed" in page
    status, page = client.post("/finish")
    assert "Review finished" in page
    status, page = client.post("/export")
    assert "Exported" in page
    status, report, _ = client.get("/report")
    report = report.decode()
    assert status == 200 and "Rejected findings are not shown: 1" in report
    assert "Reviewer-linked: road-test.png" in report
    with RunStore(db) as store:
        assert store.current_state(run_id) is RunState.EXPORTED
        assert all(e["reviewer"] == "K. Riggs" for e in store.review_log(run_id))


def test_reviewer_name_is_required(tmp_path):
    with pytest.raises(ValueError, match="reviewer"):
        make_server(tmp_path / "x.sqlite", "run", reviewer=" ", report_dir=tmp_path)


def test_unreadable_files_are_announced_and_offered_where_the_reviewer_decides(bench):
    client, db, run_id, _ = bench
    page = client.get("/")[1].decode()
    # a notice under the header, visible before any scrolling, pointing at the table
    assert "1 file(s) could not be read: road-test.png" in page and "href='#unreadable'" in page
    assert page.index("could not be read: road-test.png") < page.index("Confirm a value")
    while "Confirm a value" in page:
        _, page = client.post("/value", item_id=current_item(page), action="accept")
    # first finding is a missing item: the card offers linking an unreadable file to it
    assert "Is one of the unreadable files this item?" in page
    assert page.index("Is one of the unreadable files this item?") < page.index("Reject the finding")
    with RunStore(db) as store:
        road = next(d for d in store.documents(run_id) if d.filename == "road-test.png")
    item = current_item(page)
    rule_id = re.search(r"-r\d+-(RS-\d+)$", item).group(1)
    status, page = client.post("/link", doc_id=road.doc_id, rule_id=rule_id, reason="looks like it")
    assert f"linked to {rule_id}" in page and "could not be read: road-test.png" not in page  # notice gone


def test_an_unreadable_file_finding_offers_a_link_beside_accept(tmp_path, manifest):
    server, client, db, run_id = open_bench(tmp_path, manifest, "deg-unreadable-files")
    try:
        page = client.get("/")[1].decode()
        while "Confirm a value" in page:
            _, page = client.post("/value", item_id=current_item(page), action="accept")
        while "Review a finding" in page and "unreadable file: unreadable" not in page and "outcome <b>unreadable" not in page:
            _, page = client.post("/finding", item_id=current_item(page), action="accept")
        assert "Is this file a required item?" in page and "Link file to item" in page
    finally:
        server.shutdown()
        server.server_close()
