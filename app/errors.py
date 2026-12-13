class NotFound(LookupError):
    pass


class Cancelled(InterruptedError):
    pass


class ResearchInputsChanged(RuntimeError):
    pass
