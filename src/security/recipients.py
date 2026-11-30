from email.utils import getaddresses, parseaddr


def _addr(raw: str) -> str:
    return parseaddr(raw or "")[1].lower()


def _domain(addr: str) -> str:
    return addr.rsplit("@", 1)[-1] if "@" in addr else ""


def reply_target(email: dict) -> str:
    """Reply goes to From; Reply-To only when it shares From's domain."""
    sender = _addr(str(email.get("sender") or ""))
    reply_to = _addr(str(email.get("reply_to") or ""))
    return reply_to if reply_to and _domain(reply_to) == _domain(sender) else sender


def thread_recipients(email: dict, me: str = "") -> set[str]:
    """Allowlist from headers only (From, To, Cc), never from LLM output."""
    raw = [
        str(email.get("sender") or ""),
        str(email.get("to") or ""),
        str(email.get("cc") or ""),
    ]
    addrs = {a.lower() for _, a in getaddresses(raw) if "@" in a}
    if me:
        addrs.discard(me.lower())
    return addrs
