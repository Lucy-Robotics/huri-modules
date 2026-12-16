from dataclasses import dataclass

from huri_core.core.events import JsonEvent


@dataclass
class Status(JsonEvent):
    level: str
    code: str
    text: str
    module: str = ""
