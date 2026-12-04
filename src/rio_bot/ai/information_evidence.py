def search_mode(request, references, *, enabled, default_location=""):
    """Availability is a setting; the answering model decides whether to search.

    Route, freshness, and retrieved references remain context hints, never tool gates.
    """
    return "auto" if enabled else "none"
