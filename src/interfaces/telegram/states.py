from aiogram.fsm.state import State, StatesGroup


class CreateMonitorSG(StatesGroup):
    waiting_title = State()
    waiting_category = State()
    waiting_endpoint = State()
    waiting_interval = State()
    waiting_priority = State()
