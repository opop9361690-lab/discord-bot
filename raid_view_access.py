"""Private transcript reads for synchronous Flask handlers."""
import time

from raid_store import Store


_RETENTION = 30 * 24 * 60 * 60


def _discord_id(value):
    # bool is an int subclass; never coerce strings, floats or booleans into IDs.
    return type(value) is int and 0 < value < (1 << 64)


def _authorized(state, num, uid):
    # Store._load validates the outer state. The writer reserves num before it
    # can close a room, and the JSON key and embedded number must agree.
    if num >= state['next']:
        return False
    row = state['rooms'].get(str(num))
    if (not isinstance(row, dict) or type(row.get('num')) is not int or row['num'] != num
            or row.get('status') != 'closed' or row.get('expired', False) is not False):
        return False
    owner, members, closed = row.get('owner'), row.get('members'), row.get('closed')
    if (not _discord_id(owner) or not isinstance(members, list)
            or not all(_discord_id(member) for member in members)
            or type(closed) is not int or closed <= 0):
        return False
    return (uid == owner or uid in members) and closed <= time.time() < closed + _RETENTION


def read_authorized(num: int, uid: int) -> bytes | None:
    """Return private HTML only for a verified Discord session's user ID.

    The caller must obtain uid from its authenticated session, not a request
    parameter. Denied or missing records return None. Unavailable storage
    (including an unreadable state object) raises a sanitized RuntimeError.
    """
    if type(num) is not int or num <= 0 or not _discord_id(uid):
        return None
    try:
        # These are the synchronous read operations behind load()/get_html().
        # Reuse the R2 connection only within this request, never the bot's
        # mutable Store or an ACL snapshot cached across requests.
        store = Store()
        if not _authorized(store._load(), num, uid):
            return None
        try:
            data = store._html('get', num)
        except Exception as exc:
            # A lifecycle deletion can race either state check. Only an explicit
            # missing object is a normal denial, not a missing bucket or 403.
            if getattr(exc, 'response', {}).get('Error', {}).get('Code') == 'NoSuchKey':
                return None
            raise
        if not isinstance(data, bytes) or not data or not _authorized(store._load(), num, uid):
            return None
        return data
    except Exception:
        pass
    # Raise outside the handler so even __context__ has no SDK details/body.
    raise RuntimeError('storage unavailable') from None
