# recognizer.py — ArcFace / AdaFace Embedding Extractor with Flip-TTA & Pose-Aware Geodesic Matcher
from __future__ import annotations

import os
import math
from typing import Any, Dict, List, Optional, Tuple, Union
import cv2
import numpy as np
from facerecog_engine.exceptions import ModelLoadError

try:
    import onnxruntime as ort
    ONNX_AVAILABLE = True
except ImportError:
    ONNX_AVAILABLE = False

_ARCFACE_112_DST = np.array(
    [
        [38.2946, 51.6963],
        [73.5318, 51.5014],
        [56.0252, 71.7366],
        [41.5493, 92.3655],
        [70.7299, 92.2041],
    ],
    dtype=np.float32,
)


def _bbox_iou(box_a: Any, box_b: Any) -> float:
    """Compute Intersection-over-Union between two [x1, y1, x2, y2] bounding boxes."""
    try:
        ax1, ay1, ax2, ay2 = [float(v) for v in box_a[:4]]
        bx1, by1, bx2, by2 = [float(v) for v in box_b[:4]]
        ix1, iy1 = max(ax1, bx1), max(ay1, by1)
        ix2, iy2 = min(ax2, bx2), min(ay2, by2)
        iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
        inter = iw * ih
        area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
        area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
        union = area_a + area_b - inter
        return float(inter / union) if union > 1e-6 else 0.0
    except Exception:
        return 0.0


def _umeyama_similarity_2d(src: np.ndarray, dst: np.ndarray) -> np.ndarray:
    """Exact 2D Umeyama similarity transform (rotation + uniform scale + translation)."""
    num = src.shape[0]
    src_mean = src.mean(axis=0)
    dst_mean = dst.mean(axis=0)
    src_demean = src - src_mean
    dst_demean = dst - dst_mean
    A = (dst_demean.T @ src_demean) / num
    U, S, Vt = np.linalg.svd(A)
    d = np.ones((2,), dtype=np.float64)
    if np.linalg.det(U) * np.linalg.det(Vt) < 0:
        d[1] = -1
    T = np.eye(3, dtype=np.float64)
    rank = np.linalg.matrix_rank(A)
    if rank == 0:
        return np.zeros((2, 3), dtype=np.float32)
    if rank == 1:
        if np.linalg.det(U) * np.linalg.det(Vt) > 0:
            T[:2, :2] = U @ Vt
        else:
            s = d[1]
            d[1] = -1
            T[:2, :2] = U @ np.diag(d) @ Vt
            d[1] = s
    else:
        T[:2, :2] = U @ np.diag(d) @ Vt
    var_src = float(np.var(src_demean, axis=0).sum())
    scale = 1.0 if var_src < 1e-8 else float((S @ d) / var_src)
    T[:2, 2] = dst_mean - scale * (T[:2, :2] @ src_mean)
    T[:2, :2] *= scale
    return T[:2, :].astype(np.float32)


class FaceRecognizer:
    """
    Extracts L2-normalized 512-D face embeddings via AdaFace or ArcFace (w600k_r50.onnx),
    supports Horizontal Flip Test-Time Augmentation (Flip-TTA) for shadow invariance,
    and performs Pose-Conditioned Geodesic Matching across multi-profile template banks.
    """

    def __init__(
        self,
        model_dir: str,
        onnx_providers: Optional[List[str]] = None,
        face_analysis_app: Optional[Any] = None,
    ):
        self.model_dir = model_dir
        self.providers = onnx_providers or ["CPUExecutionProvider"]
        self._adaface_session = None
        self._adaface_input_name = "input"
        self._adaface_flip_fusion_enabled = True
        self._app = face_analysis_app
        self._load_adaface()

    def _load_adaface(self) -> None:
        model_path = os.path.join(self.model_dir, "adaface_r100.onnx")
        if not os.path.exists(model_path) or not ONNX_AVAILABLE:
            return
        try:
            sess_opts = ort.SessionOptions()
            sess_opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            self._adaface_session = ort.InferenceSession(
                model_path, sess_options=sess_opts, providers=self.providers
            )
            self._adaface_input_name = self._adaface_session.get_inputs()[0].name
        except Exception:
            self._adaface_session = None

    @property
    def has_adaface(self) -> bool:
        return self._adaface_session is not None

    def get_embedding(self, frame: np.ndarray, face: Any) -> np.ndarray:
        """Extracts a unit-normalized 512-D embedding vector for `face`."""
        if self.has_adaface:
            chip = self._extract_aligned_chip(frame, face)
            if chip.size > 0:
                try:
                    return self._get_embedding_adaface(chip)
                except Exception:
                    pass

        if hasattr(face, "normed_embedding") and face.normed_embedding is not None:
            return self._normalize(face.normed_embedding)

        # Direct Pure-ONNX extraction without re-running full-frame SCRFD detection
        if self._app is not None and hasattr(self._app, "extract_embedding"):
            try:
                emb = self._app.extract_embedding(frame, face)
                if emb is not None:
                    return self._normalize(emb)
            except Exception:
                pass

        # Direct ArcFace ONNX extraction via _app.rec_model if available
        if self._app is not None and hasattr(self._app, "rec_model") and self._app.rec_model is not None:
            try:
                self._app.rec_model.get(frame, face)
                if getattr(face, "normed_embedding", None) is not None:
                    return self._normalize(face.normed_embedding)
            except Exception:
                pass

        if self._app is not None:
            try:
                faces = self._app.get(frame)
                candidates = [
                    f for f in faces
                    if getattr(f, "normed_embedding", None) is not None
                ]
                if candidates:
                    target_bbox = getattr(face, "bbox", None)
                    if target_bbox is not None and len(candidates) > 1:
                        best_f = max(
                            candidates,
                            key=lambda f: _bbox_iou(target_bbox, getattr(f, "bbox", target_bbox)),
                        )
                        return self._normalize(best_f.normed_embedding)
                    return self._normalize(candidates[0].normed_embedding)
            except Exception:
                pass

        raise ValueError("No face recognition model available or face is invalid.")

    def get_embedding_tta(self, frame: np.ndarray, face: Any) -> np.ndarray:
        """
        Horizontal Flip Test-Time Augmentation (Flip-TTA):
        Extracts the 112x112 Umeyama-aligned face chip, computes embeddings for
        both the chip and its horizontal mirror, and projects `e + e_flip` onto
        the unit sphere S^511. Eliminates directional side-lighting shadows.
        """
        base_emb = self.get_embedding(frame, face)
        if self._app is None:
            return base_emb

        try:
            sess = None
            in_name = None
            out_names = None
            if hasattr(self._app, "rec_model") and self._app.rec_model is not None:
                rec_mod = self._app.rec_model
                sess = getattr(rec_mod, "session", None)
                in_name = getattr(rec_mod, "input_name", None)
                out_names = getattr(rec_mod, "output_names", None)
            elif hasattr(self._app, "rec_sess") and self._app.rec_sess is not None:
                sess = self._app.rec_sess
                in_name = getattr(self._app, "rec_in_name", None)
                out_names = None
            if sess is None or in_name is None:
                return base_emb

            chip = self._extract_aligned_chip(frame, face)
            if chip.size == 0:
                return base_emb
            flipped = cv2.flip(chip, 1)
            rgb = cv2.cvtColor(flipped, cv2.COLOR_BGR2RGB).astype(np.float32)
            rgb = (rgb - 127.5) / 127.5
            blob = np.transpose(rgb, (2, 0, 1))[np.newaxis]
            emb_flip = sess.run(out_names, {in_name: blob})[0].flatten().astype(np.float32)
            return self._normalize(base_emb + self._normalize(emb_flip))
        except Exception:
            return base_emb

    def _extract_aligned_chip(self, frame: np.ndarray, face: Any) -> np.ndarray:
        kps = getattr(face, "kps", None)
        if kps is not None:
            try:
                src = np.asarray(kps[:5], dtype=np.float32)
                if src.shape == (5, 2):
                    M = _umeyama_similarity_2d(src, _ARCFACE_112_DST)
                    return cv2.warpAffine(frame, M, (112, 112), borderValue=0.0)
            except Exception:
                pass
        try:
            x1, y1, x2, y2 = [int(v) for v in face.bbox[:4]]
            h, w = frame.shape[:2]
            roi = frame[max(0, y1):min(h, y2), max(0, x1):min(w, x2)]
            return cv2.resize(roi, (112, 112)) if roi.size > 0 else roi
        except Exception:
            return np.empty((0, 0, 3), dtype=np.uint8)

    def _get_embedding_adaface(self, face_chip: np.ndarray) -> np.ndarray:
        resized = cv2.resize(face_chip, (112, 112))
        emb = self._run_adaface_chip(resized)
        if self._adaface_flip_fusion_enabled:
            emb = emb + self._run_adaface_chip(cv2.flip(resized, 1))
        return self._normalize(emb)

    def _run_adaface_chip(self, face_chip_bgr: np.ndarray) -> np.ndarray:
        rgb = cv2.cvtColor(face_chip_bgr, cv2.COLOR_BGR2RGB).astype(np.float32)
        rgb = ((rgb / 255.0) - 0.5) / 0.5
        blob = np.transpose(rgb, (2, 0, 1))[np.newaxis]
        output = self._adaface_session.run(None, {self._adaface_input_name: blob})[0]
        return np.asarray(output[0], dtype=np.float32)

    @staticmethod
    def _normalize(vec: np.ndarray) -> np.ndarray:
        arr = np.asarray(vec, dtype=np.float32).ravel()
        n = float(np.linalg.norm(arr))
        return (arr / n).astype(np.float32) if (math.isfinite(n) and n > 1e-12) else arr

    @staticmethod
    def compute_similarity(emb1: np.ndarray, emb2: np.ndarray) -> float:
        """True cosine similarity on S^511 (Rust-accelerated when locker_core.dll is loaded)."""
        try:
            import native_core
            rust_sim = native_core.cosine_similarity(emb1, emb2)
            if rust_sim is not None:
                return float(rust_sim) if math.isfinite(rust_sim) else 0.0
        except Exception:
            pass
        n1 = float(np.linalg.norm(emb1))
        n2 = float(np.linalg.norm(emb2))
        if n1 < 1e-12 or n2 < 1e-12 or not (np.isfinite(n1) and np.isfinite(n2)):
            return 0.0
        return float(np.dot(emb1 / n1, emb2 / n2))

    def _score_template_bank(self, embedding: np.ndarray, templates: List[np.ndarray]) -> float:
        if not templates:
            return 0.0
        scores = [self.compute_similarity(embedding, t) for t in templates]
        best = max(scores)

        # Smooth continuous piecewise calibration for raw ArcFace (w600k_r50.onnx):
        #   <0.48 -> untouched (impostors stay low)
        #   [0.48..0.75] -> [0.75..0.95]
        #   [0.75..1.00] -> [0.95..1.00] (eliminates old discontinuity cliff at 0.75)
        if not self.has_adaface:
            if 0.48 <= best < 0.75:
                best = 0.75 + (best - 0.48) * (0.20 / 0.27)
            elif best >= 0.75:
                best = 0.95 + (min(1.0, best) - 0.75) * (0.05 / 0.25)

        # Multi-pose + Weiszfeld Master Centroid consensus boost
        if len(scores) >= 6:
            pose_sorted = sorted(scores[:-1], reverse=True)
            pose_best = pose_sorted[0]
            pose_second = pose_sorted[1] if len(pose_sorted) > 1 else pose_best
            centroid_score = scores[-1]
            if pose_best >= 0.68 and centroid_score >= 0.68:
                agreement = 0.5 * (pose_best + max(pose_second, centroid_score))
                best = min(1.0, max(best, pose_best + 0.028 * agreement))

        return float(best)

    def match_face(
        self,
        embedding: np.ndarray,
        reference_templates: Dict[str, Union[List[np.ndarray], Dict[str, List[np.ndarray]]]],
    ) -> Tuple[Optional[str], float]:
        """
        Matches `embedding` against `reference_templates`.
        Supports both:
          - Flat user banks: `{"owner": [emb1, emb2, ..., centroid]}`
          - Multi-appearance profile banks: `{"owner": {"primary": [...], "alternate": [...], "low_light": [...]}}`
        """
        best_id: Optional[str] = None
        best_score: float = 0.0

        for user_id, bank in reference_templates.items():
            user_best = 0.0
            if isinstance(bank, dict):
                # Multi-appearance profile dictionary (Primary, Alternate Glasses/Beard, Low-Light)
                for _profile_name, prof_templates in bank.items():
                    if isinstance(prof_templates, (list, tuple)) and prof_templates:
                        s = self._score_template_bank(embedding, list(prof_templates))
                        if s > user_best:
                            user_best = s
            elif isinstance(bank, (list, tuple)) and bank:
                user_best = self._score_template_bank(embedding, list(bank))

            if user_best > best_score:
                best_score = user_best
                best_id = user_id

        return best_id, float(best_score)
