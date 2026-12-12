"""Self Serve login (auth.py) and ESAM XML pasted as an escaped string."""
import base64
import json
import logging
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import auth  # noqa: E402
import config  # noqa: E402

ORIGIN = "https://tvplus-self-serve-dev.samsungcloud.tv"


def jwt(exp_offset=3600, **claims):
    def b64(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    payload = {"userId": 5, "knoxId": "piyush.ks", "exp": int(time.time()) + exp_offset, **claims}
    return f"{b64({'typ': 'JWT', 'alg': 'HS256'})}.{b64(payload)}.signature"


class FakeResponse:
    def __init__(self, status, body="", headers=None):
        self.status_code, self.text, self.headers = status, body, headers or {}


@pytest.fixture()
def portal(monkeypatch, tmp_path):
    """A stub Self Serve portal; `calls` records what it was sent."""
    monkeypatch.setattr(config, "SERVER_DATA_DIR", tmp_path / "none")
    for k in ("AUTH_REQUIRED", "SELFSERVE_BASE_URL", "TRANSCODER_PUBLIC_ORIGIN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("TRANSCODER_ENV", "dev")
    monkeypatch.setenv("TRANSCODER_DATA_DIR", str(tmp_path))
    config.reset_settings()
    auth.clear_cache()
    state = {"answer": FakeResponse(200, json.dumps({"UserData": {"userId": 5, "knoxId": "piyush.ks"},
                                                     "Status": "Pass"})), "calls": []}
    import requests

    def post(url, data=None, timeout=None, allow_redirects=True, headers=None):
        state["calls"].append({"url": url, "headers": headers, "redirects": allow_redirects})
        a = state["answer"]
        if isinstance(a, Exception):
            raise a
        return a
    monkeypatch.setattr(requests, "post", post)
    yield state
    config.reset_settings()
    auth.clear_cache()


def req(client, method, path, cookie, headers=None):
    """A request carrying `cookie` ("a=1; cnamet=..."), as a browser would send it."""
    client._cookies.clear()
    for part in cookie.split(";"):
        name, _, value = part.strip().partition("=")
        if name:
            client.set_cookie(name, value)
    return getattr(client, method)(path, headers=headers or {})


@pytest.fixture()
def client(portal):
    from flask import Flask, jsonify
    app = Flask(__name__)
    auth.install(app)

    @app.route("/api/jobs", methods=["GET", "POST"])
    def jobs():
        return jsonify({"ok": True})

    @app.route("/api/health")
    def health():
        return jsonify({"status": "ok"})
    return app.test_client()


def test_valid_login_is_asked_once_with_the_portal_headers(client, portal):
    token = jwt()
    r = req(client, "get", "/api/auth/verify", f"other=1; cnamet={token}")
    assert r.status_code == 200 and r.headers["X-Transcoder-User"] == "piyush.ks"
    call = portal["calls"][0]
    assert call["url"] == f"{ORIGIN}/selfserve/v1/auth/isAuthenticated"
    assert call["headers"]["X-Access-Token"] == token
    assert call["headers"]["Cookie"] == f"cnamet={token}"
    assert call["headers"]["Menu"] == "Login" and call["redirects"] is False
    for _ in range(5):
        assert req(client, "get", "/api/jobs", f"cnamet={token}").status_code == 200
    assert len(portal["calls"]) == 1          # cached until the token's exp


def test_no_cookie_is_refused_with_the_login_url(client, portal):
    r = client.get("/api/jobs")
    assert r.status_code == 401
    assert r.get_json()["login_url"] == f"{ORIGIN}/"
    assert r.headers["X-Login-URL"] == f"{ORIGIN}/"
    assert portal["calls"] == []


@pytest.mark.parametrize("answer", [
    FakeResponse(403, "denied"), FakeResponse(401), FakeResponse(400, "bad token"),
    FakeResponse(302, headers={"Location": "/login"}),
    FakeResponse(200, json.dumps({"Status": "Fail"})), FakeResponse(200, "not json"),
])
def test_invalid_login_is_refused(client, portal, answer):
    portal["answer"] = answer
    r = req(client, "get", "/api/jobs", f"cnamet={jwt()}")
    assert r.status_code == 401 and r.get_json()["login_url"] == f"{ORIGIN}/"
    assert req(client, "get", "/api/auth/verify", f"cnamet={jwt()}").status_code == 401


def test_expired_token_is_refused_without_asking(client, portal):
    r = req(client, "get", "/api/jobs", f"cnamet={jwt(exp_offset=-10)}")
    assert r.status_code == 401 and portal["calls"] == []


def test_portal_down_lets_nobody_in_and_is_not_remembered(client, portal):
    import requests
    portal["answer"] = requests.ConnectionError("down")
    token = jwt()
    assert req(client, "get", "/api/jobs", f"cnamet={token}").status_code == 503
    assert req(client, "get", "/api/auth/verify", f"cnamet={token}").status_code == 403
    portal["answer"] = FakeResponse(200, json.dumps({"Status": "Pass", "UserData": {"knoxId": "a"}}))
    assert req(client, "get", "/api/jobs", f"cnamet={token}").status_code == 200


def test_health_stays_open_and_cross_site_posts_are_refused(client, portal):
    assert client.get("/api/health").status_code == 200
    token = jwt()
    r = req(client, "post", "/api/jobs", f"cnamet={token}", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = req(client, "post", "/api/jobs", f"cnamet={token}", headers={"Origin": ORIGIN})
    assert r.status_code == 200


def test_token_is_never_logged(client, portal, caplog):
    portal["answer"] = FakeResponse(403)
    token = jwt()
    with caplog.at_level(logging.DEBUG):
        req(client, "get", "/api/jobs", f"cnamet={token}")
    assert token not in caplog.text and token.split(".")[1] not in caplog.text


def test_local_needs_no_login(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "SERVER_DATA_DIR", tmp_path / "none")
    monkeypatch.setenv("TRANSCODER_ENV", "local")
    monkeypatch.delenv("AUTH_REQUIRED", raising=False)
    config.reset_settings()
    try:
        assert auth.verify(None).allowed
    finally:
        config.reset_settings()


# ---------------------------------------------------------------------------------- ESAM ---
BREAKS = [602.90, 1152.79, 1617.12, 2100.10, 2570.37]


def _clean_scc():
    parts = ['<?xml version=\'1.0\' encoding=\'utf8\'?>',
             '<SignalProcessingNotification xmlns="urn:cablelabs:iptvservices:esam:xsd:signal:1" '
             'xmlns:sig="urn:cablelabs:md:xsd:signaling:3.0" '
             'xmlns:common="urn:cablelabs:iptvservices:esam:xsd:common:1" '
             'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" acquisitionPointIdentity="ExampleESAM">',
             '  <common:BatchInfo batchId="1">', '    <common:Source xsi:type="content:MovieType" />',
             '  </common:BatchInfo>']
    for n, t in enumerate(BREAKS):
        out, back = 2 * n + 1, 2 * n + 2
        parts += [
            '<!--CUE-OUT-->',
            f'<ResponseSignal acquisitionPointIdentity="ExampleESAM" acquisitionSignalID="{out}" '
            f'signalPointID="{t:.2f}" action="create">',
            f'    <sig:NPTPoint nptPoint="{t:.2f}" />',
            '  <sig:SCTE35PointDescriptor spliceCommandType="06">',
            f'      <sig:SegmentationDescriptorInfo segmentEventId="{n + 1}" segmentTypeId="52" '
            f'upidType="09" upid="{out}" duration="PT0S" segmentNumber="{n + 1}" segmentsExpected="01" />',
            '    </sig:SCTE35PointDescriptor>', '  </ResponseSignal>',
            f'<ConditioningInfo acquisitionSignalIDRef="{out}" startOffset="PT{int(t)}S" duration="PT0S" />',
            '<!--CUE-IN-->',
            f'<ResponseSignal acquisitionPointIdentity="ExampleESAM" acquisitionSignalID="{back}" '
            f'signalPointID="{t:.2f}" action="create">',
            f'    <sig:NPTPoint nptPoint="{t:.2f}" />',
            '  <sig:SCTE35PointDescriptor spliceCommandType="06">',
            f'      <sig:SegmentationDescriptorInfo segmentEventId="{n + 1}" segmentTypeId="53" '
            f'upidType="09" upid="{back}" />',
            '    </sig:SCTE35PointDescriptor>', '  </ResponseSignal>']
    parts.append('</SignalProcessingNotification>')
    return "\n".join(parts) + "\n"


def _escaped(xml):
    """The XML as it was pasted in the report: newlines as \\n and quotes as \\"."""
    return xml.replace("\n", "\\n").replace('"', '\\"')


def test_escaped_scc_as_pasted_is_read():
    from esam_processor import parse_esam_scc_xml, prepare_esam_events, scc_problem
    raw = _escaped(_clean_scc())
    assert '\\"' in raw and "\\n" in raw
    events = parse_esam_scc_xml(raw)
    assert len(events) == 10
    assert scc_problem(raw) == ""
    unique = prepare_esam_events(events, [(0.0, 3000.0)], 25)
    assert [round(e["npt"], 2) for e in unique] == BREAKS        # CUE-INs at the same NPT dropped
    assert all(e["segmentTypeId"] == "52" and e["duration"] == 0.0 for e in unique)
    # Wrapped in quotes too (copied from JSON).
    assert len(parse_esam_scc_xml('"' + raw + '"')) == 10


def test_clean_scc_and_mcc_any_namespace():
    from esam_processor import normalize_xml_input, parse_esam_scc_xml, parse_mcc_xml_asset_tags
    clean = _clean_scc()
    assert normalize_xml_input(clean) == clean.strip()
    assert len(parse_esam_scc_xml(clean)) == 10
    mcc = ('<ManifestConfirmConditionNotification xmlns="urn:example:other">'
           '<ManifestResponse acquisitionSignalID="1"><SegmentModify><Tag value="#EXT-X-ASSET:CAID=0x01"/>'
           '</SegmentModify></ManifestResponse></ManifestConfirmConditionNotification>')
    assert parse_mcc_xml_asset_tags(_escaped(mcc)) == {"1": "#EXT-X-ASSET:CAID=0x01"}


def test_unusable_scc_is_explained():
    from esam_processor import mcc_problem, scc_problem
    assert "cannot be read" in scc_problem("<SignalProcessingNotification")
    assert "no ResponseSignal" in scc_problem("<SignalProcessingNotification/>")
    assert mcc_problem("") == "" and "cannot be read" in mcc_problem("<x")


def test_markers_land_on_cue_boundaries(tmp_path):
    from esam_processor import process_esam_on_output, parse_esam_scc_xml, prepare_esam_events
    lines = ["#EXTM3U\n", "#EXT-X-TARGETDURATION:6\n"]
    t, starts = 0.0, []
    while t < 2600:
        nxt = min([b for b in BREAKS if b > t + 0.01] + [t + 6.0])
        starts.append(t)
        lines += [f"#EXTINF:{nxt - t:.6f},\n", f"seg{len(starts)}.ts\n"]
        t = nxt
    lines.append("#EXT-X-ENDLIST\n")
    (tmp_path / "variant_720p.m3u8").write_text("".join(lines))
    (tmp_path / "master.m3u8").write_text("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nvariant_720p.m3u8\n")
    events = prepare_esam_events(parse_esam_scc_xml(_escaped(_clean_scc())), [(0.0, 3000.0)], 25)
    process_esam_on_output(str(tmp_path), events)
    out = (tmp_path / "variant_720p.m3u8").read_text().splitlines()
    assert out.count("#EXT-X-CUE-OUT:0") == 5 and out.count("#EXT-X-CUE-IN") == 5
    for b in BREAKS:                       # each pair sits right before the segment starting at b
        k = min(range(len(starts)), key=lambda i: abs(starts[i] - b))
        seg = out.index(f"seg{k + 1}.ts")
        assert out[seg - 3:seg - 1] == ["#EXT-X-CUE-OUT:0", "#EXT-X-CUE-IN"]
