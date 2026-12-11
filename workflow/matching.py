"""Text normalization, relevance and excerpts used by search and previews."""


def clean(text):
    return " ".join(text.split())


def fold(text):
    return text.casefold().replace("ё", "е")


def normalize(text):
    return fold(clean(text))


def cloud_rank(title, body, query):
    title = normalize(title)
    if title == query:
        return 0
    if query in title:
        return 1
    terms = query.split()
    if all(term in title for term in terms):
        return 2
    body = normalize(body)
    if query in body:
        return 3
    if all(term in body for term in terms):
        return 4
    return 5


def excerpt(body, query):
    body = clean(body)
    folded = fold(body)
    offset = folded.find(query)
    if offset < 0:
        positions = (folded.find(term) for term in query.split())
        offset = min((position for position in positions if position >= 0), default=0)
    start = max(0, offset - 22)
    end = min(len(body), start + 135)
    return ("…" if start else "") + body[start:end] + ("…" if end < len(body) else "")
