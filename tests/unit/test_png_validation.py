"""Unit tests for validate_and_normalize_png (C1 regression suite)."""
from io import BytesIO

from PIL import Image

from mgba_mcp.emulator import validate_and_normalize_png

# Valid minimal PNG (1x1 black pixel): signature + IHDR + IDAT + IEND
VALID_PNG_1X1 = bytes([
    0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A,  # PNG signature
    0x00, 0x00, 0x00, 0x0D, 0x49, 0x48, 0x44, 0x52,  # IHDR chunk length + type
    0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01,  # 1x1 dimensions
    0x08, 0x02, 0x00, 0x00, 0x00, 0x90, 0x77, 0x53,  # bit depth, color type + CRC
    0xDE, 0x00, 0x00, 0x00, 0x0C, 0x49, 0x44, 0x41,  # IDAT chunk
    0x54, 0x08, 0xD7, 0x63, 0xF8, 0x00, 0x00, 0x00,
    0x01, 0x00, 0x01, 0x00, 0x05, 0xFE, 0xF4, 0xDC,
    0x00, 0x00, 0x00, 0x00, 0x49, 0x45, 0x4E, 0x44,  # IEND chunk
    0xAE, 0x42, 0x60, 0x82,
])


def _make_png(size: int = 16) -> bytes:
    """Render a solid-color RGB PNG (validator requires 10..500 px)."""
    img = Image.new("RGB", (size, size), color=(10, 200, 30))
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_valid_png_passes_and_normalizes():
    data, err = validate_and_normalize_png(_make_png())
    assert data is not None, err
    assert len(data) > 0
    # normalized output must itself be a valid PNG (signature + IEND chunk with CRC after)
    assert data.startswith(b"\x89PNG") and data[-8:-4] == b"IEND"


def test_valid_non_rgb_png_is_normalized_to_rgb():
    img = Image.new("RGBA", (16, 16), color=(255, 0, 0, 128))
    buf = BytesIO()
    img.save(buf, format="PNG")
    data, err = validate_and_normalize_png(buf.getvalue())
    assert data is not None, err
    decoded = Image.open(BytesIO(data))
    assert decoded.mode == "RGB"


def test_garbage_bytes_rejected_without_exception():
    data, _ = validate_and_normalize_png(b"not a png at all")
    assert data is None

    data, _ = validate_and_normalize_png(b"")
    assert data is None

    data, _ = validate_and_normalize_png(b"GIF89a" + b"\x00" * 100)
    assert data is None


def test_truncated_png_rejected():
    good = _make_png()
    data, _ = validate_and_normalize_png(good[:-4])   # missing IEND CRC
    assert data is None
    data, _ = validate_and_normalize_png(good[:-12])  # missing IEND chunk
    assert data is None


def test_1x1_valid_png_rejected_as_too_small():
    # well-formed PNG below the 10x10 floor is rejected (validator contract)
    data, _ = validate_and_normalize_png(VALID_PNG_1X1)
    assert data is None
