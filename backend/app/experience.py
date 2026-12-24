"""Portable workflow presentation policy. Deployment addresses never enter a graph."""
from typing import Literal

from pydantic import BaseModel, Field, model_validator

Mode = Literal["Text", "Audio", "Avatar", "Voice"]
Voice = Literal["af_heart", "af_bella", "am_adam"]


class ChatExperience(BaseModel, extra="forbid"):
    modes: list[Mode] = Field(default_factory=lambda: ["Text"], min_length=1, max_length=4)
    default_mode: Mode = "Text"
    allow_switch: bool = True
    captions: Literal["synchronized", "immediate"] = "synchronized"
    microphone: bool = False
    vad: bool = True
    input_language: Literal["auto", "en", "fr"] = "auto"
    voice: Voice = "af_heart"
    speed: float = Field(1, ge=0.5, le=2)
    avatar_preset: Literal["portrait", "relaxed"] = "portrait"

    @model_validator(mode="after")
    def check_modes(self) -> "ChatExperience":
        if len(set(self.modes)) != len(self.modes) or self.default_mode not in self.modes:
            raise ValueError("Choose distinct modes including the starting mode")
        if "Voice" in self.modes and not self.microphone:
            raise ValueError("Voice requires microphone input")
        return self
