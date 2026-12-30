import base64
import json
from unittest.mock import MagicMock, patch

import pytest
import requests

from protocols import blur_image as mod

WEBHOOK = "https://example.com/webhook"


def _response(status_code=200, json_payload=None, raise_exc=None):
    resp = MagicMock()
    resp.status_code = status_code
    if json_payload is not None:
        resp.json.return_value = json_payload
    if raise_exc is not None:
        resp.raise_for_status.side_effect = raise_exc
    return resp


def _blur_ok(content=b"blurred"):
    b64 = base64.b64encode(content).decode("ascii")
    return _response(200, {"blur": {"base64": b64}})


def _process(monkeypatch, incoming, responses, payload=None, **env):
    """Run process_request with mocked HTTP calls and a clean blur environment."""
    for name in (
        "BLUR_URL",
        "BLUR_API_TOKEN",
        "BLUR_PLATES",
        "BLUR_FACES",
        "BLUR_SEND",
        "BLUR_LOGO",
        "BLUR_LOGO_TEXT",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("WEBHOOK_URL", WEBHOOK)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with patch("protocols.blur_image.requests.post", side_effect=responses) as post:
        result = mod.process_request(payload or {"data": {"results": []}}, incoming)
    return result, post


@pytest.mark.unit
@pytest.mark.parametrize(
    "incoming,message",
    [
        (None, "No files uploaded."),
        ({"other": b"1"}, "No file uploaded."),
        ({"video": b"1"}, "No file uploaded."),
    ],
)
def test_missing_image_returns_400(monkeypatch, incoming, message):
    (msg, status), post = _process(monkeypatch, incoming, [])
    assert (msg, status) == (message, 400)
    post.assert_not_called()


@pytest.mark.unit
def test_missing_webhook_url_returns_500(monkeypatch):
    monkeypatch.delenv("WEBHOOK_URL", raising=False)
    msg, status = mod.process_request({}, {"upload": b"raw"})
    assert (msg, status) == ("WEBHOOK_URL not configured.", 500)


@pytest.mark.unit
@pytest.mark.parametrize(
    "env",
    [
        {"BLUR_PLATES": "11"},
        {"BLUR_FACES": "abc"},
        {"BLUR_PLATES": "0", "BLUR_FACES": "0"},  # nothing would be blurred
        {"BLUR_SEND": "everything"},
        {"BLUR_LOGO": "/nonexistent/logo.png"},
    ],
)
def test_invalid_config_returns_500_without_calling_apis(monkeypatch, env):
    (_, status), post = _process(monkeypatch, {"upload": b"raw"}, [], **env)
    assert status == 500
    post.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize(
    "token,headers", [("secret", {"Authorization": "Token secret"}), (None, None)]
)
def test_blur_and_forward_success(monkeypatch, token, headers):
    env = {"BLUR_URL": "http://localhost:8001/v1/blur"}
    if token:
        env["BLUR_API_TOKEN"] = token
    payload = {"data": {"results": [{"plate": "ABC1234"}]}}

    (msg, status), post = _process(
        monkeypatch,
        {"upload": b"original"},
        [_blur_ok(b"blurred"), _response(201)],
        payload,
        **env,
    )

    assert (msg, status) == ("Request was successful", 201)
    blur_call, webhook_call = post.call_args_list
    assert blur_call.args[0] == "http://localhost:8001/v1/blur"
    assert blur_call.kwargs["headers"] == headers
    # Defaults: plates only, and no logo so the area is only blurred.
    assert blur_call.kwargs["data"] == {"plates": 10, "faces": -1, "logo": ""}
    assert webhook_call.args[0] == WEBHOOK
    assert json.loads(webhook_call.kwargs["data"]["json"]) == payload
    files = webhook_call.kwargs["files"]
    assert list(files) == ["upload"]
    assert files["upload"][1].read() == b"blurred"


@pytest.mark.unit
@pytest.mark.parametrize(
    "blur_result,expected_status",
    [
        (_response(500, raise_exc=requests.exceptions.HTTPError("boom")), 500),
        (requests.exceptions.ConnectionError("unreachable"), 503),
        (_response(200, {"results": []}), 502),  # no `blur.base64`
        (_response(200, {"blur": {"base64": "!!!!"}}), 502),  # invalid base64
    ],
)
def test_blur_failure_forwards_nothing(monkeypatch, blur_result, expected_status):
    (_, status), post = _process(monkeypatch, {"upload": b"original"}, [blur_result])
    assert status == expected_status
    assert post.call_count == 1  # the unblurred image never reaches the webhook


@pytest.mark.unit
def test_webhook_failure_returns_error(monkeypatch):
    (_, status), _ = _process(
        monkeypatch,
        {"upload": b"original"},
        [_blur_ok(), requests.exceptions.ConnectionError("down")],
    )
    assert status == 503


@pytest.mark.unit
@pytest.mark.parametrize("redirect_status", [301, 302, 303, 307, 308])
def test_webhook_redirect_is_not_a_success(monkeypatch, redirect_status):
    (_, status), post = _process(
        monkeypatch,
        {"upload": b"original"},
        [_blur_ok(), _response(redirect_status)],
    )
    assert status == 502
    assert post.call_args.kwargs["allow_redirects"] is False


@pytest.mark.unit
def test_stream_image_fields_are_blurred_and_keep_names(monkeypatch):
    incoming = {
        "original": b"o",
        "vehicle": b"v",
        "plate_img_2": b"p",
        "padded_plate": b"pp",
        "video": b"x",
    }
    blurred = [_blur_ok(b"b1"), _blur_ok(b"b2"), _blur_ok(b"b3"), _blur_ok(b"b4")]
    responses = [*blurred, _response(200)]

    (_, status), post = _process(monkeypatch, incoming, responses)

    assert status == 200
    assert post.call_count == 5  # 4 images blurred (video ignored) + 1 forward
    files = post.call_args_list[-1].kwargs["files"]
    assert [(name, files[name][1].read()) for name in files] == [
        ("original", b"b1"),
        ("vehicle", b"b2"),
        ("plate_img_2", b"b3"),
        ("padded_plate", b"b4"),
    ]


@pytest.mark.unit
def test_failure_on_a_later_image_forwards_nothing(monkeypatch):
    failing = _response(500, raise_exc=requests.exceptions.HTTPError("boom"))
    (_, status), post = _process(
        monkeypatch, {"original": b"o", "plate_img": b"p"}, [_blur_ok(), failing]
    )
    assert status == 500
    assert post.call_count == 2  # no forward after the failed blur


@pytest.mark.unit
def test_send_both_adds_unblurred_copy(monkeypatch):
    (_, status), post = _process(
        monkeypatch,
        {"upload": b"orig"},
        [_blur_ok(b"blurred"), _response(200)],
        BLUR_SEND="both",
    )
    files = post.call_args_list[-1].kwargs["files"]
    assert status == 200
    assert files["upload"][1].read() == b"blurred"
    assert files["upload_unblurred"][1].read() == b"orig"


@pytest.mark.unit
def test_send_original_skips_blur_api(monkeypatch):
    (_, status), post = _process(
        monkeypatch, {"upload": b"orig"}, [_response(200)], BLUR_SEND="original"
    )
    assert status == 200
    assert post.call_count == 1
    assert post.call_args.args[0] == WEBHOOK
    assert post.call_args.kwargs["files"]["upload"][1].read() == b"orig"


@pytest.mark.unit
def test_logo_text_is_sent_as_logo_file(monkeypatch):
    (_, status), post = _process(
        monkeypatch,
        {"upload": b"orig"},
        [_blur_ok(), _response(200)],
        BLUR_LOGO_TEXT="my text",
    )
    blur_call = post.call_args_list[0]
    assert status == 200
    assert blur_call.kwargs["files"]["logo"][1].read().startswith(b"\x89PNG")
    assert "logo" not in blur_call.kwargs["data"]


PLATE_MODE_RESULTS = [
    {
        "plate": text,
        "candidates": [{"plate": f"{text}X", "score": 0.5}],
        "vehicle": {"type": "Sedan"},
    }
    for text in ("ABC1234", "DEF5678")
]
VEHICLE_MODE_RESULTS = [
    {
        "plate": {
            "score": 0.9,
            "props": {
                "plate": [{"value": text}, {"value": f"{text}X"}],
                "region": [{"value": "br"}],
            },
        },
        "vehicle": {"type": "Sedan"},
    }
    for text in ("ABC1234", "DEF5678")
]


@pytest.mark.unit
@pytest.mark.parametrize("results", [PLATE_MODE_RESULTS, VEHICLE_MODE_RESULTS])
@pytest.mark.parametrize("webhook_status", [200, 500])
def test_logs_contain_no_plate_text(monkeypatch, caplog, results, webhook_status):
    failure = None
    if webhook_status == 500:
        failure = requests.exceptions.HTTPError("boom")
    caplog.set_level("INFO")

    _process(
        monkeypatch,
        {"upload": b"o"},
        [_blur_ok(), _response(webhook_status, raise_exc=failure)],
        {"data": {"results": results}},
    )

    assert caplog.text
    assert "ABC1234" not in caplog.text
    assert "DEF5678" not in caplog.text
