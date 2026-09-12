"""Warm and exercise the two bundled OCR languages on the clean CI build machine."""

import cv2
import numpy as np

from sf6_scout.ocr import engine_for

image = np.full((100, 500, 3), 255, dtype=np.uint8)
cv2.putText(image, "12345", (20, 70), cv2.FONT_HERSHEY_SIMPLEX, 2, (0, 0, 0), 3)
for language in ("ch", "en"):
    result = engine_for("paddle", language).recognize(image)
    if not any("12345" in str(part[0]).replace(" ", "") for part in result):
        raise SystemExit(f"{language} OCR did not read the known synthetic digits: {result}")
    print(f"{language}: model and inference passed")
