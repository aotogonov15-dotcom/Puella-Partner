"""外部呼出しの物理的事実。予約／受理／公開の責任とは分けて保持する。"""


class ExternalCall:
    """Preallocated primitive slots, independent of fallible field publication.

    The exact action/runner owns this slot before calling external code. Only
    the call wrapper writes it; recovery reads it without repeating the call.
    This is in-process mechanical recovery, not process-death recovery.
    """

    __slots__ = ("facts", "outcome", "capture")

    def __init__(self, *, capture=True):
        self.facts = bytearray(3)  # call started, physically returned, succeeded
        self.outcome = [None, None]  # result, exception
        self.capture = capture

    @property
    def started(self):
        return bool(self.facts[0])

    @property
    def physically_returned(self):
        return bool(self.facts[1])

    @property
    def succeeded(self):
        return bool(self.facts[2])


def call_external(receipt, invoke, *args, **kwargs):
    # Resolve callable/arguments before entering. No fallible publication or
    # callback separates the primitive start fact from the actual invocation.
    facts, outcome = receipt.facts, receipt.outcome
    try:
        facts[0] = 1
        result = invoke(*args, **kwargs)
        if receipt.capture:
            outcome[0] = result
        facts[2] = 1
        return result
    except BaseException as error:
        if receipt.capture:
            outcome[1] = error
        raise
    finally:
        # Fixed-size built-in slot write does not dispatch __setattr__, grow a
        # container, acquire coordination locks, or call application code.
        facts[1] = 1
