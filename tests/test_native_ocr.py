import cv2
import numpy as np
import pytest

native = pytest.importorskip("ok_script_native")
pytestmark = pytest.mark.skipif(not hasattr(native, "ocr_preprocess"), reason="Native OCR needs 0.4+")


@pytest.mark.parametrize("detector", [False, True])
@pytest.mark.parametrize("channels", [3, 4])
def test_fused_input_matches_opencv_and_numpy(detector, channels):
    rng = np.random.default_rng(502)
    sizes = [(1, 1, 48, 320), (1, 256, 1, 256), (4, 2, 7, 3), (47, 131, 48, 134),
             (1080, 1920, 544, 960), (48, 320, 64, 320), (128, 256, 64, 128)]
    sizes.extend(rng.integers(1, 160, size=(60, 4)).tolist())
    for height, width, out_h, out_w in sizes:
        src = rng.integers(0, 256, (height, width + 7, channels), np.uint8)[:, 3:3+width, :3]
        if height == 1 and width == 256:
            src[:] = np.arange(256, dtype=np.uint8)[None, :, None]
        expected = cv2.resize(src, (out_w, out_h)).astype(np.float32)
        if detector:
            expected *= np.float32(1 / 255)
            expected -= np.array([.485, .456, .406], np.float32)
            expected /= np.array([.229, .224, .225], np.float32)
        else:
            expected /= 255
            expected -= .5
            expected /= .5
        output = np.full((3, out_h, out_w + 13), np.nan, np.float32)
        native.ocr_preprocess(src, output, out_w, detector)
        np.testing.assert_array_equal(output[:, :, :out_w], expected.transpose(2, 0, 1))
        assert not output[:, :, out_w:].any()


def test_ocr_preprocess_rejects_invalid_or_aliased_buffers():
    src = np.zeros((5, 7, 3), np.uint8)
    dst = np.empty((3, 5, 7), np.float32)
    for invalid in (src[:, ::-1], src[..., ::-1], src[:, :, 0], src.astype(np.float32), src[:0]):
        with pytest.raises(ValueError):
            native.ocr_preprocess(invalid, dst, 7, True)
    for invalid in (dst[..., :5], dst.astype(np.float64), dst[:2], dst[:, :, :0]):
        with pytest.raises(ValueError):
            native.ocr_preprocess(src, invalid, 5, False)
    with pytest.raises(ValueError):
        native.ocr_preprocess(src, dst, 8, False)
    with pytest.raises(ValueError):
        native.ocr_preprocess(np.ndarray(src.shape, np.uint8, buffer=dst), dst, 7, False)
    dst.flags.writeable = False
    with pytest.raises(ValueError):
        native.ocr_preprocess(src, dst, 7, False)
