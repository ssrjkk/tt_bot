from types import SimpleNamespace

import pytest

from src.storage.sqlite_repo import SQLiteRepository


class FakeMessage:
    def __init__(
        self,
        text="",
        user_id=42,
        *,
        username="tester",
        full_name="Test User",
        first_name="Test",
    ):
        self.text = text
        self.from_user = SimpleNamespace(
            id=user_id,
            username=username,
            full_name=full_name,
            first_name=first_name,
        )
        self.answers = []
        self.documents = []
        self.edits = []
        self.deleted = False
        self.delete_error = False
        self.edit_error = False

    async def answer(self, text, **kwargs):
        self.answers.append((text, kwargs))

    async def answer_document(self, document, **kwargs):
        self.documents.append((document, kwargs))

    async def delete(self):
        if self.delete_error:
            raise RuntimeError("delete failed")
        self.deleted = True

    async def edit_text(self, text, **kwargs):
        if self.edit_error:
            from aiogram.exceptions import TelegramBadRequest

            raise TelegramBadRequest(
                method="editMessageText", message="message is not modified"
            )
        self.edits.append((text, kwargs))


class FakeCall:
    def __init__(self, data="", user_id=42, with_message=True):
        self.data = data
        self.from_user = SimpleNamespace(id=user_id)
        self.message = FakeMessage() if with_message else None
        self.answers = []

    async def answer(self, text=None, **kwargs):
        self.answers.append((text, kwargs))


class FakeFSM:
    def __init__(self):
        self.data = {}
        self.state = None

    async def update_data(self, **kwargs):
        self.data.update(kwargs)

    async def set_state(self, state):
        self.state = state

    async def get_data(self):
        return dict(self.data)

    async def clear(self):
        self.data.clear()
        self.state = None


class FakeScheduler:
    def __init__(self, result=None, run_count=0):
        self.result = result
        self.run_count = run_count
        self.calls = []

    async def execute_now(self, monitor_id, user_id):
        self.calls.append((monitor_id, user_id))
        return self.result

    async def run_all_user_monitors(self, user_id, only_failed=False):
        self.calls.append((user_id, only_failed))
        return self.run_count


@pytest.fixture
def message_factory():
    return FakeMessage


@pytest.fixture
def call_factory():
    return FakeCall


@pytest.fixture
def fsm_factory():
    return FakeFSM


@pytest.fixture
def scheduler_factory():
    return FakeScheduler


@pytest.fixture
async def repo(tmp_path):
    db_file = tmp_path / "test_v3.db"
    repository = SQLiteRepository(str(db_file), batch_interval_sec=0.05)
    await repository.init_db()
    yield repository
    await repository.close()
