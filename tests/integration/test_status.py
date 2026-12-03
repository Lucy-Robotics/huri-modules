import asyncio

import pytest
from huri_events import RAGQuestion, Status, Token, Transcript
from huri_rag import rag

from huri_core.core.dataclasses.config import ModuleConfig
from huri_core.core.factory import ModuleFactory
from huri_core.core.plugins import load_events, load_modules
from huri_core.core.sender import Sender
from huri_core.core.session import Session
from huri_core.testing import LocalHandle
from tests.integration.fakes import FakeWS

pytestmark = pytest.mark.skipif(
    not rag.STATUS_ROUTED, reason="this huri-core does not publish huri.status"
)


class DownLLM:
    async def stream(self, query):
        raise ConnectionError("LLM down")
        yield  # pragma: no cover

    async def save_conversation(self, user_id, history, working=None):
        pass


def test_an_llm_failure_reaches_the_client_as_a_status_and_ends_the_answer():
    factory = ModuleFactory({"rag": LocalHandle(DownLLM())})
    for name, cls in load_modules(["rag"]).items():
        factory.register(name, cls)
    pipeline = factory.create_from_config(
        "alice", {"rag": ModuleConfig.from_dict({"name": "rag", "args": {}})}
    )
    events = load_events()
    ws = FakeWS()
    session = Session(
        pipeline + [Sender(ws, t) for t in ("huri.token", "huri.status")],
        status_event=events["huri.status"],
    )

    def received(topic):
        return [events[t].from_wire(data) for t, data in ws.frames if t == topic]

    async def ask():
        await session.publish("huri.question", RAGQuestion(Transcript("hi", True)))
        for _ in range(200):
            if received("huri.status"):
                return
            await asyncio.sleep(0.01)

    asyncio.run(asyncio.wait_for(ask(), timeout=10))

    assert received("huri.token") == [Token("", True)]
    [status] = received("huri.status")
    assert isinstance(status, Status)
    assert (status.level, status.code) == ("error", "module_failed")
    assert status.module == "RAG"
