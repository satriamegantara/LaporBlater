import os
import cv2
import numpy as np
import onnxruntime as ort

from config import Config, BASE_DIR

CLASSES = ["JALAN_RUSAK", "PJU_RUSAK", "DRAINASE_TERSUMBAT", "KONDISI_NORMAL"]
CLASS_LABELS_ID = {
    "JALAN_RUSAK": "Jalan Rusak / Berlubang",
    "PJU_RUSAK": "PJU Padam / Tiang Rusak",
    "DRAINASE_TERSUMBAT": "Drainase Tersumbat / Rusak",
    "KONDISI_NORMAL": "Kondisi Normal / Bukan Kerusakan"
}

CLASS_TO_FACILITY_CODE = {
    "JALAN_RUSAK": "JALAN",
    "PJU_RUSAK": "PJU",
    "DRAINASE_TERSUMBAT": "DRAINASE",
    "KONDISI_NORMAL": None
}

# ImageNet-1K semantic index groups for MobileNetV2 ONNX prior scoring
_IMAGENET_CLOTHING_NON_INFRA = {
    465, 474, 501, 515, 516, 568, 601, 610, 617, 638, 652, 655, 678, 697,
    735, 797, 834, 841, 869, 887, 906,  # apparel, jackets, vests, coats
    586, 856, 866,  # isolated studio vehicles/renders (half-track, thresher, tractor)
}
_IMAGENET_ROAD_SCENE = {
    407, 436, 468, 511, 555, 569, 575, 581, 609, 627, 654, 656, 670, 671,
    675, 705, 717, 734, 751, 757, 779, 817, 829, 847, 864, 867, 874, 919, 920
}
_IMAGENET_POLE_LIGHT = {
    437, 619, 646, 653, 704, 718, 725, 733, 818, 862, 919, 920
}
_IMAGENET_DRAINAGE_WATER = {
    412, 536, 640, 724, 972, 975, 976, 977, 978, 980
}

_mobilenet_session = None


def _get_mobilenet_session():
    """Lazy-loads MobileNetV2 ONNX inference session if the model file exists."""
    global _mobilenet_session
    if _mobilenet_session is None:
        model_path = BASE_DIR / "models_ml" / "mobilenetv2-12.onnx"
        if model_path.exists():
            try:
                _mobilenet_session = ort.InferenceSession(
                    str(model_path), providers=["CPUExecutionProvider"]
                )
            except Exception as e:
                print(f"MobileNetV2 ONNX load error: {e}")
                _mobilenet_session = False
        else:
            _mobilenet_session = False
    return _mobilenet_session if _mobilenet_session is not False else None


def _run_mobilenetv2(bgr_image) -> dict:
    """Runs MobileNetV2 ONNX on a BGR image and returns semantic group probabilities."""
    sess = _get_mobilenet_session()
    if sess is None:
        return {"available": False, "non_infra": 0.0, "road": 0.0, "pole_light": 0.0, "water_debris": 0.0}

    rgb = cv2.cvtColor(cv2.resize(bgr_image, (224, 224)), cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
    mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
    std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
    tensor = np.transpose((rgb - mean) / std, (2, 0, 1))[None, ...]

    input_name = sess.get_inputs()[0].name
    output_name = sess.get_outputs()[0].name
    logits = sess.run([output_name], {input_name: tensor})[0][0]

    exp_l = np.exp(logits - np.max(logits))
    probs = exp_l / np.sum(exp_l)

    return {
        "available": True,
        "non_infra": float(sum(probs[i] for i in _IMAGENET_CLOTHING_NON_INFRA)),
        "road": float(sum(probs[i] for i in _IMAGENET_ROAD_SCENE)),
        "pole_light": float(sum(probs[i] for i in _IMAGENET_POLE_LIGHT)),
        "water_debris": float(sum(probs[i] for i in _IMAGENET_DRAINAGE_WATER)),
    }


def _extract_image_features(image_path: str):
    """
    Extracts visual features (edge density, Laplacian texture, brightness,
    white-background studio ratio, vertical pole edges, and muddy/watery ratio).
    """
    try:
        img = cv2.imread(image_path)
        if img is None:
            return None

        img_resized = cv2.resize(img, (224, 224))
        hsv = cv2.cvtColor(img_resized, cv2.COLOR_BGR2HSV)
        gray = cv2.cvtColor(img_resized, cv2.COLOR_BGR2GRAY)

        # 1. Texture & edge features (focus lower 60% for road/drainage surface)
        lower_gray = gray[90:, :]
        laplacian_var = float(cv2.Laplacian(lower_gray, cv2.CV_64F).var())
        canny_edges = cv2.Canny(lower_gray, 100, 200)
        edge_density = float(np.sum(canny_edges > 0) / float(lower_gray.size))

        # 2. Vertical edge strength (streetlamp poles)
        sobel_x = np.abs(cv2.Sobel(gray, cv2.CV_64F, 1, 0, ksize=3))
        sobel_y = np.abs(cv2.Sobel(gray, cv2.CV_64F, 0, 1, ksize=3))
        vertical_ratio = float(np.mean(sobel_x) / (np.mean(sobel_y) + 1e-5))

        # 3. Brightness, darkness, and studio pure-white background ratio
        mean_val = float(np.mean(gray))
        std_val = float(np.std(gray))
        s_mean = float(np.mean(hsv[:, :, 1]))
        dark_pixels_ratio = float(np.sum(gray < 45) / (224.0 * 224.0))
        white_bg_ratio = float(np.sum((gray > 240) & (hsv[:, :, 1] < 20)) / (224.0 * 224.0))

        # 4. Muddy/brown puddle or green algae/vegetation ratio in lower half
        lower_hsv = hsv[90:, :, :]
        mud_mask = (lower_hsv[:, :, 0] >= 8) & (lower_hsv[:, :, 0] <= 35) & (lower_hsv[:, :, 1] >= 40)
        mud_ratio = float(np.sum(mud_mask) / float(lower_hsv.shape[0] * lower_hsv.shape[1]))

        semantic = _run_mobilenetv2(img_resized)

        return {
            "laplacian_var": laplacian_var,
            "edge_density": edge_density,
            "vertical_ratio": vertical_ratio,
            "mean_brightness": mean_val,
            "std_brightness": std_val,
            "saturation_mean": s_mean,
            "dark_ratio": dark_pixels_ratio,
            "white_bg_ratio": white_bg_ratio,
            "mud_ratio": mud_ratio,
            "semantic": semantic,
        }
    except Exception as e:
        print(f"Feature extraction error: {e}")
        return None


def predict(image_path: str) -> dict:
    """
    Classifies a damage photo into one of 4 classes:
    ['JALAN_RUSAK', 'PJU_RUSAK', 'DRAINASE_TERSUMBAT', 'KONDISI_NORMAL']
    Uses MobileNetV2 ONNX semantic features combined with OpenCV visual descriptors.
    """
    model_name = "mobilenetv2_sig_blater"
    model_version = "v2.0.0"

    if not image_path or not os.path.exists(image_path):
        return {
            "predicted_class": "KONDISI_NORMAL",
            "class_label": CLASS_LABELS_ID["KONDISI_NORMAL"],
            "confidence": 0.0,
            "model_name": model_name,
            "model_version": model_version,
            "probabilities": {}
        }

    features = _extract_image_features(image_path)
    if not features:
        return {
            "predicted_class": "KONDISI_NORMAL",
            "class_label": CLASS_LABELS_ID["KONDISI_NORMAL"],
            "confidence": 0.0,
            "model_name": model_name,
            "model_version": model_version,
            "probabilities": {}
        }

    sem = features["semantic"]
    scores = {
        "JALAN_RUSAK": 0.0,
        "PJU_RUSAK": 0.0,
        "DRAINASE_TERSUMBAT": 0.0,
        "KONDISI_NORMAL": 0.0
    }

    # Check if image is a non-infrastructure / studio / isolated object photo
    is_studio_or_non_infra = (
        features["white_bg_ratio"] > 0.30
        or sem["non_infra"] > 0.15
    )

    if is_studio_or_non_infra:
        scores["KONDISI_NORMAL"] += 1.8 + min(1.5, features["white_bg_ratio"] * 2.0 + sem["non_infra"] * 2.0)
    else:
        # 1. PJU: night/dark photos, vertical pole structures, or lamp/pole MobileNetV2 prior
        if features["dark_ratio"] > 0.25 or (features["mean_brightness"] < 80 and features["std_brightness"] > 30):
            scores["PJU_RUSAK"] += 1.35
        elif features["dark_ratio"] > 0.12:
            scores["PJU_RUSAK"] += 0.65
        if features["vertical_ratio"] > 1.25 and sem["pole_light"] > 0.05:
            scores["PJU_RUSAK"] += 0.90
        scores["PJU_RUSAK"] += min(1.0, sem["pole_light"] * 2.5)

        # 2. Jalan Rusak: rough asphalt / pothole texture in lower frame + outdoor/road scene
        if features["edge_density"] > 0.10 or features["laplacian_var"] > 450:
            scores["JALAN_RUSAK"] += 1.10
        elif features["edge_density"] > 0.06:
            scores["JALAN_RUSAK"] += 0.55
        if features["mud_ratio"] > 0.10 and features["saturation_mean"] < 65:
            scores["JALAN_RUSAK"] += 0.45
        scores["JALAN_RUSAK"] += min(1.2, sem["road"] * 2.0)

        # 3. Drainase Tersumbat: water/mud/vegetation saturation + debris edges + water MobileNetV2 prior
        if features["saturation_mean"] > 50 and features["mud_ratio"] > 0.18:
            scores["DRAINASE_TERSUMBAT"] += 1.15
        elif features["saturation_mean"] > 45 and features["mean_brightness"] > 60:
            scores["DRAINASE_TERSUMBAT"] += 0.60
        if features["edge_density"] > 0.10 and features["saturation_mean"] > 40:
            scores["DRAINASE_TERSUMBAT"] += 0.45
        scores["DRAINASE_TERSUMBAT"] += min(1.2, sem["water_debris"] * 2.5)

        # 4. Kondisi Normal: smooth surface, low edge density, normal lighting
        if features["edge_density"] < 0.05 and features["laplacian_var"] < 150 and features["dark_ratio"] < 0.10:
            scores["KONDISI_NORMAL"] += 1.25

    # Calibrated softmax normalization (temperature-scaled, no artificial floor)
    temperature = 0.75
    vals = np.array([scores[c] / temperature for c in CLASSES], dtype=np.float64)
    exp_vals = np.exp(vals - np.max(vals))
    probs_arr = exp_vals / np.sum(exp_vals)
    probs = {c: round(float(p), 4) for c, p in zip(CLASSES, probs_arr)}

    best_class = max(probs, key=probs.get)
    confidence = round(float(probs[best_class]), 4)

    return {
        "predicted_class": best_class,
        "class_label": CLASS_LABELS_ID.get(best_class, best_class),
        "confidence": confidence,
        "model_name": model_name,
        "model_version": model_version,
        "probabilities": probs
    }


def get_category_suggestion(user_facility_code: str, ai_predicted_class: str, confidence: float, threshold: float = None):
    """
    Checks if AI recommendation differs from user's selection with confidence >= threshold (0.85).
    PRD Section 8.2 (F-08).
    """
    if threshold is None:
        threshold = Config.AI_CONFIDENCE_THRESHOLD

    ai_fac_code = CLASS_TO_FACILITY_CODE.get(ai_predicted_class)
    if not ai_fac_code or ai_fac_code == user_facility_code:
        return {"should_suggest": False, "suggested_code": None, "message": None}

    if confidence >= threshold:
        label = CLASS_LABELS_ID.get(ai_predicted_class, ai_predicted_class)
        msg = f"Sistem AI mendeteksi foto ini berkemungkinan besar berupa '{label}' (keyakinan {int(confidence*100)}%). Apakah Anda ingin mengubah jenis fasilitas ke {ai_fac_code}?"
        return {
            "should_suggest": True,
            "suggested_code": ai_fac_code,
            "confidence": confidence,
            "message": msg
        }

    return {"should_suggest": False, "suggested_code": None, "message": None}


def suggest_severity(predicted_class: str, confidence: float, image_path: str = None) -> str:
    """
    Provides a severity suggestion based on damage class and visual damage extent
    (roughness/puddle/darkness coverage), falling back to confidence if no image is passed.
    """
    if predicted_class == "KONDISI_NORMAL":
        return "ringan"

    if image_path and os.path.exists(image_path):
        features = _extract_image_features(image_path)
        if features:
            if predicted_class == "JALAN_RUSAK":
                if features["edge_density"] > 0.12 or features["mud_ratio"] > 0.15 or features["laplacian_var"] > 1500:
                    return "berat"
                if features["edge_density"] > 0.06 or features["laplacian_var"] > 400:
                    return "sedang"
                return "ringan"
            if predicted_class == "PJU_RUSAK":
                if features["dark_ratio"] > 0.35:
                    return "berat"
                if features["dark_ratio"] > 0.15:
                    return "sedang"
                return "ringan"
            if predicted_class == "DRAINASE_TERSUMBAT":
                if features["mud_ratio"] > 0.25 or features["edge_density"] > 0.12:
                    return "berat"
                if features["mud_ratio"] > 0.12:
                    return "sedang"
                return "ringan"

    if confidence >= 0.85:
        return "berat"
    elif confidence >= 0.65:
        return "sedang"
    return "ringan"
