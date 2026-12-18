"""Windows 独立版 OCR：把 PIL.Image 识别成与 Mac 版一致的 Line 列表。

Mac 版用 Vision VNRecognizeTextRequest；Windows 版优先 RapidOCR(ONNX，
自带中英文模型)，未安装时回退 pytesseract(chi_sim+eng)。第三方库一律函数内
惰性 import，模块在 macOS 上也能安全导入（便于纯逻辑冒烟测试）。
"""
import os
import re
import time
import unicodedata

# 与 Mac 版同名常量（Vision 识别级别），Windows 后端不用，保留作接口契约
LEVEL_ACCURATE = 1
LEVEL_FAST = 0
_OCR_ENGINE = None


class OcrError(Exception):
    pass


class Line:
    def __init__(self, text, confidence, x, y, w, h):
        self.text = text
        self.confidence = confidence
        self.x = x
        self.y = y
        self.w = w
        self.h = h

    @property
    def center(self):
        return (self.x + self.w / 2.0, self.y + self.h / 2.0)

    def __repr__(self):
        return "[%3d,%3d %3dx%3d c=%.2f] %s" % (
            self.x,
            self.y,
            self.w,
            self.h,
            self.confidence,
            self.text,
        )


def _unpack_rect(bb):
    try:
        (x, y), (w, h) = bb
        return float(x), float(y), float(w), float(h)
    except Exception:
        return float(bb.origin.x), float(bb.origin.y), float(bb.size.width), float(bb.size.height)


def recognize(img, langs=("zh-Hans", "en-US"), accurate=True, min_confidence=0.25):
    """PIL.Image → [Line]，坐标单位为像素、原点左上，按 (y, x) 排序。"""
    t0 = time.perf_counter()
    try:
        src = img.convert("RGB")
    except Exception as exc:
        raise OcrError("图像转换失败（需要 numpy + Pillow）：%s" % exc)
    w, h = src.size
    # 标题区/输入框这类窄条裁剪只有几十像素高，RapidOCR 会整段漏读
    # （2026-11-22 Windows 实机：title 0 行 → 所有任务被 refused）。
    # 放大后再识别，Line 坐标按倍率折回原图像素，上层点击坐标语义不变。
    factor = 3 if min(w, h) < 80 else (2 if min(w, h) < 160 else 1)
    out = _recognize_with(src, factor, langs, min_confidence)
    text_len = sum(len(line.text.strip()) for line in out)
    # 2026-12-19 日志复盘：好运气、飞龙在天2 的标题区稳定只识别到「中」「口」「x」
    # （宽窄条原生分辨率下 RapidOCR 只读出 1~2 个字），会话校验永远不过、任务拒发。
    # 首轮读数过短就放大 3 倍重识一次，取字数更多的结果。
    if text_len <= 2 and factor < 3 and max(w, h) >= 120:
        try:
            more = _recognize_with(src, 3, langs, min_confidence)
        except Exception:
            more = None
        if more and sum(len(line.text.strip()) for line in more) > text_len:
            out = more
            factor = 3
    out.sort(key=lambda l: (l.y, l.x))
    if os.environ.get("WXMACRO_TIMING") == "1":
        print("[timing] ocr %dx%d x%d lines=%d total=%.0fms"
              % (w, h, factor, len(out), (time.perf_counter() - t0) * 1000))
    return out


def _recognize_with(src, factor, langs, min_confidence):
    """单次识别：把 src 按 factor 放大后送 OCR，坐标再折回原图。"""
    global _OCR_ENGINE
    try:
        import numpy as np
        from PIL import Image

        if factor > 1:
            src = src.resize((src.size[0] * factor, src.size[1] * factor), Image.LANCZOS)
        arr = np.asarray(src)
    except Exception as exc:
        raise OcrError("图像转换失败（需要 numpy + Pillow）：%s" % exc)

    out = []
    try:
        if _OCR_ENGINE is None:
            from rapidocr_onnxruntime import RapidOCR

            _OCR_ENGINE = RapidOCR()
        result, _ = _OCR_ENGINE(arr)
        for box, text, score in result or []:
            conf = float(score)
            if conf < min_confidence or not str(text).strip():
                continue
            xs = [float(p[0]) for p in box]
            ys = [float(p[1]) for p in box]
            x, y = min(xs), min(ys)
            out.append(Line(str(text), conf,
                            x / factor, y / factor,
                            (max(xs) - x) / factor, (max(ys) - y) / factor))
    except ImportError:
        out = _recognize_tesseract(src, langs, min_confidence, factor)
    except OcrError:
        raise
    except Exception as exc:
        raise OcrError("RapidOCR 识别失败：%s" % exc)
    return out


def _recognize_tesseract(img, langs, min_confidence, factor=1):
    try:
        import pytesseract
    except ImportError as exc:
        raise OcrError(
            "没有可用的中文 OCR 后端：请安装 rapidocr-onnxruntime"
            "（pip install -r requirements.txt），或安装 pytesseract + "
            "tesseract.exe 与 chi_sim 训练数据。原始错误：%s" % exc
        )
    lang = "chi_sim+eng" if any("zh" in str(x).lower() for x in (langs or ())) else "eng"
    try:
        data = pytesseract.image_to_data(img, lang=lang, output_type=pytesseract.Output.DICT)
    except Exception as exc:
        raise OcrError("Tesseract 识别失败：%s" % exc)
    out = []
    for i, text in enumerate(data.get("text") or []):
        if not str(text).strip():
            continue
        conf = float(data["conf"][i]) / 100.0
        if conf < min_confidence:
            continue
        out.append(Line(str(text), conf,
                        float(data["left"][i]) / factor, float(data["top"][i]) / factor,
                        float(data["width"][i]) / factor, float(data["height"][i]) / factor))
    return out


FULLWIDTH = re.compile(r"[０-９Ａ-Ｚａ-ｚ＃％（）：；，．/]")


def normalize(text):
    """OCR 后的比对用归一化：去空白、全角转半角。"""
    s = unicodedata.normalize("NFKC", text)
    s = "".join(ch for ch in s if not ch.isspace())
    return s.lower()


def find_line(lines, needle, min_confidence=0.4):
    want = normalize(needle)
    best = None
    for line in lines:
        if line.confidence < min_confidence:
            continue
        if want in normalize(line.text):
            if best is None or line.confidence > best.confidence:
                best = line
    return best
