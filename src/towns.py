"""Town pages inside a JAKIM prayer zone.

A zone name lists every district it covers ("KTN01 - Kota Bharu, Bachok, Pasir
Puteh, Tumpat, ..."), but only the first one gets the zone page's title, H1 and
URL. People search "waktu solat tumpat", not "waktu solat kota bharu", so the
remaining places each get a page under their zone:

    /zon/<zone-slug>/<town-slug>/   e.g. /zon/kota-bharu/tumpat/

The times are the zone's times (JAKIM computes per zone, not per town), so the
pages reuse render_zone_page with the town name in the title, H1, description
and breadcrumbs. Towns are listed in TOWNS_BY_ZONE for sibling links.
"""

from zones import ZONES, slugify, zone_primary

# Towns people search for that the JAKIM zone name does not spell out. Each is
# a town inside the zone named; the value is the JAKIM zone code.
PLACE_ALIASES = {
    # Selangor: SGR01 covers Gombak, Petaling, Sepang, Hulu Langat, Hulu
    # Selangor and Shah Alam.
    "Cyberjaya": "SGR01",
    "Bangi": "SGR01",
    "Kajang": "SGR01",
    "Ampang": "SGR01",
    "Petaling Jaya": "SGR01",
    "Subang Jaya": "SGR01",
    "Puchong": "SGR01",
    "Rawang": "SGR01",
    "Selayang": "SGR01",
    "Sungai Buloh": "SGR01",
    "Seri Kembangan": "SGR01",
    # SGR03 covers Klang and Kuala Langat.
    "Banting": "SGR03",
    # Kedah: KDH01 is Kota Setar (Alor Setar), KDH02 is Kuala Muda (Sungai
    # Petani).
    "Alor Setar": "KDH01",
    "Sungai Petani": "KDH02",
    # Negeri Sembilan: NGS03 is Port Dickson and Seremban.
    "Nilai": "NGS03",
    # Johor: JHR02 covers Johor Bahru district.
    "Skudai": "JHR02",
    "Iskandar Puteri": "JHR02",
    # Perak: PRK05 lists Kg.Gajah, normalised to Kampung Gajah below.
}

# Entries in zone names that are not a place: whole-state zones and the
# special Sarawak zone. They must not become pages.
_NOT_PLACES = {"seluruh negeri melaka", "zon khas (kawasan khas)"}

# Abbreviations JAKIM uses in the zone names, expanded for the page title.
_EXPANSIONS = (
    ("Kg.", "Kampung "),
    ("Sg.", "Sungai "),
)


def _clean(name: str) -> str:
    name = name.strip()
    for short, full in _EXPANSIONS:
        name = name.replace(short, full)
    if name.startswith("Mukim "):
        name = name[len("Mukim "):]
    return " ".join(name.split())


def _district_names(zone_name: str) -> list:
    """Every district/town written in a zone name, e.g.

    "KTN01 - Kota Bharu, Bachok, Mukim Chiku" -> ["Kota Bharu", "Bachok", "Chiku"]
    """
    location = zone_name.split(" - ", 1)[1] if " - " in zone_name else zone_name
    names = []
    for chunk in location.split(","):
        for piece in chunk.split("&"):
            piece = _clean(piece)
            if piece:
                names.append(piece)
    return names


TOWNS = []
TOWNS_BY_ZONE = {}
TOWN_INDEX = {}


def _add(zone_code: str, state: str, name: str) -> None:
    slug = slugify(name)
    if not slug or not name:
        return
    existing = TOWNS_BY_ZONE.setdefault(zone_code, [])
    if any(town["slug"] == slug for town in existing):
        return
    town = {"name": name, "slug": slug, "zone": zone_code, "state": state}
    existing.append(town)
    TOWNS.append(town)
    TOWN_INDEX[(zone_code, slug)] = town


for _state, _zones in ZONES.items():
    for _zone_name, _data in _zones.items():
        _code = _data["zone"]
        _primary_slug = slugify(zone_primary(_code, _zone_name))
        for _name in _district_names(_zone_name):
            if _name.lower() in _NOT_PLACES:
                continue
            if slugify(_name) == _primary_slug:
                continue
            _add(_code, _state, _name)

for _name, _code in PLACE_ALIASES.items():
    _state = next(
        state
        for state, zones in ZONES.items()
        if any(data["zone"] == _code for data in zones.values())
    )
    _add(_code, _state, _name)

# Order each zone's towns alphabetically so the sibling links read the same on
# every page of the zone.
for _code in TOWNS_BY_ZONE:
    TOWNS_BY_ZONE[_code].sort(key=lambda town: town["name"].lower())


def get_town(zone_code: str, slug: str):
    """Town dict for (zone code, slug), or None."""
    return TOWN_INDEX.get((zone_code, slug))


def towns_for_zone(zone_code: str) -> list:
    """Towns that have a page under this zone."""
    return TOWNS_BY_ZONE.get(zone_code, [])


# Town slugs are unique across Malaysia, so a bare /zon/<town-slug>/ can be
# redirected to the town's zone page instead of 404ing. Built defensively: a
# slug that ever clashed across zones is left out rather than guessed at.
_slug_counts = {}
for _town in TOWNS:
    _slug_counts[_town["slug"]] = _slug_counts.get(_town["slug"], 0) + 1
TOWN_BY_SLUG = {
    town["slug"]: town for town in TOWNS if _slug_counts[town["slug"]] == 1
}
