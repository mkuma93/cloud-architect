"""Validate conversation replies and retain only details supplied by the user."""

from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints

from .validation import AssessmentInputRequest

ReplyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
InputText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]
ChangeText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]


class ConversationReply(BaseModel):
    answer: ReplyText
    user_inputs: list[InputText] = Field(default_factory=list, max_length=6)
    proposal_update: ChangeText | None = None
    follow_up: AssessmentInputRequest | None = None

    def inputs_from(self, message: str) -> list[str]:
        """Keep copied text from the latest user turn, never model-generated facts."""
        return list(dict.fromkeys(item for item in self.user_inputs if item in message))
