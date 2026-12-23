"""Optional inference integrations. Importing this module needs only Python."""
from .config import get_data_dir
from .face_gallery import normalize

PRIORITY = ["CUDAExecutionProvider", "CoreMLExecutionProvider", "CPUExecutionProvider"]


def select_onnx_providers(available_providers=None, preferred=None) -> list[str]:
    if available_providers is None:
        try:
            import onnxruntime
        except ImportError:
            available_providers = []
        else:
            available_providers = onnxruntime.get_available_providers()
    if isinstance(preferred, str):
        preferred = [preferred]
    order = preferred or PRIORITY
    return list(dict.fromkeys([p for p in order if p in available_providers and p != PRIORITY[-1]]
                              + [PRIORITY[-1]]))


def augment_image_variants(bgr_img):
    import cv2
    import numpy as np
    gray = cv2.cvtColor(bgr_img, cv2.COLOR_BGR2GRAY)
    return {"orig": bgr_img, "flip": cv2.flip(bgr_img, 1),
            "ir_gray": cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR),
            "shadow": np.clip(bgr_img * 0.78, 0, 255).astype(bgr_img.dtype)}


class InsightFaceEmbedder:
    def __init__(self, models_dir=None, preferred=None):
        self.models_dir = str(models_dir or get_data_dir())
        self.preferred = preferred
        self._app = None

    def extract_embeddings(self, bgr_img):
        if self._app is None:
            from insightface.app import FaceAnalysis
            self._app = FaceAnalysis(name="buffalo_l", root=self.models_dir,
                                     allowed_modules=["detection", "recognition"],
                                     providers=select_onnx_providers(preferred=self.preferred))
            self._app.prepare(ctx_id=0, det_size=(640, 640))
        return [normalize(face.embedding) for face in self._app.get(bgr_img)]

    def enroll_photo_with_augmentations(self, gallery, bgr_img, name, role="friend"):
        vectors = []
        for image in augment_image_variants(bgr_img).values():
            faces = self.extract_embeddings(image)
            if len(faces) != 1:
                raise ValueError("Use a photo with exactly one detectable face")
            vectors.append(faces[0])
        return [gallery.add_embedding(name, vec, source="photo", role=role) for vec in vectors]
