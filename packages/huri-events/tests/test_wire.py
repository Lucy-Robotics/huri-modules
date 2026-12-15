"""Every curated event survives its wire format, and huri-events owns huri.*."""

import json
from importlib.metadata import entry_points

import numpy as np
import pytest
from huri_events import (
    Audio,
    Emotion,
    Motion,
    PartialQuestion,
    RAGQuestion,
    Status,
    Token,
    Transcript,
    Voice,
)

from huri_core.core.events import BytesEvent


def roundtrip(event):
    return type(event).from_wire(event.to_wire())


@pytest.mark.parametrize(
    "event",
    [
        Transcript("hello robot", True),
        Token("Hel", False),
        Token("", True),
        BytesEvent(b"\x00\x01\x02\x03"),
        Status("error", "module_failed", "rag failed: ConnectError", "rag"),
        Status("warning", "memory_offline", "I can't use my memory right now."),
    ],
    ids=lambda e: type(e).__name__,
)
def test_simple_events_roundtrip(event):
    assert roundtrip(event) == event


def test_question_roundtrips_with_and_without_emotion():
    emotion = Emotion("neu", 0.9, {"neu": 0.9, "ang": 0.1}, True)
    for question in (
        RAGQuestion(Transcript("hi", True), None),
        RAGQuestion(Transcript("hi", True), emotion),
    ):
        assert roundtrip(question) == question


def test_typed_question_shorthand():
    assert RAGQuestion.from_wire({"text": "hi"}) == RAGQuestion(Transcript("hi", True))


def test_audio_roundtrip_keeps_samples_and_timing():
    audio = Audio(np.linspace(-1, 1, 480, dtype=np.float32), 24000, True, 1.25)
    back = roundtrip(audio)
    assert (back.sample_rate, bool(back.end), back.pts) == (24000, True, 1.25)
    np.testing.assert_array_equal(back.data, audio.data)


def test_motion_roundtrip_and_truncation():
    frames = 3
    motion = Motion(
        poses=np.arange(frames * 165, dtype=np.float32).reshape(frames, 165),
        expressions=np.ones((frames, 100), dtype=np.float32),
        trans=np.zeros((frames, 3), dtype=np.float32),
        pts=0.5,
    )
    back = roundtrip(motion)
    np.testing.assert_array_equal(back.poses, motion.poses)
    assert (back.fps, back.pts) == (motion.fps, 0.5)
    with pytest.raises(ValueError, match="truncated"):
        Motion.from_wire(motion.to_wire()[:-4])


def test_internal_events_are_constructible():
    assert Voice(None).data is None
    assert PartialQuestion(Transcript("a", True), None).emotion is None


def test_huri_events_registers_every_curated_topic():
    eps = {ep.name: ep for ep in entry_points(group="huri.events")}
    curated = {name for name in eps if name.startswith("huri.")}
    assert curated == {
        "huri.audio.in",
        "huri.audio.out",
        "huri.voice",
        "huri.transcript",
        "huri.emotion",
        "huri.emotion.out",
        "huri.partial_question",
        "huri.question",
        "huri.token",
        "huri.motion",
        "huri.lips.face",
        "huri.status",
    }
    dists = {getattr(eps[name].dist, "name", None) for name in curated}
    assert dists == {"huri-events"}


def test_motion_survives_the_wire():
    """from_wire used to drop the body, yielding a zero-frame Motion."""
    frames = 4
    original = Motion(
        poses=np.arange(frames * 165, dtype=np.float32).reshape(frames, 165),
        expressions=np.arange(frames * 100, dtype=np.float32).reshape(frames, 100),
        trans=np.arange(frames * 3, dtype=np.float32).reshape(frames, 3),
        pts=1.5,
    )
    decoded = roundtrip(original)

    assert decoded.pts == pytest.approx(original.pts)
    assert decoded.fps == original.fps
    np.testing.assert_array_equal(decoded.poses, original.poses)
    np.testing.assert_array_equal(decoded.expressions, original.expressions)
    np.testing.assert_array_equal(decoded.trans, original.trans)


def test_emotion_goes_on_the_wire_as_json():
    """A client may subscribe to huri.emotion (a page shows what the server
    senses). EMO's classifier hands back numpy floats, which json cannot
    encode: to_wire() turns them into plain floats."""
    emotion = Emotion("hap", np.float32(0.75), {"hap": np.float32(0.75)}, True)
    wire = json.loads(json.dumps(emotion.to_wire()))
    assert wire == {
        "label": "hap",
        "confidence": 0.75,
        "scores": {"hap": 0.75},
        "end": True,
    }
    assert Emotion.from_wire(wire) == Emotion("hap", 0.75, {"hap": 0.75}, True)


def test_question_says_whether_its_emotion_is_the_previous_message_s():
    """QAG's parallel mode: the emotion of a message lands after its question
    left, so it goes with the next one, flagged."""
    emotion = Emotion("sad", 0.6, {"sad": 0.6}, True)
    question = RAGQuestion(Transcript("hi", True), emotion, emotion_earlier=True)
    assert roundtrip(question) == question
    assert question.to_wire()["emotion_earlier"] is True
    # A producer on huri-events 0.1 sends no such key: the emotion is the
    # question's own.
    wire = {"transcript": {"text": "hi", "end": True}, "emotion": None}
    assert RAGQuestion.from_wire(wire) == RAGQuestion(Transcript("hi", True))
    assert RAGQuestion.from_wire(wire).emotion_earlier is False


def test_voice_frame_goes_on_the_wire_as_json():
    frame = np.array([0.5, -0.25, 0.0, 1.0], np.float32)
    wire = Voice(frame).to_wire()
    assert json.loads(json.dumps(wire)) == {"data": [0.5, -0.25, 0.0, 1.0]}


def test_voice_end_marker_goes_on_the_wire_as_null():
    assert json.dumps(Voice(None).to_wire()) == '{"data": null}'
    assert roundtrip(Voice(None)) == Voice(None)


def test_voice_comes_back_from_the_wire_as_float32():
    frame = np.array([0.1, 0.2], np.float32)
    back = Voice.from_wire(json.loads(json.dumps(Voice(frame).to_wire())))
    assert back.data.dtype == np.float32
    np.testing.assert_array_equal(back.data, frame)
