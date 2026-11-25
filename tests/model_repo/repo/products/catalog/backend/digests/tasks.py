from products.catalog.backend.logic.digest_lines import digest_lines


def send_digest(team_id: int) -> str:
    from products.catalog.backend.logic.digest_format import digest_text

    return digest_text(digest_lines(team_id))
