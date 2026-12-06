"""The vcpi wordmark and its color gradient."""

LOGO = r"""
                                 ███
                                ░░░
 █████ █████  ██████  ████████  ████
░░███ ░░███  ███░░███░░███░░███░░███
 ░███  ░███ ░███ ░░░  ░███ ░███ ░███
 ░░███ ███  ░███  ███ ░███ ░███ ░███
  ░░█████   ░░██████  ░███████  █████
   ░░░░░     ░░░░░░   ░███░░░  ░░░░░
                      ░███
                      █████
                     ░░░░░
""".strip("\n")


def logo_colour(column: int, row: int, width: int, height: int) -> tuple[int, int, int]:
    """Diagonal blend with broad yellow/purple ends and a narrow green centre."""
    position = (0.8 * column / max(width - 1, 1)
                + 0.2 * row / max(height - 1, 1) - 0.1) / 0.8
    yellow, green, purple = (255, 224, 55), (0, 198, 0), (132, 4, 217)
    if position <= 0.28:
        return yellow
    if position >= 0.72:
        return purple
    if position <= 0.5:
        start, end = yellow, green
        fraction = (position - 0.28) / 0.22
    else:
        start, end = green, purple
        fraction = (position - 0.5) / 0.22
    r, g, b = (int(a + (b - a) * fraction) for a, b in zip(start, end))
    return r, g, b
