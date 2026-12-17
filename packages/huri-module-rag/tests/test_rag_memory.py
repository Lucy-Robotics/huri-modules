"""RAG's three memories: short-term (the last turns, verbatim), working (what
the turns pushed out of it are folded into) and long-term (what the session
leaves behind, saved at the end).
"""

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from huri_events.question import RAGQuestion
from huri_events.speech import Transcript
from huri_rag.rag import RAG, RAGDeploymentConfig, RAGHandle, WorkingMemory, _ago

from huri_core.testing import LocalHandle, ModuleHarness


class FakeLLM:
    """Answers each question with "re: <question>"; folds by listing the
    folded questions as notes; records what it is sent."""

    def __init__(self):
        self.queries = []
        self.folds = []
        self.saved = None

    async def stream(self, query):
        self.queries.append(query)
        yield f"re: {query.question}"

    async def fold_into_working_memory(self, working, turns):
        self.folds.append(turns)
        asked = [m["content"] for m in turns if m["role"] == "user"]
        return WorkingMemory(summary="so far", notes=working.notes + asked)

    async def save_conversation(self, user_id, history, working=None):
        self.saved = (user_id, history, working)


def _talk(*questions, max_history_turns=2, **args):
    fake = FakeLLM()
    harness = ModuleHarness(
        RAG,
        handle=LocalHandle(fake),
        user_id="u",
        max_history_turns=max_history_turns,
        **args,
    )

    async def session():
        for q in questions:  # one after the other, like a conversation
            await harness.feed(RAGQuestion(Transcript(q, True), None))
        await harness.finalize()

    asyncio.run(session())
    return fake


def test_short_term_memory_keeps_the_last_turns_verbatim():
    fake = _talk("a", "b", "c", "d")
    last = fake.queries[-1]
    assert [m["content"] for m in last.history] == ["b", "re: b", "c", "re: c"]


def test_nothing_is_folded_while_short_term_memory_has_room():
    fake = _talk("a", "b")
    assert fake.folds == []
    assert not fake.queries[-1].working


def test_turns_pushed_out_of_short_term_memory_go_to_working_memory():
    fake = _talk("a", "b", "c", "d")
    assert fake.folds == [
        [{"role": "user", "content": "a"}, {"role": "assistant", "content": "re: a"}],
        [{"role": "user", "content": "b"}, {"role": "assistant", "content": "re: b"}],
    ]
    # "c" pushed "a" out: the question after it has "a" in working memory.
    assert fake.queries[3].working.notes == ["a"]


def test_the_session_leaves_both_memories_to_long_term_memory():
    fake = _talk("a", "b", "c", "d")
    user_id, history, working = fake.saved
    assert user_id == "u"
    assert [m["content"] for m in history] == ["c", "re: c", "d", "re: d"]
    assert working.notes == ["a", "b"]


def test_short_term_memory_alone_forgets_what_leaves_it():
    fake = _talk("a", "b", "c", memory="short")
    history = fake.queries[-1].history
    assert [m["content"] for m in history] == ["a", "re: a", "b", "re: b"]
    assert fake.folds == [] and fake.saved is None
    assert fake.queries[-1].long_term is False


def test_working_memory_alone_takes_each_exchange_at_once():
    fake = _talk("a", "b", "c", memory="working")
    assert [q.history for q in fake.queries] == [[], [], []]
    assert fake.queries[-1].working.notes == ["a", "b"]
    assert fake.saved is None


def test_long_term_memory_alone_still_saves_the_last_turns():
    fake = _talk("a", "b", "c", memory=["long"])
    assert [q.history for q in fake.queries] == [[], [], []]
    assert fake.folds == []
    assert fake.queries[-1].long_term is True
    _, history, working = fake.saved
    assert [m["content"] for m in history] == ["b", "re: b", "c", "re: c"]
    assert not working


def test_short_and_long_without_working_memory():
    fake = _talk("a", "b", "c", memory="short, long")
    assert fake.folds == []
    assert [m["content"] for m in fake.saved[1]] == ["b", "re: b", "c", "re: c"]


def test_no_memory_at_all_is_a_stateless_answerer():
    fake = _talk("a", "b", "c", memory=[])
    assert [q.history for q in fake.queries] == [[], [], []]
    assert fake.folds == [] and fake.saved is None
    assert not fake.queries[-1].working and fake.queries[-1].long_term is False


def test_an_unknown_memory_is_refused():
    with pytest.raises(ValueError, match="Unknown memory"):
        _talk("a", memory="short,episodic")


class GatedLLM(FakeLLM):
    """FakeLLM whose answer to "a" and folds wait to be let through, to ask
    questions while one is answered or folded."""

    def __init__(self):
        super().__init__()
        self.log = []
        self.answer_gate = asyncio.Event()
        self.fold_gate = asyncio.Event()
        self.folding = asyncio.Event()
        self.blocked_question = "a"
        self.answer_started = asyncio.Event()
        self.blocked_token = None
        self.block_before_first_token = False

    async def stream(self, query):
        self.log.append(f"start {query.question}")
        if query.question == self.blocked_question:
            if self.block_before_first_token:
                self.queries.append(query)
            elif self.blocked_token is None:
                async for delta in super().stream(query):
                    yield delta
            else:
                self.queries.append(query)
                yield self.blocked_token
            self.answer_started.set()
            await self.answer_gate.wait()
            self.log.append(f"end {query.question}")
            return
        async for delta in super().stream(query):
            yield delta
        self.log.append(f"end {query.question}")

    async def fold_into_working_memory(self, working, turns):
        self.folding.set()
        await self.fold_gate.wait()
        return await super().fold_into_working_memory(working, turns)


class CancellableStream:
    """Wrap an async iterator with the cancel() interface used by Ray."""

    def __init__(self, iterator):
        self._iterator = iterator
        self.cancel_called = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self._iterator.__anext__()

    def cancel(self):
        self.cancel_called = True


class CancellableHandle:
    """Test handle that mimics Ray's streaming interface."""

    def __init__(self, fake):
        self.fake = fake
        self.stream = SimpleNamespace(remote=self._remote)
        self.fold_into_working_memory = SimpleNamespace(
            remote=fake.fold_into_working_memory
        )
        self.save_conversation = SimpleNamespace(remote=fake.save_conversation)

    def options(self, **kwargs):
        return self

    def _remote(self, query):
        return CancellableStream(self.fake.stream(query))


def _harness(fake, **args):
    return ModuleHarness(RAG, handle=LocalHandle(fake), user_id="u", **args)


def _ask(harness, question):
    return asyncio.create_task(
        harness.feed(RAGQuestion(Transcript(question, True), None))
    )


def test_a_question_asked_during_an_answer_waits_for_it():
    async def session():
        fake = GatedLLM()
        harness = _harness(fake)
        a = _ask(harness, "a")
        await asyncio.sleep(0)
        b = _ask(harness, "b")
        await asyncio.sleep(0.01)
        assert fake.log == ["start a"]  # "b" waits for "a"'s answer
        fake.answer_gate.set()
        await asyncio.gather(a, b)
        return fake

    fake = asyncio.run(session())
    assert fake.log == ["start a", "end a", "start b", "end b"]
    # ...so its LLM knows the exchange it waited for.
    assert [m["content"] for m in fake.queries[1].history] == ["a", "re: a"]


def test_a_question_asked_during_a_fold_is_answered_and_sees_the_folded_turns():
    async def session():
        fake = GatedLLM()
        fake.answer_gate.set()
        harness = _harness(fake, max_history_turns=1)
        await _ask(harness, "a")
        b = _ask(harness, "b")  # pushes "a" out: its fold waits
        await fake.folding.wait()
        c = _ask(harness, "c")
        async with asyncio.timeout(1):  # answered while "a" is being folded
            while "end c" not in fake.log:
                await asyncio.sleep(0)
        fake.fold_gate.set()
        await asyncio.gather(b, c)
        await _ask(harness, "d")
        return fake

    fake = asyncio.run(session())
    during, after = fake.queries[2], fake.queries[3]
    # "a" is not in working memory yet, so it is still sent verbatim.
    assert [m["content"] for m in during.history] == ["a", "re: a", "b", "re: b"]
    assert not during.working
    assert [m["content"] for m in after.history] == ["c", "re: c"]
    assert after.working.notes == ["a", "b"]


def test_a_session_ending_during_a_fold_saves_the_turns_being_folded():
    async def session():
        fake = GatedLLM()
        fake.answer_gate.set()
        harness = _harness(fake, max_history_turns=1)
        await _ask(harness, "a")
        b = _ask(harness, "b")
        await fake.folding.wait()
        b.cancel()  # the client left: the server cancels the session's tasks
        await asyncio.gather(b, return_exceptions=True)
        await asyncio.wait_for(harness.finalize(), 1)
        return fake

    fake = asyncio.run(session())
    _, history, working = fake.saved
    assert [m["content"] for m in history] == ["a", "re: a", "b", "re: b"]
    assert not working


def _turn(question):
    return [
        {"role": "user", "content": question},
        {"role": "assistant", "content": f"re: {question}"},
    ]


def test_a_fold_survives_an_interruption_of_the_next_answer():
    async def session():
        fake = GatedLLM()
        fake.answer_gate.set()
        harness = _harness(fake, max_history_turns=1)
        await _ask(harness, "a")
        b = _ask(harness, "b")  # pushes "a" out: its fold waits
        await asyncio.wait_for(fake.folding.wait(), 1)
        b.cancel()  # the session interrupts "huri.token"
        await asyncio.gather(b, return_exceptions=True)
        fake.fold_gate.set()
        await asyncio.wait_for(_ask(harness, "c"), 1)
        await asyncio.wait_for(_ask(harness, "d"), 1)
        return fake

    fake = asyncio.run(session())
    # "a" folded once, by the fold the interrupt did not stop
    assert fake.folds == [_turn("a"), _turn("b"), _turn("c")]
    assert fake.queries[3].working.notes == ["a", "b"]
    assert [m["content"] for m in fake.queries[3].history] == ["c", "re: c"]


def test_cancellation_does_not_wait_for_a_blocked_fold():
    async def session():
        fake = GatedLLM()
        fake.answer_gate.set()
        harness = ModuleHarness(
            RAG,
            handle=CancellableHandle(fake),
            user_id="u",
        )

        # Fill the six-turn short-term history.
        for i in range(6):
            await _ask(harness, f"q{i}")

        # q6 evicts q0 and starts a blocked fold.
        fold_task = _ask(harness, "q6")
        await asyncio.wait_for(fake.folding.wait(), 1)

        # Block q7 while the previous fold is still running.
        fake.blocked_question = "q7"
        fake.blocked_token = "Hi"
        fake.answer_gate.clear()
        answer_task = _ask(harness, "q7")
        await asyncio.wait_for(fake.answer_started.wait(), 1)

        # Cancellation must not wait for the blocked fold.
        answer_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(answer_task, 1)

        # The interrupted turn must be recorded immediately.
        assert harness.module.history[-2:] == [
            {"role": "user", "content": "q7"},
            {"role": "assistant", "content": "Hi [interrupted]"},
        ]
        # Release the fold for clean teardown.
        fake.fold_gate.set()
        await fold_task
        await harness.finalize()

    asyncio.run(session())


def test_closing_answer_stream_records_interrupted_response():
    async def session():
        fake = GatedLLM()
        harness = ModuleHarness(
            RAG,
            handle=CancellableHandle(fake),
            user_id="u",
        )

        fake.answer_gate.set()

        generator = harness.module.process(
            RAGQuestion(Transcript("What is HuRI?", True), None)
        )

        # Receive the first token.
        token = await generator.__anext__()
        assert token.text == "re: What is HuRI?"

        # Close the generator, triggering GeneratorExit.
        await generator.aclose()

        assert harness.module.history[-2:] == [
            {"role": "user", "content": "What is HuRI?"},
            {
                "role": "assistant",
                "content": "re: What is HuRI? [interrupted]",
            },
        ]

        await harness.finalize()

    asyncio.run(session())


def test_interrupted_answer_is_included_in_the_next_question_history():
    async def session():
        fake = GatedLLM()
        harness = ModuleHarness(
            RAG,
            handle=CancellableHandle(fake),
            user_id="u",
        )

        fake.blocked_question = "What is HuRI?"
        fake.blocked_token = "Hi"
        answer_task = _ask(harness, "What is HuRI?")

        await asyncio.wait_for(fake.answer_started.wait(), 1)

        answer_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(answer_task, 1)

        # Ask another question after the interruption.
        await _ask(harness, "sorry, go on")

        await harness.finalize()
        return fake

    fake = asyncio.run(session())

    assert fake.queries[-1].history == [
        {"role": "user", "content": "What is HuRI?"},
        {"role": "assistant", "content": "Hi [interrupted]"},
    ]


def test_cancellation_before_first_token_records_interrupted_answer():
    async def session():
        fake = GatedLLM()
        harness = ModuleHarness(
            RAG,
            handle=CancellableHandle(fake),
            user_id="u",
        )

        fake.blocked_question = "What is HuRI?"
        fake.block_before_first_token = True
        # Leave blocked_token as None so no token is yielded.
        answer_task = _ask(harness, "What is HuRI?")

        await asyncio.wait_for(fake.answer_started.wait(), 1)

        answer_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(answer_task, 1)

        history = list(harness.module.history)

        await harness.finalize()
        return history

    history = asyncio.run(session())

    assert history[-2:] == [
        {"role": "user", "content": "What is HuRI?"},
        {"role": "assistant", "content": "[interrupted]"},
    ]


class FailingFoldLLM(FakeLLM):
    """FakeLLM whose first fold raises `error`."""

    def __init__(self, error):
        super().__init__()
        self.error = error

    async def fold_into_working_memory(self, working, turns):
        if self.error is not None:
            error, self.error = self.error, None
            raise error
        return await super().fold_into_working_memory(working, turns)


def _talk_through_a_failed_fold(error):
    async def session():
        fake = FailingFoldLLM(error)
        harness = _harness(fake, max_history_turns=1)
        for q in "abcd":
            await asyncio.gather(
                asyncio.wait_for(_ask(harness, q), 1), return_exceptions=True
            )
        return fake

    return asyncio.run(session())


def test_a_failed_fold_is_retried():
    fake = _talk_through_a_failed_fold(asyncio.CancelledError())
    assert fake.folds == [_turn("a") + _turn("b"), _turn("c")]
    assert fake.queries[3].working.notes == ["a", "b"]
    assert [m["content"] for m in fake.queries[3].history] == ["c", "re: c"]


def test_a_fold_that_raised_an_error_is_retried():
    fake = _talk_through_a_failed_fold(ConnectionError("replica unreachable"))
    # Not folded yet: still sent verbatim.
    assert [m["content"] for m in fake.queries[2].history] == [
        "a",
        "re: a",
        "b",
        "re: b",
    ]
    assert fake.folds == [_turn("a") + _turn("b"), _turn("c")]
    assert fake.queries[3].working.notes == ["a", "b"]
    assert [m["content"] for m in fake.queries[3].history] == ["c", "re: c"]


@pytest.mark.parametrize("memory", ["short,working", "working"])
def test_repeated_fold_failures_bound_pending_turns_and_recover(memory, capsys):
    class UnavailableMemory(FakeLLM):
        def __init__(self):
            super().__init__()
            self.unavailable = True
            self.attempts = []

        async def fold_into_working_memory(self, working, turns):
            self.attempts.append(turns)
            if self.unavailable:
                raise ConnectionError("replica unreachable")
            return await super().fold_into_working_memory(working, turns)

    async def session():
        fake = UnavailableMemory()
        harness = _harness(fake, max_history_turns=1, memory=memory)
        for n in range(40):
            await asyncio.wait_for(_ask(harness, f"question {n}"), 1)
        failed_attempts = len(fake.attempts)
        fake.unavailable = False
        await asyncio.wait_for(_ask(harness, "recovered"), 1)
        await asyncio.wait_for(_ask(harness, "next"), 1)
        return fake, failed_attempts

    fake, failed_attempts = asyncio.run(session())
    # 32 pending exchanges, plus at most one short-term exchange.
    assert max(len(query.history) for query in fake.queries) <= 66
    assert max(len(turns) for turns in fake.attempts) <= 64
    assert len(fake.folds[0]) == 64
    folded_questions = [m["content"] for m in fake.folds[0] if m["role"] == "user"]
    assert "question 0" not in folded_questions
    assert "question 39" in folded_questions
    assert "question 39" in fake.queries[-1].working.notes
    assert (
        capsys.readouterr().out.count("working memory update failed:")
        == failed_attempts
    )


def test_robots_do_not_wait_for_each_other():
    async def server():
        fake = GatedLLM()  # one RAGHandle for every robot, as on the server
        robot_1, robot_2 = _harness(fake), _harness(fake)
        a = _ask(robot_1, "a")
        await asyncio.sleep(0)
        await asyncio.wait_for(_ask(robot_2, "b"), 1)  # while "a" is answered
        fake.answer_gate.set()
        await a
        return fake

    fake = asyncio.run(server())
    assert fake.log == ["start a", "start b", "end b", "end a"]
    assert fake.queries[1].history == []  # robot 2 never hears robot 1's talk


def _in_json_mode(llm):
    """An _llm_stream answering with `llm(system, prompt)`, that memory
    bookkeeping must call in JSON mode."""

    async def stream(system, prompt, preferences, history):
        assert preferences.get("json") is True
        yield await llm(system, prompt)

    return stream


def _handle(**config):
    rag_handle = object.__new__(RAGHandle.func_or_class)
    rag_handle._cfg = RAGDeploymentConfig(**config)
    rag_handle._user_locks = {}
    return rag_handle


def test_working_memory_is_in_the_prompt():
    working = WorkingMemory(summary="We talked about cheese.", notes=["Name: Ana"])
    _, user = _handle()._build_prompt("hi", [], {}, working=working)
    assert "Earlier in this conversation: We talked about cheese." in user
    assert "Keep in mind:\n- Name: Ana" in user

    _, user = _handle()._build_prompt("hi", [], {}, working=WorkingMemory())
    assert "Keep in mind" not in user


def test_the_fold_keeps_working_memory_to_its_capacity():
    rag_handle = _handle(working_memory_capacity=2)

    async def llm(system, prompt, max_tokens=300):
        return "```json\n" + json.dumps({"summary": "s", "notes": ["1", "2", "3"]})

    rag_handle._llm_stream = _in_json_mode(llm)
    working = asyncio.run(
        rag_handle.fold_into_working_memory(
            WorkingMemory(), [{"role": "user", "content": "x"}]
        )
    )
    assert working == WorkingMemory(summary="s", notes=["1", "2"])


def test_a_failed_fold_keeps_the_turns_raw():
    rag_handle = _handle()

    async def llm(system, prompt, max_tokens=300):
        return "not json"

    rag_handle._llm_stream = _in_json_mode(llm)
    working = asyncio.run(
        rag_handle.fold_into_working_memory(
            WorkingMemory(summary="before", notes=["n"]),
            [{"role": "user", "content": "x"}],
        )
    )
    assert working.summary == "before\nuser: x" and working.notes == ["n"]


def test_long_term_memory_summarizes_working_memory_too():
    rag_handle = _handle()
    prompts, stored = [], []

    async def llm(system, prompt, max_tokens=300):
        prompts.append(prompt)
        return json.dumps({"summary": "Ana has a cat, Pixel.", "importance": 8})

    async def embed(text):
        return [0.0]

    rag_handle._llm_stream = _in_json_mode(llm)
    rag_handle._embed = embed
    rag_handle._ensure_memory_collection = lambda size: None
    rag_handle._qdrant = type(
        "Q", (), {"upsert": lambda self, **kw: stored.extend(kw["points"])}
    )()
    working = WorkingMemory(summary="Ana said hi.", notes=["Cat: Pixel"])
    last = [{"role": "user", "content": "bye"}]
    asyncio.run(rag_handle.save_conversation("ana", last, working))

    [prompt] = prompts
    assert "PART 1" in prompt and "- Cat: Pixel" in prompt
    assert "PART 2, how the conversation ended:\nuser: bye" in prompt
    [point] = stored
    assert point.payload["text"] == "Ana has a cat, Pixel."
    assert point.payload["importance"] == 8 and point.payload["_user_id"] == "ana"


class MemoryStore:
    """A fake Qdrant memory collection: similar memories are `similar`."""

    def __init__(self, *similar):
        self.similar = [
            SimpleNamespace(id=f"old{i}", payload={"text": t, "importance": 6})
            for i, t in enumerate(similar, 1)
        ]
        self.upserted, self.deleted, self.queried = [], [], 0

    def query_points(self, **kwargs):
        self.queried += 1
        return SimpleNamespace(points=self.similar)

    def upsert(self, collection_name, points):
        self.upserted.extend(points)

    def delete(self, collection_name, points_selector):
        self.deleted.extend(points_selector.points)


def _save(store, reconcile_reply, **config):
    rag_handle = _handle(**config)
    prompts = []

    async def llm(system, prompt, max_tokens=300):
        prompts.append(prompt)
        if len(prompts) == 1:
            return json.dumps({"summary": "Ana renamed Pixel Felix.", "importance": 7})
        return reconcile_reply

    async def embed(text):
        return [float(len(text))]

    rag_handle._llm_stream = _in_json_mode(llm)
    rag_handle._embed = embed
    rag_handle._ensure_memory_collection = lambda size: None
    rag_handle._qdrant = store
    history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hey"},
    ]
    asyncio.run(rag_handle.save_conversation("ana", history))
    return prompts


def test_a_new_memory_corrects_the_older_ones_it_updates():
    store = MemoryStore("Ana's cat is called pixel.", "Ana likes jazz.")
    reply = json.dumps({"changes": [{"old": "Pixel", "new": "Felix"}]})
    prompts = _save(store, reply)

    assert "Ana renamed Pixel Felix." in prompts[1]
    assert "- Ana's cat is called pixel." in prompts[1]
    assert store.deleted == []
    corrected, new = store.upserted  # "Ana likes jazz." is left alone
    assert corrected.id == "old1"
    assert corrected.payload["text"] == "Ana's cat is called Felix."
    assert corrected.payload["importance"] == 6
    # The text before is kept, to audit or undo the correction.
    [before] = corrected.payload["history"]
    assert before["text"] == "Ana's cat is called pixel."
    assert before["changes"] == ["Pixel -> Felix"]
    assert datetime.fromisoformat(before["until"]) <= datetime.now()
    assert corrected.vector == [float(len("Ana's cat is called Felix."))]
    assert new.payload["text"] == "Ana renamed Pixel Felix."


def test_a_change_may_come_with_its_context():
    store = MemoryStore("Ana has an orange cat named Pixel.")
    change = {"old": "orange cat named Pixel", "new": "orange cat named Felix"}
    _save(store, json.dumps({"changes": [change]}))
    corrected, _ = store.upserted
    assert corrected.payload["text"] == "Ana has an orange cat named Felix."


def test_changes_the_new_memory_does_not_say_are_ignored():
    store = MemoryStore("Ana's cat is called Pixel.", "Ana likes jazz.")
    reply = json.dumps(
        {
            "changes": [
                {"old": "jazz", "new": "rock"},  # not in the new memory
                {"old": "Pixel", "new": "Pixel"},  # no change
                {"old": "Ana's cat is called Pixel", "new": "Felix"},  # too long
                {"old": "Pixel"},  # incomplete
                "Pixel -> Felix",  # not an object
            ]
        }
    )
    _save(store, reply)
    assert [p.payload["text"] for p in store.upserted] == ["Ana renamed Pixel Felix."]


def test_nothing_to_reconcile_without_similar_memories():
    store = MemoryStore()
    prompts = _save(store, "unused")
    assert len(prompts) == 1 and store.deleted == []
    assert [p.payload["text"] for p in store.upserted] == ["Ana renamed Pixel Felix."]


def test_a_failed_reconciliation_keeps_every_memory():
    store = MemoryStore("Ana's cat is called Pixel.")
    _save(store, "not json")
    assert store.deleted == []
    assert [p.payload["text"] for p in store.upserted] == ["Ana renamed Pixel Felix."]


def test_reconciliation_can_be_turned_off():
    store = MemoryStore("Ana's cat is called Pixel.")
    reply = '{"changes": [{"old": "Pixel", "new": "Felix"}]}'
    prompts = _save(store, reply, memory_reconcile=False)
    assert store.queried == 0 and len(prompts) == 1 and store.deleted == []


class SharedStore:
    """A fake Qdrant memory collection that two sessions write to: every
    stored memory is similar."""

    def __init__(self, *texts):
        self.points = {
            f"old{i}": SimpleNamespace(id=f"old{i}", payload={"text": t})
            for i, t in enumerate(texts, 1)
        }

    def query_points(self, **kwargs):
        return SimpleNamespace(points=list(self.points.values()))

    def upsert(self, collection_name, points):
        for p in points:
            self.points[p.id] = SimpleNamespace(id=p.id, payload=p.payload)


def test_sessions_of_one_user_ending_together_keep_both_corrections():
    # Two clients on one machine share its user_id; both end at once.
    rag_handle = _handle()
    replies = {
        "Pixel was renamed Felix.": {"old": "Pixel", "new": "Felix"},
        "Felix was renamed Tom.": {"old": "Felix", "new": "Tom"},
    }

    async def llm(system, prompt, max_tokens=300):
        await asyncio.sleep(0)  # the other session runs meanwhile
        summary = prompt.split("user: ")[-1]
        if "Older memories" not in prompt:
            return json.dumps({"summary": summary, "importance": 7})
        new = prompt.split("A new memory about a person:\n")[1].split("\n")[0]
        return json.dumps({"changes": [replies[new]]})

    async def embed(text):
        return [0.0]

    rag_handle._llm_stream = _in_json_mode(llm)
    rag_handle._embed = embed
    rag_handle._ensure_memory_collection = lambda size: None
    rag_handle._qdrant = store = SharedStore("Ana's cat is called Pixel.")

    async def both():
        await asyncio.gather(
            *(
                rag_handle.save_conversation(
                    "ana", [{"role": "user", "content": s}] * 2
                )
                for s in replies
            )
        )

    asyncio.run(both())
    cat = store.points["old1"].payload
    assert cat["text"] == "Ana's cat is called Tom."
    assert [h["changes"] for h in cat["history"]] == [
        ["Pixel -> Felix"],
        ["Felix -> Tom"],
    ]


def test_ages_read_like_a_person_would_say_them():
    now = datetime(2026, 10, 22, 12)
    ago = [_ago((now - timedelta(days=d)).isoformat(), now) for d in (0, 1, 5, 20, 90)]
    assert ago == ["today", "yesterday", "5 days ago", "2 weeks ago", "3 months ago"]
    assert _ago(None, now) == "some time ago"


def test_recalled_memories_are_dated_oldest_first():
    def days_ago(n):
        return (datetime.now() - timedelta(days=n)).isoformat()

    def hit(text, score, created, **extra):
        payload = {"text": text, "created_at": created, "importance": 5, **extra}
        return SimpleNamespace(id=text, score=score, payload=payload)

    rag_handle = _handle(memory_top_k=3)
    rag_handle._qdrant = SimpleNamespace(
        query_points=lambda **kw: SimpleNamespace(
            points=[
                hit("Pixel was renamed Felix.", 0.9, days_ago(1)),
                hit(
                    "Ana has an orange cat named Felix.",
                    0.8,
                    days_ago(20),
                    history=[{"text": "...Pixel.", "until": days_ago(1)}],
                ),
                hit("Ana likes jazz.", 0.7, days_ago(5)),
            ]
        ),
        set_payload=lambda **kw: None,
    )
    assert rag_handle._search_memories([0.0], "ana") == [
        "2 weeks ago (corrected yesterday): Ana has an orange cat named Felix.",
        "5 days ago: Ana likes jazz.",
        "yesterday: Pixel was renamed Felix.",
    ]
    _, user = rag_handle._build_prompt("hi", [], {}, memories=["today: x"])
    assert "oldest first (when two disagree, the more recent one is right)" in user
