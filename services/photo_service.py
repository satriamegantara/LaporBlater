import os
import uuid
import datetime
from pathlib import Path
from PIL import Image, ImageOps
import exifread
import cv2
import numpy as np

from config import Config, BASE_DIR

ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}

def allowed_file(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def _convert_to_degrees(value):
    """Helper function to convert GPS coordinates stored in EXIF to degrees in float."""
    try:
        d = float(value.values[0].num) / float(value.values[0].den)
        m = float(value.values[1].num) / float(value.values[1].den)
        s = float(value.values[2].num) / float(value.values[2].den)
        return d + (m / 60.0) + (s / 3600.0)
    except Exception:
        return None


def extract_exif(image_path: str):
    """
    Extracts latitude, longitude, and timestamp from image EXIF metadata.
    Returns:
        dict: {
            "lat": float or None,
            "lng": float or None,
            "taken_at": datetime or None
        }
    """
    result = {"lat": None, "lng": None, "taken_at": None}
    
    try:
        with open(image_path, "rb") as f:
            tags = exifread.process_file(f, details=False)
            
        lat_tag = tags.get("GPS GPSLatitude")
        lat_ref = tags.get("GPS GPSLatitudeRef")
        lng_tag = tags.get("GPS GPSLongitude")
        lng_ref = tags.get("GPS GPSLongitudeRef")
        
        if lat_tag and lat_ref and lng_tag and lng_ref:
            lat = _convert_to_degrees(lat_tag)
            lng = _convert_to_degrees(lng_tag)
            
            if lat is not None and lng is not None:
                if str(lat_ref).strip().upper() == "S":
                    lat = -lat
                if str(lng_ref).strip().upper() == "W":
                    lng = -lng
                result["lat"] = round(lat, 6)
                result["lng"] = round(lng, 6)
                
        # Timestamp
        date_str = tags.get("EXIF DateTimeOriginal") or tags.get("Image DateTime")
        if date_str:
            try:
                result["taken_at"] = datetime.datetime.strptime(str(date_str).strip(), "%Y:%m:%d %H:%M:%S")
            except Exception:
                pass
                
    except Exception as e:
        print(f"Error reading EXIF from {image_path}: {e}")
        
    return result


def _apply_region_blur(cv_image, x: int, y: int, w: int, h: int, pad_ratio: float = 0.08):
    """Applies strong Gaussian blur to a bounding box region with optional padding."""
    img_h, img_w = cv_image.shape[:2]
    pad_x = int(w * pad_ratio)
    pad_y = int(h * pad_ratio)
    x1 = max(0, x - pad_x)
    y1 = max(0, y - pad_y)
    x2 = min(img_w, x + w + pad_x)
    y2 = min(img_h, y + h + pad_y)
    if x2 <= x1 or y2 <= y1:
        return
    roi = cv_image[y1:y2, x1:x2]
    k_w = max(15, ((x2 - x1) // 2) | 1)
    k_h = max(15, ((y2 - y1) // 2) | 1)
    cv_image[y1:y2, x1:x2] = cv2.GaussianBlur(roi, (k_w, k_h), 35)


def _detect_faces_yunet(cv_image):
    """Detects faces using OpenCV YuNet ONNX model if available."""
    yunet_path = BASE_DIR / "models_ml" / "face_detection_yunet_2023mar.onnx"
    if not yunet_path.exists() or not hasattr(cv2, "FaceDetectorYN"):
        return []
    h, w = cv_image.shape[:2]
    if h < 20 or w < 20:
        return []
    try:
        detector = cv2.FaceDetectorYN.create(
            str(yunet_path), "", (w, h), score_threshold=0.55, nms_threshold=0.3, top_k=50
        )
        _, faces = detector.detect(cv_image)
        boxes = []
        if faces is not None:
            for face in faces:
                fx, fy, fw, fh = int(face[0]), int(face[1]), int(face[2]), int(face[3])
                if fw > 8 and fh > 8:
                    boxes.append((fx, fy, fw, fh))
        return boxes
    except Exception:
        return []


def _detect_indonesian_plates_morph(cv_image):
    """
    Detects rectangular vehicle license plates (both white-on-black Indonesian plates
    and black-on-white plates) by grouping aligned alphanumeric character contours.
    """
    h, w = cv_image.shape[:2]
    if h < 60 or w < 80:
        return []

    gray = cv2.cvtColor(cv_image, cv2.COLOR_BGR2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
    boxes = []

    for mode, c_val in ((cv2.THRESH_BINARY, -5), (cv2.THRESH_BINARY_INV, 5)):
        th = cv2.adaptiveThreshold(
            clahe, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, mode, 15, c_val
        )
        cnts, _ = cv2.findContours(th, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        chars = []
        max_ch = max(18, int(h * 0.10))
        for cnt in cnts:
            cx, cy, cw, ch = cv2.boundingRect(cnt)
            if 6 <= ch <= max_ch and 2 <= cw <= ch * 1.1 and 0.15 <= cw / float(ch) <= 1.1:
                if cv2.contourArea(cnt) >= 5:
                    chars.append((cx, cy, cw, ch, cy + ch / 2.0))

        chars.sort(key=lambda item: item[0])
        used = [False] * len(chars)
        for i in range(len(chars)):
            if used[i]:
                continue
            grp = [chars[i]]
            used[i] = True
            for j in range(i + 1, len(chars)):
                if used[j]:
                    continue
                last = grp[-1]
                cur = chars[j]
                mh = max(last[3], cur[3])
                gap = cur[0] - (last[0] + last[2])
                if (
                    0.65 <= last[3] / float(cur[3]) <= 1.55
                    and abs(last[4] - cur[4]) <= 0.45 * mh
                    and 0 <= gap <= 1.8 * mh
                ):
                    grp.append(cur)
                    used[j] = True

            if len(grp) >= 5:
                gx = min(g[0] for g in grp)
                gy = min(g[1] for g in grp)
                gx2 = max(g[0] + g[2] for g in grp)
                gy2 = max(g[1] + g[3] for g in grp)
                gw, gh = gx2 - gx, gy2 - gy
                med_ch = float(np.median([g[3] for g in grp]))
                if (
                    gw >= 32
                    and 2.0 <= gw / float(max(1, gh)) <= 6.5
                    and gh <= 1.8 * med_ch
                    and gy > int(h * 0.18)
                    and np.std(gray[gy:gy+gh, gx:gx+gw]) >= 25.0
                ):
                    boxes.append((gx, gy, gw, gh))

    return boxes


def blur_faces_and_plates(cv_image):
    """
    Detects faces (YuNet CNN + Haar Cascade fallback) and vehicle license plates
    (Haar Cascade + Indonesian morphological plate detector) and applies Gaussian blur
    for privacy protection (UU PDP compliance & PRD Section 13/14).
    """
    gray = cv2.cvtColor(cv_image, cv2.COLOR_BGR2GRAY)

    # 1. Face detection: YuNet ONNX primary, Haar Cascades as fallback/supplement
    face_boxes = _detect_faces_yunet(cv_image)
    if not face_boxes and hasattr(cv2, "CascadeClassifier"):
        for cascade_name in ("haarcascade_frontalface_default.xml", "haarcascade_profileface.xml"):
            cascade_path = cv2.data.haarcascades + cascade_name
            if os.path.exists(cascade_path):
                cascade = cv2.CascadeClassifier(cascade_path)
                detected = cascade.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=4, minSize=(24, 24))
                for (x, y, w, h) in detected:
                    face_boxes.append((int(x), int(y), int(w), int(h)))

    for (x, y, w, h) in face_boxes:
        _apply_region_blur(cv_image, x, y, w, h, pad_ratio=0.10)

    # 2. License plate detection: Haar Cascade + morphological Indonesian plate detector
    plate_boxes = []
    if hasattr(cv2, "CascadeClassifier"):
        plate_cascade_path = cv2.data.haarcascades + "haarcascade_russian_plate_number.xml"
        if os.path.exists(plate_cascade_path):
            plate_cascade = cv2.CascadeClassifier(plate_cascade_path)
            plates = plate_cascade.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=3, minSize=(30, 12))
            for (x, y, w, h) in plates:
                plate_boxes.append((int(x), int(y), int(w), int(h)))

    plate_boxes.extend(_detect_indonesian_plates_morph(cv_image))

    for (x, y, w, h) in plate_boxes:
        _apply_region_blur(cv_image, x, y, w, h, pad_ratio=0.08)

    return cv_image


def process_and_save_photo(file_storage):
    """
    Saves an uploaded photo in two versions:
    1. Original: with full EXIF (stored in uploads/photos/original/)
    2. Public: EXIF stripped, faces & plates blurred (stored in uploads/photos/public/)
    Returns:
        dict: {
            "file_name": str,
            "public_name": str,
            "width": int,
            "height": int,
            "exif": dict
        }
    """
    ext = file_storage.filename.rsplit(".", 1)[1].lower() if "." in file_storage.filename else "jpg"
    unique_id = uuid.uuid4().hex
    original_name = f"orig_{unique_id}.{ext}"
    public_name = f"pub_{unique_id}.jpg"
    
    original_path = Config.UPLOAD_FOLDER_ORIGINAL / original_name
    public_path = Config.UPLOAD_FOLDER_PUBLIC / public_name
    
    # Ensure dirs exist
    Config.UPLOAD_FOLDER_ORIGINAL.mkdir(parents=True, exist_ok=True)
    Config.UPLOAD_FOLDER_PUBLIC.mkdir(parents=True, exist_ok=True)
    
    # Save original
    file_storage.save(str(original_path))
    
    # Extract EXIF from original
    exif_data = extract_exif(str(original_path))
    
    # Open with PIL to get dimensions and normalize rotation
    with Image.open(original_path) as img:
        img = ImageOps.exif_transpose(img)
        width, height = img.size
        # Convert to RGB if necessary (e.g. RGBA or WebP)
        rgb_img = img.convert("RGB")
        
        # Convert PIL to OpenCV BGR for blurring
        cv_img = cv2.cvtColor(np.array(rgb_img), cv2.COLOR_RGB2BGR)
        
    # Apply face & plate blur
    blurred_cv = blur_faces_and_plates(cv_img)
    
    # Resize public image if too large (e.g. max 1600px width/height for fast loading)
    max_dim = 1600
    h, w = blurred_cv.shape[:2]
    if max(h, w) > max_dim:
        scale = max_dim / float(max(h, w))
        blurred_cv = cv2.resize(blurred_cv, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
        
    # Save public image without EXIF metadata (cv2.imwrite doesn't write EXIF)
    cv2.imwrite(str(public_path), blurred_cv, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
    
    return {
        "file_name": original_name,
        "public_name": public_name,
        "width": width,
        "height": height,
        "exif": exif_data
    }
