import re
import threading

import numpy as np
from paddleocr import PaddleOCR


# ---------------------------------------------------------------------------
# Legacy OCR implementation (kept here for reference, but currently disabled)
# ---------------------------------------------------------------------------
# import cv2
# from transformers import TrOCRProcessor, VisionEncoderDecoderModel
# import easyocr
# from PIL import Image
# import torch
#
# # Initialize models once (load at module level)
# processor = TrOCRProcessor.from_pretrained("microsoft/trocr-large-printed")
# model = VisionEncoderDecoderModel.from_pretrained("microsoft/trocr-large-printed")
# # Explicitly move model to CPU to avoid device mismatch issues
# model = model.to("cpu")
# model.eval()  # Set to evaluation mode
# easyocr_reader = easyocr.Reader(['en'], gpu=False)  # Set gpu=True if you have CUDA
#
#
# def tr_ocr_image_from_array(image_array):
#     """
#     Best for single line captcha text
#     Input: numpy array
#     Output: List of detected text strings
#     """
#     img = Image.fromarray(image_array).convert("RGB")
#     pixel_values = processor(images=img, return_tensors="pt").pixel_values
#     # Ensure pixel_values are on CPU
#     pixel_values = pixel_values.to("cpu")
#     # Generate with model on CPU
#     with torch.no_grad():
#         generated_ids = model.generate(pixel_values)
#     return processor.batch_decode(generated_ids, skip_special_tokens=True)
#
#
# def tr_ocr_split_horizontally(image_array):
#     """
#     Best for stacked/multi-line captcha text
#     Input: numpy array
#     Output: List of detected text strings (one per line)
#     """
#     # Split image horizontally into two parts
#     height, width = image_array.shape[:2]
#     mid_height = height // 2
#
#     # Top half
#     top_half = image_array[:mid_height, :]
#     top_pil = Image.fromarray(top_half).convert("RGB")
#
#     # Bottom half
#     bottom_half = image_array[mid_height:, :]
#     bottom_pil = Image.fromarray(bottom_half).convert("RGB")
#
#     all_texts = []
#
#     # Process each half
#     for half_img in [top_pil, bottom_pil]:
#         pixel_values = processor(images=half_img, return_tensors="pt").pixel_values
#         # Ensure pixel_values are on CPU
#         pixel_values = pixel_values.to("cpu")
#         # Generate with model on CPU
#         with torch.no_grad():
#             generated_ids = model.generate(pixel_values)
#         text = processor.batch_decode(generated_ids, skip_special_tokens=True)[0]
#         if text.strip():  # Only add non-empty text
#             all_texts.append(text.strip())
#
#     return all_texts
#
#
# def easy_ocr_image_from_array(image_array):
#     """
#     Fallback method using EasyOCR + TrOCR combination
#     Best for complex/unclear captchas
#     Input: numpy array
#     Output: List of detected text strings
#     """
#     # Detect text regions
#     results = easyocr_reader.readtext(image_array)
#
#     all_texts = []
#
#     for (bbox, _, confidence) in results:
#         if confidence > 0.5:  # Filter by confidence
#             # Extract bounding box coordinates
#             x_min = int(min([p[0] for p in bbox]))
#             y_min = int(min([p[1] for p in bbox]))
#             x_max = int(max([p[0] for p in bbox]))
#             y_max = int(max([p[1] for p in bbox]))
#
#             # Crop the text region
#             cropped = image_array[y_min:y_max, x_min:x_max]
#             cropped_pil = Image.fromarray(cropped).convert("RGB")
#
#             # Apply TrOCR
#             pixel_values = processor(images=cropped_pil, return_tensors="pt").pixel_values
#             # Ensure pixel_values are on CPU
#             pixel_values = pixel_values.to("cpu")
#             # Generate with model on CPU
#             with torch.no_grad():
#                 generated_ids = model.generate(pixel_values)
#             text = processor.batch_decode(generated_ids, skip_special_tokens=True)[0]
#             all_texts.append(text.strip())
#
#     return all_texts


# PaddleOCR 3.x uses predict(), while older releases use ocr().
# Disable document-level processing because this module receives a cropped image.
try:
    paddle_ocr = PaddleOCR(
        lang="en",
        device="cpu",
        enable_mkldnn=False,
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
    )
except TypeError:
    # Compatibility with PaddleOCR 2.x.
    try:
        paddle_ocr = PaddleOCR(
            lang="en",
            use_angle_cls=False,
            enable_mkldnn=False,
            show_log=False,
        )
    except TypeError:
        paddle_ocr = PaddleOCR(lang="en", use_angle_cls=False, show_log=False)

_paddle_ocr_lock = threading.Lock()


def _result_as_mapping(result):
    """Return the dictionary payload from a PaddleOCR result object."""
    if isinstance(result, dict):
        return result.get("res", result)

    payload = getattr(result, "res", None)
    if payload is None:
        payload = getattr(result, "json", None)
        if callable(payload):
            payload = payload()

    if isinstance(payload, dict):
        return payload.get("res", payload)

    # Some PaddleOCR versions expose these fields directly on the result.
    if hasattr(result, "rec_texts"):
        return {
            "rec_texts": getattr(result, "rec_texts", []),
            "rec_scores": getattr(result, "rec_scores", []),
        }

    return {}


def _extract_paddle_texts(results, confidence_threshold=0.5):
    """Normalize PaddleOCR 2.x/3.x results to a list of recognized strings."""
    texts = []

    for result in results or []:
        payload = _result_as_mapping(result)
        if payload:
            recognized_texts = payload.get("rec_texts", [])
            scores = payload.get("rec_scores", [])

            for index, text in enumerate(recognized_texts):
                score = scores[index] if index < len(scores) else 1.0
                if text and float(score) >= confidence_threshold:
                    texts.append(str(text).strip())
            continue

        # PaddleOCR 2.x format: [[box, (text, confidence)], ...]
        legacy_lines = result if isinstance(result, list) else []
        for line in legacy_lines:
            if len(line) < 2 or not isinstance(line[1], (tuple, list)):
                continue
            text, score = line[1][0], line[1][1]
            if text and float(score) >= confidence_threshold:
                texts.append(str(text).strip())

    return texts


def paddle_ocr_image_from_array(image_array, confidence_threshold=0.5):
    """
    Extract text from a numpy image array with PaddleOCR.

    Input: numpy.ndarray in BGR or RGB format.
    Output: list of detected text strings.
    """
    if not isinstance(image_array, np.ndarray):
        image_array = np.asarray(image_array)

    if image_array.size == 0:
        return []

    # PaddleOCR is shared by Selenium worker threads. Keep browser sessions
    # concurrent while protecting the model inference object itself.
    with _paddle_ocr_lock:
        if hasattr(paddle_ocr, "predict"):
            results = paddle_ocr.predict(image_array)
        else:
            results = paddle_ocr.ocr(image_array, cls=False)

    return _extract_paddle_texts(results, confidence_threshold)


def special_character_remover(raw_output):
    """
    Remove any special characters from detected text.
    Input: str
    Output: str (cleaned)
    """
    if not raw_output:
        return ""

    return re.sub(r"[^A-Za-z0-9]", "", raw_output)


def extract_text(cropped_image):
    """Public OCR entry point used by the scraper."""
    return paddle_ocr_image_from_array(cropped_image)
