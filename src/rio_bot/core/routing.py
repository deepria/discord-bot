import re
from dataclasses import dataclass

_USER_MENTION = re.compile(r"<@!?([0-9]{1,20})>")
_RIO_NAME = re.compile(
    r"(?<!\w)(?:리오|rio)(?:씨|님|쨩|야|에게|한테|랑|하고|와|과|가|는|를|의|도|만|께|에)?(?!\w)",
    re.IGNORECASE,
)


def mentioned_user_ids(content: str) -> set[int]:
    return {int(value) for value in _USER_MENTION.findall(content)}


def starts_with_other_bot_call(message, text: str, bot_id: int, prefixes: tuple[str, ...]) -> bool:
    """Recognize a leading call, leaving names elsewhere in the sentence to the classifier."""
    text = text.lstrip().casefold()
    mention = _USER_MENTION.match(text)
    if mention and not re.match(r"\w", text[mention.end():]):
        target_id = int(mention[1])
        return target_id != bot_id and any(
            user.id == target_id and getattr(user, "bot", False)
            for user in getattr(message, "mentions", ())
        )
    return any(re.match(re.escape(prefix.casefold()) + r"(?!\w)", text) for prefix in prefixes)


@dataclass(frozen=True)
class Scope:
    guild_id: int | None
    channel_id: int
    user_id: int
    public_at_capture: bool = False

    @property
    def realm(self):
        return f"guild:{self.guild_id}" if self.guild_id is not None else f"dm:{self.user_id}"

    @property
    def channel(self):
        return f"{self.realm}:channel:{self.channel_id}"

    @property
    def conversation(self):
        return f"{self.realm}:channel:{self.channel_id}:user:{self.user_id}"

    @property
    def user_note(self):
        return f"{self.realm}:user:{self.user_id}"


def is_automated_message(message) -> bool:
    return bool(getattr(message.author, "bot", False)) or getattr(message, "webhook_id", None) is not None


def trigger_text(message, bot_id: int, dm_always_reply: bool = False,
                 prefixes: tuple[str, ...] = ("리오야",), *,
                 always_reply_channel_ids: tuple[int, ...] = (),
                 reply_author_id: int | None = None,
                 reply_to_rio: bool = False) -> str | None:
    if getattr(message.author, "id", None) == bot_id:
        return None
    raw = message.content.lstrip()
    # Discord includes the replied-to author in mentions only when reply ping is enabled.
    # Do not infer a ping merely from message.reference.
    ping = any(user.id == bot_id for user in getattr(message, "mentions", ()))
    matched = max((prefix for prefix in prefixes if raw.startswith(prefix)),
                  key=len, default=None)
    keyword = matched is not None
    guild = getattr(message, "guild", None)
    automated = is_automated_message(message)
    if automated:
        directed = (
            ping or keyword or reply_author_id == bot_id
            or bot_id in mentioned_user_ids(raw) or _RIO_NAME.search(raw)
        )
        if guild is None or not directed:
            return None
    elif guild is not None and always_reply_channel_ids:
        channel_id = getattr(getattr(message, "channel", None), "id", None)
        if channel_id in always_reply_channel_ids and not (ping or keyword):
            return raw.strip()
    if not automated and not (
        ping or keyword or (reply_to_rio and reply_author_id == bot_id) or (guild is None and dm_always_reply)
    ):
        return None
    raw = re.sub(rf"<@!?{bot_id}>", "", raw).lstrip()
    # Re-check after removing a leading mention, so `<@bot> 리오야 ...` is normalized too.
    matched = max((prefix for prefix in prefixes if raw.startswith(prefix)),
                  key=len, default=None)
    if matched is not None:
        raw = raw[len(matched):].lstrip(" \t\n,:：!！?？~")
    return raw.strip()


def chunks(text: str, limit: int = 1900):
    # Count UTF-16 units conservatively, including emoji; Discord limit is 2000.
    part, size = [], 0
    for char in re.findall(r"<a?:[^:<>\s]{1,32}:\d{1,20}>|.", text, flags=re.DOTALL):
        n = len(char.encode("utf-16-le")) // 2
        if size + n > limit:
            yield "".join(part)
            part, size = [], 0
        part.append(char)
        size += n
    if part:
        yield "".join(part)
