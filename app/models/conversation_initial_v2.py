"""Additive v2 command. The historical v1 validator stays frozen."""
from dataclasses import dataclass, replace

from app.models.conversation_initial import InitialTurnCommand, InvalidInitialCommand


@dataclass(frozen=True, slots=True)
class InitialTurnCommandV2(InitialTurnCommand):
    def validate(self):
        if self.context_policy_version != "recent-pairs-v2":
            raise InvalidInitialCommand("invalid v2 context policy")
        InitialTurnCommand.validate(replace(self, context_policy_version="recent-pairs-v1"))


INITIAL_COMMAND_TYPES = (InitialTurnCommand, InitialTurnCommandV2)
