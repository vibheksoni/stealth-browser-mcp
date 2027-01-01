"""Compatibility patches for nodriver."""

from nodriver.core.connection import Transaction

_PATCHED_ATTR = "_ignores_late_replies"


def ignore_late_replies() -> None:
    """
    Drop browser replies to commands whose waiter was already cancelled.

    nodriver sets the result of a cancelled transaction when the browser answers
    after a timeout. The resulting InvalidStateError ends the connection
    listener and leaves the tab unresponsive.
    """
    if getattr(Transaction, _PATCHED_ATTR, False):
        return
    original = Transaction.__call__

    def guarded_call(self: Transaction, **response: dict) -> None:
        """
        Complete the transaction unless it is already done.

        Args:
            response (dict): CDP response message.
        """
        if not self.done():
            original(self, **response)

    Transaction.__call__ = guarded_call
    setattr(Transaction, _PATCHED_ATTR, True)
