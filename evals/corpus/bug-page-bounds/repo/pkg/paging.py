def paginate(items, page, per_page):
    """Return the items on one page. Pages are numbered from 1."""
    start = (page - 1) * per_page
    return list(items[start:start + per_page])
