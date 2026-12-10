"""(#1484) HACS shows the README of the INSTALLED version, and every README
links its images on main. An image deleted from main breaks the page for
everyone still on an older version. Keep them."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW = re.compile(r"raw\.githubusercontent\.com/traktore-org/sem-community/main/([^\s)\"']+)")

# Linked by the READMEs of 1.x to 2.2 (removed from main 17.11.2026, restored).
OLD_README_IMAGES = [
    "docs/images/sem_battery_tab.png",
    "docs/images/sem_config_tab.png",
    "docs/images/sem_control_tab.png",
    "docs/images/sem_costs_tab.png",
    "docs/images/sem_energy_tab.png",
    "docs/images/sem_ev_tab.png",
    "docs/images/sem_home_tab.png",
    "docs/images/sem_integration_detail.png",
    "docs/images/sem_system_diagram_animated.gif",
    "docs/images/sem_system_tab.png",
]


def test_images_old_readmes_link_still_exist():
    missing = [p for p in OLD_README_IMAGES if not (ROOT / p).is_file()]
    assert not missing, f"an older version's README links these: {missing}"


def test_every_image_this_readme_links_exists():
    linked = RAW.findall((ROOT / "README.md").read_text(encoding="utf-8"))
    assert linked
    missing = [p for p in linked if not (ROOT / p).is_file()]
    assert not missing, f"README links files main does not have: {missing}"
