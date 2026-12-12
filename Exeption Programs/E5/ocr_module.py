"""Captcha OCR helpers used by IHMCL bots.

Requires pytesseract + Tesseract OCR installed on the machine.
"""

from __future__ import annotations

import re
import os
import shutil


def validate_ocr_runtime() -> str:
    """Verify the local Tesseract executable and default English data are ready.

    pytesseract is only a Python wrapper. It does not install Tesseract or
    download traineddata files, so fail before launching browser sessions when
    either runtime dependency is missing.
    """
    try:
        import pytesseract
        from PIL import Image  # noqa: F401 - verify Pillow before launching Grid sessions
    except ImportError as exc:
        raise RuntimeError(
            "E05 OCR Python dependency is missing (pytesseract or Pillow). "
            "Install backend requirements, plus the Tesseract OCR application."
        ) from exc

    configured_command = os.getenv("TESSERACT_CMD", "").strip()
    if configured_command:
        pytesseract.pytesseract.tesseract_cmd = configured_command
    command = str(pytesseract.pytesseract.tesseract_cmd)
    executable = shutil.which(command) or command
    try:
        version = str(pytesseract.get_tesseract_version()).splitlines()[0].strip()
        languages = pytesseract.get_languages(config="")
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            "Tesseract OCR preflight failed. Install Tesseract and its English "
            f"traineddata file, then verify the executable path {executable!r}. "
            f"Underlying error: {type(exc).__name__}: {exc}"
        ) from exc

    if "eng" not in languages:
        raise RuntimeError(
            "Tesseract is installed but the default English OCR model "
            "(eng.traineddata) is unavailable. Install that language data and "
            f"retry. Executable: {executable!r}; detected languages: {languages!r}."
        )

    return (
        f"Tesseract OCR ready: version={version}, executable={executable}, "
        f"languages={','.join(languages)}"
    )


def extract_text(image_array):
    """
    Extract text candidates from a captcha image (numpy RGB array).
    Returns a list of strings (best-effort).
    """
    try:
        import pytesseract
        from PIL import Image
    except ImportError as exc:
        raise ImportError(
            "ocr_module requires pytesseract and Pillow. "
            "Install with: pip install pytesseract pillow"
        ) from exc

    img = Image.fromarray(image_array)
    raw = pytesseract.image_to_string(img, config="--psm 7")
    cleaned = special_character_remover(raw)
    if cleaned:
        return [cleaned]
    # Fallback: return raw tokens
    tokens = [t.strip() for t in re.split(r"\s+", raw) if t.strip()]
    return tokens or [""]


def special_character_remover(text: str) -> str:
    if text is None:
        return ""
    return re.sub(r"[^A-Za-z0-9]", "", str(text)).strip()
