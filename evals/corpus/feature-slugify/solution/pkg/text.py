import re


def title_case(text):
    """Capitalise the first letter of every word."""
    return " ".join(word[:1].upper() + word[1:] for word in text.split(" "))


def slugify(text, max_length=None):
    """Turn text into a URL slug: lowercase letters and digits separated by single hyphens."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if max_length is not None:
        slug = slug[:max_length].rstrip("-")
    return slug
