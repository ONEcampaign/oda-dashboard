"""Regenerate every topic_page output the scripts write.

Run with ``PYTHONPATH=. uv run python -m src.data.topic_page.run_all``. Each script also
runs on its own as ``python -m src.data.topic_page.<script>``, which leaves the key number
last_data_update as it was.
"""

from datetime import UTC, datetime
from pathlib import Path

from src.data.config import PATHS, logger
from src.data.topic_page import overview, total_excl_donor, total_oda_gni
from src.data.topic_page.common import KEY_NUMBERS_FILE, update_key_number


def _outputs(folder: Path) -> dict[str, bytes]:
    """The contents of every file in the folder, by name."""
    return {path.name: path.read_bytes() for path in folder.iterdir() if path.is_file()}


def main() -> None:
    """Run each topic page script, and date the outputs if any of them changed.

    The article shows last_data_update as its "Data Updated" date, so a run that gives the
    same figures keeps the earlier date.
    """
    before = _outputs(PATHS.TOPIC_PAGE)
    total_oda_gni.main()
    total_excl_donor.main()
    overview.main()
    if _outputs(PATHS.TOPIC_PAGE) == before:
        logger.info("No topic_page output changed; last_data_update stays as it was")
        return
    today = datetime.now(UTC).date().isoformat()
    update_key_number(PATHS.TOPIC_PAGE / KEY_NUMBERS_FILE, {"last_data_update": today})


if __name__ == "__main__":
    main()
