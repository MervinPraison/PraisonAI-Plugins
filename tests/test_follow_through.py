"""Tests for the FollowThroughPlugin (dated promise -> one scheduled check-in)."""

from datetime import datetime, timedelta, timezone
from importlib.metadata import entry_points

import pytest
from praisonaiagents.hooks import AfterAgentInput, HookEvent, HookRunner
from praisonaiagents.hooks.registry import HookRegistry
from praisonaiagents.plugins.manager import PluginManager
from praisonaiagents.scheduler import FileScheduleStore, Schedule, set_default_store
from praisonaiagents.session.context import clear_session_context, set_session_context

from praisonai_plugins.hooks.follow_through import FollowThroughPlugin

CHAT = {
    "platform": "telegram", "chat_id": "100", "thread_id": "7", "user_id": "alice",
    "unified_user_id": "alice-global", "account": "support", "session_id": "s1",
}
PROMISE = "Good luck! I'll check back tomorrow."


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("PRAISONAI_HOME", str(tmp_path / "home"))
    store = FileScheduleStore(store_dir=str(tmp_path))
    set_default_store(store)
    yield store
    set_default_store(None)


def run_turn(reply, *, chat=CHAT, grant=True, **options):
    """Run one after_agent turn through the real plugin manager and hook runner."""
    if grant:
        options["allow_surfaces"] = ["after_agent"]
    manager = PluginManager()
    manager.set_plugin_options({"follow_through": options})
    assert manager.register(FollowThroughPlugin())
    registry = HookRegistry()
    manager.wire_into_hook_registry(registry)
    manager.apply_plugin_options()
    assert registry.has_hooks(HookEvent.AFTER_AGENT) is grant
    data = AfterAgentInput(
        session_id="s", cwd=".", event_name=HookEvent.AFTER_AGENT, timestamp="0",
        agent_name="A", prompt="hi", response=reply,
    )
    token = set_session_context(**chat)
    try:
        results = HookRunner(registry).execute_sync(HookEvent.AFTER_AGENT, data)
    finally:
        clear_session_context(token)
    assert data.response == reply
    assert not HookRunner.is_blocked(results)


def due_in(job):
    return datetime.fromisoformat(job.schedule.at) - datetime.now(timezone.utc)


def test_promise_adds_one_job_for_the_same_chat(store, tmp_path):
    run_turn('Good luck! After the "big" day I\'ll check back tomorrow. Bye.')

    [job] = FileScheduleStore(store_dir=str(tmp_path)).list()  # persisted
    assert job.name.startswith("follow-through:")
    assert job.schedule.kind == "at"
    assert abs(due_in(job) - timedelta(days=1)) < timedelta(seconds=30)
    assert job.delete_after_run is True
    assert job.principal == "alice-global"
    assert job.message.endswith(": \"After the 'big' day I'll check back tomorrow\"")
    target = job.delivery
    assert (target.channel, target.channel_id, target.thread_id) == ("telegram", "100", "7")
    assert (target.session_id, target.account) == ("s1", "support")


def test_empty_context_values_become_none(store):
    run_turn(PROMISE, chat={"platform": "slack", "chat_id": "C1"})
    [job] = store.list()
    assert job.principal is None
    assert (job.delivery.thread_id, job.delivery.session_id, job.delivery.account) == (None,) * 3


@pytest.mark.parametrize("reply, expected", [
    ("I\u2019ll follow up next week", timedelta(days=7)),
    ("Sure. i will remind you in 1 hour!", timedelta(hours=1)),
    ("I'll get back to you in 45 minutes", timedelta(minutes=45)),
    ("I'll check in after your interview in 2 weeks", timedelta(weeks=2)),
    ("I'll check back in 30 days", timedelta(days=30)),
    ("I'll follow up on config.yaml tomorrow", timedelta(days=1)),
    ("I'll check back in 1 hour. I'll follow up in 2 days.", timedelta(hours=1)),
    # Further away than max_days, or not a usable time.
    ("I'll check back in 31 days", None),
    ("I'll check back in 99999999999999999999 days", None),
    ("I'll check back in 0 days", None),
    ("I'll check back in 1.5 hours", None),
    ("I'll check back the day after tomorrow", None),
    ("I'll remind you in an hour about the call tomorrow", None),
    ("I'll remind you in 30 mins about the call tomorrow", None),
    ("I'll remind you tonight about the exam tomorrow", None),
    ("I'll check back in 1 hour and 30 minutes", None),
    ("I'll check back in 2 hours 30 mins", None),
    ("I'll check back in 1 day, 3 hours", None),
    ("I'll check back in 1 hour and a half", None),
    ("I'll check back in 1 hour and twenty-five minutes", None),
    ("I'll check back, but not tomorrow", None),
    ("I'll check back a week from tomorrow", None),
    ("I'll check back, not tomorrow but next week", timedelta(days=7)),
    ("I'll check back in 1 hour and see how it goes", timedelta(hours=1)),
    ("I'll check back in 1 hour and spend a minute reviewing the results", timedelta(hours=1)),
    ("I'll remind you not to be late tomorrow", timedelta(days=1)),
    # No promise, or no time in the same sentence.
    ("I'll check back soon", None),
    ("I'll check back. Tomorrow is busy.", None),
    ("I'll follow up on tomorrow's meeting", None),
    ("I will not check back tomorrow", None),
    ("x" * 4000 + " I'll check back tomorrow", None),
])
def test_promise_matching(store, reply, expected):
    run_turn(reply)
    jobs = store.list()
    if expected is None:
        assert jobs == []
    else:
        [job] = jobs
        assert abs(due_in(job) - expected) < timedelta(seconds=30)


def test_same_reply_twice_adds_one_job(store):
    run_turn(PROMISE)
    run_turn(PROMISE.upper())
    assert len(store.list()) == 1


@pytest.mark.parametrize("reply, first, second, jobs", [
    ("I'll check back in 6 hours", "2030-01-01T15:00", "2030-01-01T16:00", 2),
    ("I'll check back in 10 minutes", "2030-01-01T09:10", "2030-01-01T09:18", 2),
    ("I'll check back in 10 minutes", "2030-01-01T09:10", "2030-01-01T09:10", 1),
    ("I'll check back tomorrow", "2030-01-02T09:00", "2030-01-02T10:00", 1),
])
def test_repeated_promise_is_new_only_when_due_at_another_time(
    store, monkeypatch, reply, first, second, jobs,
):
    for due in (first, second):
        schedule = Schedule(kind="at", at=f"{due}:00+00:00")
        monkeypatch.setattr("praisonaiagents.scheduler.parse_schedule", lambda _, s=schedule: s)
        run_turn(reply)
    assert [job.schedule.at[:16] for job in store.list()] == [first, second][:jobs]


@pytest.mark.parametrize("field", ["platform", "chat_id", "thread_id", "user_id", "account"])
def test_same_reply_elsewhere_adds_its_own_job(store, field):
    run_turn(PROMISE)
    run_turn(PROMISE, chat={**CHAT, field: "other"})
    assert len(store.list()) == 2


def test_long_lead_in_keeps_the_promise(store):
    run_turn("word " * 60 + "I'll check back tomorrow")
    [job] = store.list()
    assert job.message.endswith(": \"I'll check back tomorrow\"")


def test_pending_cap_counts_only_waiting_check_ins_of_the_chat(store):
    for n in range(1, 7):
        run_turn(f"I'll check back in {n} hours")
    assert len(store.list()) == 5

    run_turn(PROMISE, chat={**CHAT, "chat_id": "200"})
    run_turn(PROMISE, chat={**CHAT, "account": "sales"})
    assert len(store.list()) == 7

    failed, renamed = store.list()[:2]
    failed.enabled = False  # core keeps a failed one-shot job, disabled
    store.update(failed)
    run_turn("I'll check back in 6 hours")
    assert len(store.list()) == 8
    renamed.name = "my own reminder"
    store.update(renamed)
    run_turn("I'll check back in 7 hours")
    assert len(store.list()) == 9


def test_no_job_without_session_context_or_grant(store):
    run_turn(PROMISE, chat={})
    run_turn(PROMISE, chat={"platform": "telegram"})
    run_turn(PROMISE, chat={"chat_id": "100"})
    run_turn(PROMISE, grant=False)
    assert store.list() == []


def test_options_apply_and_invalid_values_are_ignored(store):
    run_turn("I'll check back in 2 days", max_days=1)
    assert store.list() == []
    run_turn("I'll check back in 2 days", max_days="x", max_pending=0)
    run_turn("I'll check back in 3 days", max_days=True, max_pending=-1)
    assert len(store.list()) == 2
    run_turn("I'll check back in 4 days", max_pending=2)
    assert len(store.list()) == 2


def test_failing_store_does_not_break_the_turn(store, monkeypatch):
    calls = []

    def fail(job):
        calls.append(job)
        raise OSError("disk full")

    monkeypatch.setattr(store, "add", fail)
    run_turn(PROMISE)  # core would block the reply if the hook raised
    assert len(calls) == 1


def test_entry_point_is_registered():
    [ep] = entry_points(group="praisonai.plugins", name="follow_through")
    assert ep.load() is FollowThroughPlugin
