"""Compatibility patches for nodriver."""

import json

from nodriver.core.connection import Transaction

_PATCHED_ATTR = "_stealth_browser_mcp_patched"


def apply() -> bool:
    """
    Patch nodriver transactions for late replies and flattened sessions.

    nodriver sets the result of a cancelled transaction when the browser answers
    after a timeout. The resulting InvalidStateError ends the connection
    listener and leaves the tab unresponsive, so late replies are dropped.
    Commands that carry a session_id are sent with it, which reaches
    cross-origin iframes through the parent tab connection.

    Returns:
        bool: True when the patch was applied, False when it already was.
    """
    if getattr(Transaction, _PATCHED_ATTR, False):
        return False
    original = Transaction.__call__

    def guarded_call(self: Transaction, **response: dict) -> None:
        """
        Complete the transaction unless it is already done.

        Args:
            response (dict): CDP response message.
        """
        if not self.done():
            original(self, **response)

    def message_with_session(self: Transaction) -> str:
        """
        Serialize the command with its target session when it has one.

        Returns:
            str: JSON message for the browser connection.
        """
        payload = {"method": self.method, "params": self.params, "id": self.id}
        session_id = getattr(self.__cdp_obj__, "session_id", None)
        if session_id:
            payload["sessionId"] = session_id
        return json.dumps(payload)

    Transaction.__call__ = guarded_call
    Transaction.message = property(message_with_session)
    setattr(Transaction, _PATCHED_ATTR, True)
    return True
