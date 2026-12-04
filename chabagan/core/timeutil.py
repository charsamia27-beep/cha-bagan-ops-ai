from datetime import datetime, timezone, timedelta

BST = timezone(timedelta(hours=6))


def parse_iso(value):
    """Offset-aware ISO 8601 -> epoch seconds (UTC). Rejects naive times."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError(f"timestamp without UTC offset: {value!r}")
    return dt.timestamp()


def to_utc_iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def to_bst(epoch):
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, BST).strftime("%Y-%m-%d %H:%M:%S BST")


def human_age(seconds):
    seconds = int(abs(seconds))
    if seconds < 3600:
        return f"{seconds // 60} min"
    return f"{seconds // 3600} h {(seconds % 3600) // 60} min"
