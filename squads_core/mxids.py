"""Matrix IDs."""


def localpart(mxid: str) -> str:
    """@maya:squads.local → maya. A bare name comes back as it is."""
    return mxid.split(":")[0].lstrip("@")
