import base64
import binascii
import json
import logging
import os
import re
from io import BytesIO
from typing import Any

import requests
from PIL import Image, ImageDraw, ImageFont

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)

DEFAULT_BLUR_URL = "https://blur.platerecognizer.com/v1/blur"
# Blur API values: -1 skips detection, 0 does not blur, 1-10 sets the intensity.
# https://guides.platerecognizer.com/docs/other-apps/blur/configuration#plates
DEFAULT_BLUR_PLATES = 10
DEFAULT_BLUR_FACES = -1
DEFAULT_BLUR_TIMEOUT = 30
DEFAULT_WEBHOOK_TIMEOUT = 10
SEND_MODES = ("blurred", "original", "both")
DEFAULT_SEND_MODE = "blurred"
# Image fields Stream/Snapshot webhooks use: `upload` when a single image is sent,
# otherwise one field per image type (`plate_img_<n>` with several plates).
IMAGE_FIELD_PATTERN = re.compile(r"^(upload|original|vehicle|plate_img(_\d+)?)$")


def _extract_plate(json_data: dict[str, Any]) -> str:
    """Extract plate text from supported Stream/Snapshot webhook payloads for logging."""
    data_results = json_data.get("data", {}).get("results")
    if not data_results:
        return "Unknown"

    first = data_results[0]
    plate_data = first.get("plate")
    if isinstance(plate_data, dict):
        plate_list = plate_data.get("props", {}).get("plate")
        if plate_list and isinstance(plate_list[0], dict):
            return plate_list[0].get("value") or "Unknown"
        return "Unknown"
    return plate_data or "Unknown"


def _get_timeout(env_name: str, default: int) -> int:
    raw = os.getenv(env_name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError as err:
        raise ValueError(f"{env_name} must be a positive integer.") from err
    if value <= 0:
        raise ValueError(f"{env_name} must be a positive integer.")
    return value


def _get_intensity(env_name: str, default: int) -> int:
    raw = os.getenv(env_name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError as err:
        raise ValueError(f"{env_name} must be an integer between -1 and 10.") from err
    if not -1 <= value <= 10:
        raise ValueError(f"{env_name} must be an integer between -1 and 10.")
    return value


def get_blur_params() -> dict[str, int]:
    """Build `plates` and `faces` parameters for the Plate Recognizer Blur API."""
    plates = _get_intensity("BLUR_PLATES", DEFAULT_BLUR_PLATES)
    faces = _get_intensity("BLUR_FACES", DEFAULT_BLUR_FACES)
    if plates < 1 and faces < 1:
        # Forwarding an image where nothing was blurred would defeat the purpose.
        raise ValueError(
            "Set BLUR_PLATES or BLUR_FACES to a value from 1 to 10, "
            "otherwise no image content is blurred."
        )
    return {"plates": plates, "faces": faces}


def _render_logo_text(text: str) -> bytes:
    """Render `text` as a white-on-black PNG to cover the blurred area."""
    width, height = 600, 200
    image = Image.new("RGB", (width, height), "black")
    draw = ImageDraw.Draw(image)
    size = 120
    font = ImageFont.load_default(size=size)
    # Shrink the font until the text fits the image with some margin.
    while size > 10:
        left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
        if right - left <= width * 0.9 and bottom - top <= height * 0.8:
            break
        size -= 5
        font = ImageFont.load_default(size=size)
    draw.text(
        ((width - (right - left)) / 2 - left, (height - (bottom - top)) / 2 - top),
        text,
        fill="white",
        font=font,
    )
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def get_logo() -> bytes | None:
    """Return the optional logo image sent to the Blur API, or None for no logo.

    BLUR_LOGO (path to an image file) takes precedence over BLUR_LOGO_TEXT.
    """
    logo_path = os.getenv("BLUR_LOGO", "").strip()
    if logo_path:
        try:
            with open(logo_path, "rb") as file:
                return file.read()
        except OSError as err:
            raise ValueError(f"BLUR_LOGO file cannot be read: {err}") from err

    logo_text = os.getenv("BLUR_LOGO_TEXT", "").strip()
    if logo_text:
        return _render_logo_text(logo_text)
    return None


def get_send_mode() -> str:
    """Return which images are forwarded: `blurred`, `original` or `both`."""
    mode = os.getenv("BLUR_SEND", DEFAULT_SEND_MODE).strip().lower()
    if not mode:
        return DEFAULT_SEND_MODE
    if mode not in SEND_MODES:
        raise ValueError(f"BLUR_SEND must be one of: {', '.join(SEND_MODES)}.")
    return mode


def blur_image(
    image_data: bytes,
    blur_url: str,
    blur_params: dict[str, int],
    api_token: str | None = None,
    timeout: int = DEFAULT_BLUR_TIMEOUT,
    logo: bytes | None = None,
) -> tuple[bytes | None, tuple[str, int] | None]:
    """Call the Plate Recognizer Blur API and return decoded blurred image bytes."""
    headers = {"Authorization": f"Token {api_token}"} if api_token else None
    files = {"upload": ("upload.jpg", BytesIO(image_data), "image/jpeg")}
    data: dict[str, Any] = dict(blur_params)
    if logo:
        files["logo"] = ("logo.png", BytesIO(logo), "image/png")
    else:
        # An empty `logo` disables the default logo so the area is only blurred.
        data["logo"] = ""

    response = None
    try:
        response = requests.post(
            blur_url, headers=headers, files=files, data=data, timeout=timeout
        )
        response.raise_for_status()
    except requests.exceptions.RequestException as err:
        status_code = response.status_code if response is not None else 503
        logging.error(f"Error calling Blur API: {err}")
        return None, (f"Failed to blur image: {err}", status_code)

    try:
        payload = response.json()
    except ValueError as err:
        logging.error(f"Invalid JSON response from Blur API: {err}")
        return None, ("Invalid JSON response from Blur API.", 502)

    blur_data = payload.get("blur")
    if not isinstance(blur_data, dict) or not blur_data.get("base64"):
        logging.error(
            "Blur API response missing 'blur.base64'. "
            "Ensure blurring is enabled on the target server."
        )
        return None, ("Blur API response missing blurred image data.", 502)

    try:
        # validate=True rejects invalid characters instead of silently dropping them.
        decoded = base64.b64decode(blur_data["base64"], validate=True)
        if not decoded:
            raise ValueError("empty image")
    except (binascii.Error, ValueError, TypeError) as err:
        logging.error(f"Failed to decode base64 blurred image: {err}")
        return None, ("Failed to decode blurred image from Blur API.", 502)
    return decoded, None


def _build_forward_files(
    all_files: dict[str, bytes],
    image_fields: list[str],
    send_mode: str,
    **blur_kwargs: Any,
) -> tuple[dict[str, tuple[str, BytesIO, str]], tuple[str, int] | None]:
    """Build the multipart files to forward, keeping the incoming field names.

    `both` adds the unmodified image under `<field>_unblurred`. Returns an error as
    soon as one image cannot be blurred, so nothing is forwarded.
    """
    files: dict[str, tuple[str, BytesIO, str]] = {}
    for name in image_fields:
        original = all_files[name]
        if send_mode == "original":
            files[name] = (f"{name}.jpg", BytesIO(original), "image/jpeg")
            continue

        blurred, error = blur_image(original, **blur_kwargs)
        if error is not None or blurred is None:
            return {}, error or ("Failed to blur image.", 502)
        files[name] = (f"{name}.jpg", BytesIO(blurred), "image/jpeg")
        if send_mode == "both":
            files[f"{name}_unblurred"] = (
                f"{name}_unblurred.jpg",
                BytesIO(original),
                "image/jpeg",
            )
    return files, None


def process_request(
    json_data: dict[str, Any], all_files: dict[str, bytes] | None = None
) -> tuple[str, int]:
    if not all_files:
        logging.error("No files uploaded.")
        return "No files uploaded.", 400

    image_fields = [
        name
        for name, content in all_files.items()
        if content and IMAGE_FIELD_PATTERN.match(name)
    ]
    if not image_fields:
        logging.error("No file uploaded.")
        return "No file uploaded.", 400

    webhook_url = os.getenv("WEBHOOK_URL", "").strip()
    if not webhook_url:
        logging.error("WEBHOOK_URL environment variable is not set.")
        return "WEBHOOK_URL not configured.", 500

    try:
        blur_params = get_blur_params()
        logo = get_logo()
        send_mode = get_send_mode()
        blur_timeout = _get_timeout("BLUR_TIMEOUT", DEFAULT_BLUR_TIMEOUT)
        webhook_timeout = _get_timeout("WEBHOOK_TIMEOUT", DEFAULT_WEBHOOK_TIMEOUT)
    except ValueError as err:
        logging.error(f"Invalid blur middleware configuration: {err}")
        return str(err), 500

    plate = _extract_plate(json_data)
    files, error = _build_forward_files(
        all_files,
        image_fields,
        send_mode,
        blur_url=os.getenv("BLUR_URL", DEFAULT_BLUR_URL).strip() or DEFAULT_BLUR_URL,
        blur_params=blur_params,
        api_token=os.getenv("BLUR_API_TOKEN", "").strip() or None,
        timeout=blur_timeout,
        logo=logo,
    )
    if error is not None:
        return error

    data_payload = {"json": json.dumps(json_data)}

    response = None
    try:
        response = requests.post(
            webhook_url, data=data_payload, files=files, timeout=webhook_timeout
        )
        response.raise_for_status()
        logging.info(
            f"Vehicle: {plate}. Webhook forwarded successfully "
            f"({send_mode}, {', '.join(image_fields)})."
        )
        return "Request was successful", response.status_code
    except requests.exceptions.RequestException as err:
        logging.error(f"Vehicle: {plate}. Error forwarding webhook: {err}")
        status_code = response.status_code if response is not None else 503
        return f"Failed to process the request: {err}", status_code
