"""The curated HuRI events, one class per `huri.*` topic.

| topic                   | class             | wire   |
|-------------------------|-------------------|--------|
| huri.audio.in           | BytesEvent (core) | binary |
| huri.voice              | Voice             | json   |
| huri.transcript         | Transcript        | json   |
| huri.emotion            | Emotion           | json   |
| huri.emotion.out        | Expression        | json   |
| huri.partial_question   | PartialQuestion   | json   |
| huri.question           | RAGQuestion       | json   |
| huri.token              | Token             | json   |
| huri.audio.out          | Audio             | binary |
| huri.motion             | Motion            | binary |
| huri.lips.face          | FaceWeights       | binary |
| huri.status             | Status            | json   |

`Voice` only travels between modules inside the server. `Emotion` does too
(EMO -> EAG), and a client may subscribe to it to show what the server senses
while the user speaks.
"""

from huri_events.audio import Audio
from huri_events.emotion import Emotion, Expression
from huri_events.face import FaceWeights
from huri_events.motion import Motion
from huri_events.question import PartialQuestion, RAGQuestion
from huri_events.speech import Transcript, Voice
from huri_events.status import Status
from huri_events.text import Token

__all__ = [
    "Audio",
    "Emotion",
    "Expression",
    "FaceWeights",
    "Motion",
    "PartialQuestion",
    "RAGQuestion",
    "Status",
    "Token",
    "Transcript",
    "Voice",
]
