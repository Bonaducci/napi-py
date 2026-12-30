import io
import json
import sys
from fractions import Fraction
from types import SimpleNamespace


def test_vobsub_bitmap_tracks_are_decoded_and_ocrd(monkeypatch):
    import sys

    import numpy as np

    import napi.pgsrip_runner as pgsrip_runner
    import napi.vobsub_ocr as vobsub_ocr

    bitmap = bytes([0, 0, 0, 0, 0, 1, 1, 0])
    rect = SimpleNamespace(
        type=b"bitmap",
        x=10,
        y=20,
        width=4,
        height=2,
        planes=(memoryview(bitmap),),
    )
    subtitle_set = SimpleNamespace(
        pts=1_000_000,
        start_display_time=250,
        end_display_time=1750,
        rects=(rect,),
    )

    class FakePacket:
        pts = None
        time_base = None

        def decode(self):
            return [subtitle_set]

    class FakeContainer:
        streams = [SimpleNamespace(index=3, type="subtitle")]

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def demux(self, _stream):
            return [FakePacket()]

    class FakeEngine:
        def __init__(self, workers):
            assert workers == 2

        def prepare(self, _languages, reporter=None):
            assert reporter is not None

        def supports(self, _language):
            return True

        def recognize(self, items, _language, debug_dir=None):
            assert debug_dir is None
            assert len(items) == 1
            item = items[0]
            assert (item.start, item.end, item.x_offset, item.y_offset) == (1250, 2750, 10, 20)
            assert np.array_equal(item.bitmap, np.array([[0, 0]], dtype=np.uint8))
            return [SimpleNamespace(text="VobSub subtitle")]

    monkeypatch.setitem(sys.modules, "av", SimpleNamespace(open=lambda _path: FakeContainer()))
    monkeypatch.setattr(pgsrip_runner, "_enable_cuda", lambda: None)
    monkeypatch.setattr("pgsrip.engines.rapidocr.RapidOcrEngine", FakeEngine)

    assert vobsub_ocr.recognize_vobsub_tracks("movie.mkv", {3}, "pl", workers=2) == {
        3: "1\n00:00:01,250 --> 00:00:02,750\nVobSub subtitle\n"
    }


def test_vobsub_bitmap_subtitle_objects_use_packet_timestamps(monkeypatch):
    import sys

    import numpy as np

    import napi.pgsrip_runner as pgsrip_runner
    import napi.vobsub_ocr as vobsub_ocr

    rect = SimpleNamespace(
        type=SimpleNamespace(name="BITMAP"),
        x=10,
        y=20,
        width=4,
        height=2,
        planes=(memoryview(bytes([0, 0, 0, 0, 0, 1, 1, 0])),),
    )

    class FakePacket:
        pts = 100
        time_base = Fraction(1, 1000)
        duration = 2500

        def decode(self):
            return [rect]

    class FakeContainer:
        streams = [SimpleNamespace(index=3, type="subtitle")]

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def demux(self, _stream):
            return [FakePacket()]

    class FakeEngine:
        def __init__(self, workers):
            assert workers == 1

        def prepare(self, _languages, reporter=None):
            assert reporter is not None

        def supports(self, _language):
            return True

        def recognize(self, items, _language, debug_dir=None):
            assert len(items) == 1
            item = items[0]
            assert (item.start, item.end, item.x_offset, item.y_offset) == (100, 2600, 10, 20)
            assert np.array_equal(item.bitmap, np.array([[0, 0]], dtype=np.uint8))
            return [SimpleNamespace(text="VobSub subtitle")]

    monkeypatch.setitem(sys.modules, "av", SimpleNamespace(open=lambda _path: FakeContainer()))
    monkeypatch.setattr(pgsrip_runner, "_enable_cuda", lambda: None)
    monkeypatch.setattr("pgsrip.engines.rapidocr.RapidOcrEngine", FakeEngine)

    assert vobsub_ocr.recognize_vobsub_tracks("movie.mkv", {3}, "pl") == {
        3: "1\n00:00:00,100 --> 00:00:02,600\nVobSub subtitle\n"
    }


def test_vobsub_runner_json_escapes_text_for_legacy_console_encodings(monkeypatch):
    import napi.vobsub_ocr_runner as runner

    output_buffer = io.BytesIO()
    legacy_stdout = io.TextIOWrapper(output_buffer, encoding="cp1250", write_through=True)
    monkeypatch.setattr(sys, "stdout", legacy_stdout)
    monkeypatch.setattr(
        sys,
        "argv",
        ["napi.vobsub_ocr_runner", "--language", "pl", "--streams", "3", "movie.mkv"],
    )
    monkeypatch.setattr(runner, "recognize_vobsub_tracks", lambda *_args: {3: "œ"})

    runner.main()

    assert json.loads(output_buffer.getvalue().decode("cp1250")) == {"3": "œ"}
