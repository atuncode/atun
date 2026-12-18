"""image_read: OCR + a description only from a model that can see."""
import pytest
from PIL import Image, ImageDraw

from atun.tools import vision
from atun.tools.vision import describe, load, make_vision_tools, ocr, vision_capable


def make_png(tmp_path, size=(200, 100), name="a.png", text="HELLO 42"):
    im = Image.new("RGB", size, "white")
    ImageDraw.Draw(im).text((10, 40), text, fill="black")
    p = tmp_path / name
    im.save(p)
    return p


def test_vision_capable_only_when_known():
    assert vision_capable("gemini", "gemini-2.5-flash", {})
    assert vision_capable("ollama", "qwen2.5vl:7b", {})
    assert vision_capable("ollama", "llava", {})
    assert vision_capable("atun-model", "qwen3.8", {})            # the user's own server model: on by default
    assert not vision_capable("atun-model", "qwen3.8", {"ATUN_VISION": "0"})
    assert not vision_capable("ollama", "qwen3:8b", {})           # an unknown local text model: never handed an image
    assert vision_capable("ollama", "qwen3:8b", {"ATUN_VISION": "1"})
    assert not vision_capable("gemini", "gemini-2.5-flash", {"ATUN_VISION": "0"})


def test_load_shrinks_and_rejects_non_images(tmp_path):
    big = make_png(tmp_path, (4000, 2000), "big.png")
    png, kind, size = load(big)
    assert kind == "png" and size == (4000, 2000)
    import io

    from PIL import Image as I
    assert max(I.open(io.BytesIO(png)).size) <= vision.MAX_SIDE
    bad = tmp_path / "x.png"
    bad.write_text("not an image")
    with pytest.raises(ValueError):
        load(bad)


def test_ocr_missing_tool_is_reported_not_faked():
    assert ocr(b"x", have=lambda n: None) is None


class FakeLLM:
    def __init__(self): self.seen = None
    def invoke(self, msgs):
        self.seen = msgs[0].content
        class R:
            content = "<think>hm</think>A white box with the text HELLO 42"
        return R()


def test_describe_sends_the_image_and_strips_thinking():
    llm = FakeLLM()
    out = describe(llm, b"\x89PNG", "what text?")
    assert out == "A white box with the text HELLO 42"
    assert llm.seen[1]["type"] == "image_url" and llm.seen[1]["image_url"]["url"].startswith("data:image/png;base64,")


@pytest.fixture
def tool_for(tmp_path):
    from atun.runtime.session import Session
    sess = Session(root=tmp_path)
    return sess, make_vision_tools(sess, lambda f: f)[0]


def test_tool_text_only_model_gets_no_invented_description(tool_for, tmp_path, monkeypatch):
    sess, t = tool_for
    monkeypatch.setenv("ATUN_VISION", "0")
    make_png(tmp_path)
    out = t.invoke({"path": "a.png"})
    assert out.startswith("[image content below") and "200x100px" in out
    assert "cannot see images" in out


def test_tool_with_vision_model_returns_description(tool_for, tmp_path):
    sess, t = tool_for
    sess.vision_llm = FakeLLM()
    make_png(tmp_path)
    out = t.invoke({"path": "a.png", "question": "what text?"})
    assert "[what the model sees]" in out and "HELLO 42" in out


def test_tool_rejects_missing_and_bad_files(tool_for, tmp_path):
    sess, t = tool_for
    assert t.invoke({"path": "nope.png"}).startswith("error")
    (tmp_path / "bad.png").write_text("zzz")
    assert "cannot read" in t.invoke({"path": "bad.png"}) or "not a supported" in t.invoke({"path": "bad.png"})


def test_ocr_failure_is_an_error_not_empty_text():
    class R:
        returncode = 1
        stdout = ""
        stderr = "Error opening data file /x/eng.traineddata\n"
    with pytest.raises(RuntimeError) as e:
        ocr(b"x", run=lambda *a, **k: R(), have=lambda n: "/usr/bin/tesseract")
    assert "language data" in str(e.value)


def test_ocr_reads_real_text_when_tesseract_works(tmp_path):
    import shutil
    import subprocess
    if not shutil.which("tesseract") or subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True).stdout.count("\n") < 2:
        pytest.skip("tesseract with language data not installed")
    im = Image.new("RGB", (160, 30), "white")
    ImageDraw.Draw(im).text((5, 8), "ERROR 503", fill="black")
    p = tmp_path / "t.png"
    im.resize((960, 180)).save(p)
    assert "503" in (ocr(load(p)[0]) or "")
