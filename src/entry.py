"""Cloudflare Worker entry point for Waktu Solat Malaysia - SSR with offline PWA support."""

import json
from datetime import datetime, timedelta
from html import escape
from urllib.parse import urlparse, parse_qs

from workers import Response, WorkerEntrypoint

from prayer import calc_times, fmt_min, diff_str, to_hijri, MYT
from template import render as render_template
from template import OG_IMAGE_PATH, OG_IMAGE_ALT, OG_IMAGE_WIDTH, OG_IMAGE_HEIGHT
from zones import ZONES, get_zone_by_code, get_all_zones_flat, zone_primary, slugify as _slugify
from towns import get_town, towns_for_zone, TOWNS_BY_ZONE, TOWN_BY_SLUG
from content import all_articles, all_panduan
from kiblat import render_kiblat
from pages import (
    notice_banner,
    render_article,
    render_index,
    render_panduan,
    render_panduan_index,
    render_sitemap,
    render_state_index,
    render_zone_index,
)

# Default zone - the original PWA opens on Johor (JHR02).
DEFAULT_ZONE = "JHR02"

# Generic, app-level description used for the meta/OG/Twitter description on the
# root page. Zone pages describe their own prayer times instead.
SITE_DESCRIPTION = (
    "Kalkulator waktu solat Malaysia yang boleh dipasang pada telefon "
    "dan digunakan sepenuhnya tanpa internet selepas lawatan pertama."
)

# Prayer metadata with Arabic names (matching original design)
PRAYERS = [
    {"key": "imsak", "name": "Imsak", "ar": "إمساك", "dim": True},
    {"key": "fajr", "name": "Subuh", "ar": "الفجر", "dim": False},
    {"key": "syuruk", "name": "Syuruk", "ar": "الشروق", "dim": True},
    {"key": "dhuhr", "name": "Zohor", "ar": "الظهر", "dim": False},
    {"key": "asr", "name": "Asar", "ar": "العصر", "dim": False},
    {"key": "maghrib", "name": "Maghrib", "ar": "المغرب", "dim": False},
    {"key": "isyak", "name": "Isyak", "ar": "العشاء", "dim": False},
]
PRAYER_NAMES = {p["key"]: p["name"] for p in PRAYERS}
PRAYER_ICONS = {
    "imsak": "🌙",
    "fajr": "🌅",
    "syuruk": "☀️",
    "dhuhr": "🌤️",
    "asr": "⛅",
    "maghrib": "🌇",
    "isyak": "🌃",
}

# Map SEO-friendly slugs to JAKIM zone codes (e.g. /zon/johor-bahru/).
# The reverse map gives each zone's canonical slug; zones without one are
# served (and canonicalized) at their code URL, /zon/<code>/.
SLUG_TO_ZONE = {}
_zone_slugs_seen = set()
for _state, _zones in ZONES.items():
    for _name, _data in _zones.items():
        _code = _data["zone"]
        _primary = zone_primary(_code, _name)
        slug = _slugify(_primary)
        if slug in _zone_slugs_seen:
            slug = _slugify(_primary + "-" + _state)
        _zone_slugs_seen.add(slug)
        SLUG_TO_ZONE[slug] = _code
ZONE_TO_SLUG = {code: slug for slug, code in SLUG_TO_ZONE.items()}

# Slugs derived from the old zone names, kept so the URLs that were already in
# sitemap.xml redirect instead of 404ing.
LEGACY_ZONE_SLUGS = {
    "pulau-aur-pulau-pemanggil": "pulau-aur",
    "seluruh-negeri-melaka": "melaka",
    "bandar-tawau": "tawau",
    "zon-khas-(kawasan-khas)": "kawasan-khas-sarawak",
}


def _state_slug(state: str) -> str:
    """URL slug for a state: 'W.P. Kuala Lumpur & Putrajaya' -> 'kuala-lumpur-putrajaya'."""
    return _slugify(state.replace("W.P. ", "").replace(" & ", "-"))


# Only states with more than one zone get a hub at /zon/<state>/. A state with a
# single zone is served by that zone's page - "waktu solat melaka" and the MLK01
# zone page are the same page - which also keeps "melaka" and "labuan" from
# meaning two different URLs.
STATE_TO_SLUG = {}
SLUG_TO_STATE = {}
for _state, _zones in ZONES.items():
    if len(_zones) < 2:
        continue
    _slug = _state_slug(_state)
    STATE_TO_SLUG[_state] = _slug
    SLUG_TO_STATE[_slug] = _state


def _is_zone_code(text: str) -> bool:
    """A JAKIM zone code like JHR02 (letters + digits), not a slug."""
    return len(text) == 5 and text[:3].isalpha() and text[3:].isdigit()


# prayer countdown. Imsak and Syuruk are excluded, as in the original.
ACTIVE_KEYS = ["fajr", "dhuhr", "asr", "maghrib", "isyak"]

DAY_NAMES = ["Isnin", "Selasa", "Rabu", "Khamis", "Jumaat", "Sabtu", "Ahad"]
MONTH_NAMES = ["Jan", "Feb", "Mac", "Apr", "Mei", "Jun", "Jul", "Ogo", "Sep", "Okt", "Nov", "Dis"]


class Default(WorkerEntrypoint):
    """Main Worker entry point."""

    async def fetch(self, request):
        """Handle incoming requests."""
        url = urlparse(request.url)
        # Request host. Redirects use this so they stay on the host being browsed.
        base_url = f"{url.scheme}://{url.netloc}"
        # Canonical/og:url origin comes from configuration (top-level `vars` for
        # production, `previews.vars` for Previews) so Preview and per-deployment
        # hostnames all point at one stable URL. Falls back to the request host.
        site_origin = (getattr(self.env, "SITE_ORIGIN", None) or base_url).rstrip("/")

        # Force trailing slash on page URLs (SEO canonicalization).
        original_path = url.path or "/"
        if (
            original_path not in ("/", "")
            and not original_path.endswith("/")
            and "." not in original_path.rsplit("/", 1)[-1]
        ):
            new_url = f"{base_url}{original_path}/"
            if url.query:
                new_url += f"?{url.query}"
            return Response("", status=301, headers={"Location": new_url})

        path = original_path.rstrip("/") or "/"

        # API endpoint for JSON data: /api/zon/JHR02/
        if path.startswith("/api/zon/"):
            return self.api_zone(path.split("/")[-1].upper())

        # Legacy API path: /api/zone/JHR02 -> /api/zon/JHR02/
        if path.startswith("/api/zone/"):
            code = path.split("/")[-1].upper()
            return Response("", status=301, headers={"Location": f"{base_url}/api/zon/{code}/"})

        # Service worker
        if path == "/sw.js":
            return self.serve_sw_js()

        # Manifest
        if path == "/manifest.webmanifest":
            return self.serve_manifest()

        # Content pages: /artikel/ and /artikel/<slug>/
        if path == "/artikel":
            return self.serve_content_page(render_index(site_origin))
        if path.startswith("/artikel/"):
            slug = path.strip("/").split("/")[-1]
            html = render_article(slug, site_origin)
            if html is None:
                return Response("Not Found", status=404)
            return self.serve_content_page(html)

        # Guide pages: /panduan/ and /panduan/<slug>/
        if path == "/panduan":
            return self.serve_content_page(render_panduan_index(site_origin))
        if path.startswith("/panduan/"):
            slug = path.strip("/").split("/")[-1]
            html = render_panduan(slug, site_origin)
            if html is None:
                return Response("Not Found", status=404)
            return self.serve_content_page(html)

        # Qibla direction finder
        if path == "/kiblat":
            return self.serve_kiblat(site_origin)

        # Sitemap and robots for crawlers
        if path == "/sitemap.xml":
            return self.serve_sitemap(site_origin)
        if path == "/robots.txt":
            return self.serve_robots(site_origin)

        # Zone index: every JAKIM zone, grouped by state
        if path == "/zon":
            return self.serve_zone_index(site_origin)

        # Zone page: /zon/JHR02 or /zon/johor-bahru/ (legacy /zone/... redirects)
        if path.startswith("/zone/"):
            segment = path.strip("/").split("/")[-1]
            code = segment.upper() if _is_zone_code(segment) else SLUG_TO_ZONE.get(segment)
            if code is None or get_zone_by_code(code) is None:
                return Response("Not Found", status=404)
            slug = ZONE_TO_SLUG.get(code)
            target = f"zon/{slug}" if slug else f"zon/{code}"
            return Response("", status=301, headers={"Location": f"{base_url}/{target}/"})
        if path.startswith("/zon/"):
            parts = path.strip("/").split("/")
            # Town page: /zon/<zone-slug>/<town-slug>/ (towns.py)
            if len(parts) == 3:
                zone_seg, town_slug = parts[1], parts[2]
                code = (
                    zone_seg.upper()
                    if _is_zone_code(zone_seg)
                    else SLUG_TO_ZONE.get(zone_seg)
                )
                if code is None or get_zone_by_code(code) is None:
                    return Response("Not Found", status=404)
                town = get_town(code, town_slug)
                if town is None:
                    return Response("Not Found", status=404)
                slug = ZONE_TO_SLUG.get(code)
                base = f"/zon/{slug}" if slug else f"/zon/{code}"
                canonical = f"{site_origin}{base}/{town['slug']}/"
                return self.render_zone_page(
                    code, site_origin, canonical=canonical, town=town
                )
            if len(parts) > 3:
                return Response("Not Found", status=404)
            segment = parts[1]
            if segment in LEGACY_ZONE_SLUGS:
                return Response(
                    "",
                    status=301,
                    headers={"Location": f"{base_url}/zon/{LEGACY_ZONE_SLUGS[segment]}/"},
                )
            # State hubs are only built for multi-zone states, so this never
            # shadows a zone slug.
            if segment in SLUG_TO_STATE:
                return self.render_state_page(SLUG_TO_STATE[segment], site_origin)
            code = segment.upper() if _is_zone_code(segment) else SLUG_TO_ZONE.get(segment)
            if code is None or get_zone_by_code(code) is None:
                # A bare town slug: send it to the town page under its zone.
                town = TOWN_BY_SLUG.get(segment)
                if town is not None:
                    zone_slug = ZONE_TO_SLUG.get(town["zone"], town["zone"])
                    return Response(
                        "",
                        status=301,
                        headers={
                            "Location": f"{base_url}/zon/{zone_slug}/{town['slug']}/"
                        },
                    )
                return Response("Not Found", status=404)
            # Canonical: the slug URL when the zone has one, else the code URL.
            slug = ZONE_TO_SLUG.get(code)
            canonical = (
                f"{site_origin}/zon/{slug}/" if slug else f"{site_origin}/zon/{code}/"
            )
            return self.render_zone_page(code, site_origin, canonical=canonical)

        # Root - default zone, overridable with ?zone=JHR02
        if path == "/":
            zone_param = parse_qs(url.query).get("zone", [None])[0]
            return self.render_zone_page(
                (zone_param or DEFAULT_ZONE).upper(),
                site_origin,
                is_index=zone_param is None,
            )

        return Response("Not Found", status=404)

    def api_zone(self, zone_code: str):
        """Return prayer times as JSON API."""
        result = self.get_zone_times(zone_code)
        if result is None:
            return Response(
                json.dumps({"error": "Zone not found"}),
                status=404,
                headers={"Content-Type": "application/json"},
            )

        return Response(
            json.dumps(result),
            headers={
                "Content-Type": "application/json",
                "Cache-Control": "public, max-age=3600",
            },
        )

    def get_zone_times(self, zone_code: str):
        """Calculate prayer times for a zone."""
        found = get_zone_by_code(zone_code)
        if found is None:
            return None
        return self.build_times(found, datetime.now(MYT))

    def build_times(self, found, now: datetime):
        """Build the per-zone times payload from a (state, zone_name, data) tuple."""
        state, zone_name, data = found
        elev = data.get("elev", 10)

        west_times = calc_times(
            now, data["west"]["lat"], data["west"]["lng"], data["tz"], elev
        )
        east_times = calc_times(
            now, data["east"]["lat"], data["east"]["lng"], data["tz"], elev
        )

        return {
            "zone": data["zone"],
            "state": state,
            "zone_name": zone_name,
            "date": now.strftime("%Y-%m-%d"),
            "hijri": to_hijri(now),
            "west": {
                "label": data["west"]["label"],
                "lat": data["west"]["lat"],
                "lng": data["west"]["lng"],
                "times": {k: fmt_min(v) for k, v in west_times.items()},
            },
            "east": {
                "label": data["east"]["label"],
                "lat": data["east"]["lat"],
                "lng": data["east"]["lng"],
                "times": {k: fmt_min(v) for k, v in east_times.items()},
            },
        }

    def active_prayer(self, west_min: dict, now: datetime):
        """Current prayer period, matching the original render().

        Returns the last obligatory prayer whose time has passed, or None before
        Subuh.
        """
        now_min = now.hour * 60 + now.minute + now.second / 60
        for key in reversed(ACTIVE_KEYS):
            t = west_min.get(key)
            if t is not None and now_min >= t:
                return key
        return None

    def next_prayer(self, west_min: dict, now: datetime, data: dict):
        """Next prayer after `now` on the west (official) times.

        Returns (key, minutes_from_local_midnight). The minutes exceed 1440 when
        the next prayer is tomorrow's Fajr, matching the original countdown.
        """
        now_min = now.hour * 60 + now.minute + now.second / 60
        for key in ACTIVE_KEYS:
            t = west_min.get(key)
            if t is not None and now_min < t:
                return key, t

        # Nothing left today: use tomorrow's Fajr, computed for tomorrow's date.
        tomorrow = now + timedelta(days=1)
        elev = data.get("elev", 10)
        tmr = calc_times(
            tomorrow, data["west"]["lat"], data["west"]["lng"], data["tz"], elev
        )
        if tmr["fajr"] is None:
            return None, None
        return "fajr", tmr["fajr"] + 1440

    def render_zone_page(
        self,
        zone_code: str,
        site_origin: str = "",
        canonical: str = None,
        is_index: bool = False,
        town: dict | None = None,
    ):
        """Render the full SSR page for a zone, matching the original PWA."""
        found = get_zone_by_code(zone_code)
        if found is None:
            return self.render_zone_selector("Zon tidak ditemui")

        state, zone_name, data = found
        now = datetime.now(MYT)
        elev = data.get("elev", 10)
        west_min = calc_times(
            now, data["west"]["lat"], data["west"]["lng"], data["tz"], elev
        )
        east_min = calc_times(
            now, data["east"]["lat"], data["east"]["lng"], data["tz"], elev
        )
        west_times = {k: fmt_min(v) for k, v in west_min.items()}
        east_times = {k: fmt_min(v) for k, v in east_min.items()}

        active_key = self.active_prayer(west_min, now)
        next_key, next_min = self.next_prayer(west_min, now, data)
        next_name = PRAYER_NAMES.get(next_key, "—") if next_key else "—"
        next_time = fmt_min(next_min) if next_min is not None else "—"

        # Countdown to the next prayer. Absolute minutes from local midnight, so
        # tomorrow's Fajr (>= 1440) is handled like the original.
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if next_min is None:
            countdown = "--:--:--"
            next_at_ms = 0
        else:
            target = midnight + timedelta(minutes=next_min)
            diff_seconds = int((target - now).total_seconds())
            if diff_seconds < 0:
                diff_seconds += 86400
            countdown = (
                f"{diff_seconds // 3600:02d}:"
                f"{(diff_seconds % 3600) // 60:02d}:"
                f"{diff_seconds % 60:02d}"
            )
            next_at_ms = int(target.timestamp() * 1000)

        # Zone selector options
        state_options = ""
        for s in ZONES:
            selected = " selected" if s == state else ""
            state_options += (
                f'        <option value="{escape(s)}"{selected}>{escape(s)}</option>\n'
            )

        zone_options = ""
        for zn, zn_data in ZONES[state].items():
            selected = " selected" if zn == zone_name else ""
            # Option values are the canonical slug (e.g. kota-setar), not the
            # JAKIM code, so the dropdown links to the SEO-friendly URL.
            slug = ZONE_TO_SLUG.get(zn_data["zone"], zn_data["zone"])
            zone_options += (
                f'        <option value="{escape(slug)}"{selected}>'
                f"{escape(zn)}</option>\n"
            )

        # Zone reference note, exactly as the original builds it
        zone_info = (
            f"Zon <b>{escape(data['zone'])}</b> &nbsp;·&nbsp; "
            f"Barat: <b>{escape(data['west']['label'])}</b> "
            f"({data['west']['lat']:.2f}°N, {data['west']['lng']:.2f}°E) &nbsp;·&nbsp; "
            f"Timur: <b>{escape(data['east']['label'])}</b> "
            f"({data['east']['lat']:.2f}°N, {data['east']['lng']:.2f}°E)"
        )

        # Prayer rows
        rows = []
        for p in PRAYERS:
            key = p["key"]
            is_active = key == active_key
            row_class = (
                "prayer-row"
                + (" dim-row" if p["dim"] else "")
                + (" active" if is_active else "")
            )
            d = diff_str(_to_minutes(west_times[key]), _to_minutes(east_times[key]))
            row = (
                f'      <div class="{row_class}">\n'
                f'        <div class="prayer-icon">{PRAYER_ICONS.get(key, "")}</div>\n'
                f'        <div class="prayer-info">\n'
                f'          <span class="prayer-name-ms">{p["name"]}</span>\n'
                f'          <span class="prayer-name-ar">{p["ar"]}</span>\n'
                f"        </div>\n"
                f'        <div class="t-cell">\n'
                f'          <span class="t-val w">{west_times[key]}</span>\n'
            )
            if d:
                row += f'          <span class="t-diff">{d}</span>\n'
            row += (
                f"        </div>\n"
                f'        <div class="t-cell"><span class="t-val e">{east_times[key]}</span></div>\n'
            )
            if is_active:
                row += '        <span class="active-badge">Sekarang</span>\n'
            row += "      </div>"
            rows.append(row)
        prayer_rows = "\n".join(rows)

        # SEO
        location = zone_name.split(" - ", 1)[1] if " - " in zone_name else zone_name
        primary = zone_primary(data["zone"], zone_name)
        # Town pages (/zon/<zone>/<town>/) name the town in the title, H1 and
        # description; the times stay the zone's, because JAKIM computes per
        # zone. The zone page itself keeps the primary place name.
        place = town["name"] if town else primary
        if is_index:
            # The root page is the app itself, not one zone.
            title = "Waktu Solat Malaysia"
            heading = "Waktu Solat Malaysia"
            table_title = "Waktu Solat Hari Ini"
        else:
            title = f"Waktu Solat {place} Hari Ini - Jadual {now.year}"
            heading = f"Waktu Solat {place}"
            table_title = f"Jadual Waktu Solat {place} Hari Ini"
        if town:
            description = (
                f"Waktu solat hari ini di {place}, {state} "
                f"(zon {data['zone']} - {location}). "
                f"Subuh {west_times['fajr']}, Zohor {west_times['dhuhr']}, "
                f"Asar {west_times['asr']}, Maghrib {west_times['maghrib']}, "
                f"Isyak {west_times['isyak']}."
            )
        else:
            description = (
                f"Waktu solat hari ini di {location}, {state}. "
                f"Subuh {west_times['fajr']}, Zohor {west_times['dhuhr']}, "
                f"Asar {west_times['asr']}, Maghrib {west_times['maghrib']}, "
                f"Isyak {west_times['isyak']}."
            )
        # The root page describes the app rather than a single zone; zone pages
        # keep the specific, prayer-time description.
        meta_description = SITE_DESCRIPTION if is_index else description
        if canonical is None:
            if is_index:
                canonical = f"{site_origin}/"
            else:
                canonical = (
                    f"{site_origin}/zon/{ZONE_TO_SLUG.get(zone_code, zone_code)}/"
                )

        # Breadcrumbs: the root page is the app entry, not a zone, so it carries
        # none. Zone pages sit under their state hub when the state has one,
        # then under the /zon/ index.
        breadcrumbs = ""
        crumbs = []
        if not is_index:
            trail = [("Utama", "/"), ("Zon", "/zon/")]
            if state in STATE_TO_SLUG:
                trail.append((state, f"/zon/{STATE_TO_SLUG[state]}/"))
            if town:
                # Town pages sit under their zone page: Utama > Zon > (Negeri)
                # > Zon <primary> > Bandar.
                trail.append(
                    (primary, f"/zon/{ZONE_TO_SLUG.get(zone_code, zone_code)}/")
                )
            links = "".join(
                f'<a href="{href}">{escape(name)}</a>'
                '<span class="sep">&rsaquo;</span>'
                for name, href in trail
            )
            breadcrumbs = (
                '    <nav class="breadcrumbs" aria-label="Jejak navigasi">'
                f"{links}"
                f'<span aria-current="page">{escape(place)}</span>'
                "</nav>\n"
            )
            crumbs = [
                {"name": name, "item": f"{site_origin}{href}"} for name, href in trail
            ]
            crumbs.append({"name": heading, "item": canonical})

        json_ld = {
            "@context": "https://schema.org",
            "@type": "WebPage",
            "name": title,
            "description": description,
            "datePublished": now.strftime("%Y-%m-%d"),
            "mainEntity": {
                "@type": "ItemList",
                "name": (
                    f"Waktu Solat {place}" if town else f"Waktu Solat {location}"
                ),
                "itemListElement": [
                    {
                        "@type": "ListItem",
                        "position": i + 1,
                        "name": p["name"],
                        "description": f"{west_times[p['key']]} ({data['west']['label']})",
                    }
                    for i, p in enumerate(PRAYERS)
                ],
            },
        }
        if crumbs:
            # A second top-level object: Google reads BreadcrumbList on its own.
            json_ld = [
                json_ld,
                {
                    "@context": "https://schema.org",
                    "@type": "BreadcrumbList",
                    "itemListElement": [
                        {
                            "@type": "ListItem",
                            "position": i,
                            "name": crumb["name"],
                            "item": crumb["item"],
                        }
                        for i, crumb in enumerate(crumbs, start=1)
                    ],
                },
            ]

        html = render_template(
            title=escape(title),
            h1=escape(heading),
            breadcrumbs=breadcrumbs,
            table_title=escape(table_title),
            page_notes=(
                ""
                if is_index
                else self.zone_notes(
                    location, west_times, zone_code=data["zone"], town=town
                )
            ),
            description=escape(meta_description, quote=True),
            canonical=canonical,
            og_image=f"{site_origin}{OG_IMAGE_PATH}",
            og_image_alt=escape(OG_IMAGE_ALT, quote=True),
            og_image_width=OG_IMAGE_WIDTH,
            og_image_height=OG_IMAGE_HEIGHT,
            json_ld=json.dumps(json_ld, ensure_ascii=False),
            state_options=state_options,
            zone_options=zone_options,
            zone_info=zone_info,
            hijri=to_hijri(now),
            day_name=DAY_NAMES[now.weekday()],
            miladi=f"{now.day} {MONTH_NAMES[now.month - 1]} {now.year}",
            next_name=next_name,
            next_time=next_time,
            countdown=countdown,
            prayer_rows=prayer_rows,
            zones_data=json.dumps(
                {
                    s: [
                        [zn, ZONE_TO_SLUG.get(d["zone"], d["zone"])]
                        for zn, d in ZONES[s].items()
                    ]
                    for s in ZONES
                },
                ensure_ascii=False,
            ),
            next_at_ms=next_at_ms,
            current_state=json.dumps(state),
            current_zone=json.dumps(zone_name),
            announcement=notice_banner(now),
        )

        return Response(
            html,
            headers={
                "Content-Type": "text/html; charset=utf-8",
                "Cache-Control": "public, max-age=300",
            },
        )

    def render_state_page(self, state: str, site_origin: str = ""):
        """The /zon/<state>/ hub: today's times for every zone in the state."""
        now = datetime.now(MYT)
        rows = []
        for zone_name, data in ZONES[state].items():
            times = calc_times(
                now,
                data["west"]["lat"],
                data["west"]["lng"],
                data["tz"],
                data.get("elev", 10),
            )
            rows.append(
                {
                    "slug": ZONE_TO_SLUG.get(data["zone"], data["zone"]),
                    "primary": zone_primary(data["zone"], zone_name),
                    "location": (
                        zone_name.split(" - ", 1)[1] if " - " in zone_name else zone_name
                    ),
                    "times": {k: fmt_min(v) for k, v in times.items()},
                }
            )

        canonical = f"{site_origin}/zon/{STATE_TO_SLUG[state]}/"
        title = f"Waktu Solat {state} Hari Ini - Jadual Semua Zon {now.year}"
        description = (
            f"Waktu solat hari ini bagi {len(rows)} zon JAKIM di {state}: "
            f"Subuh, Zohor, Asar, Maghrib dan Isyak untuk setiap zon."
        )
        crumbs = [
            {"name": "Utama", "item": f"{site_origin}/"},
            {"name": "Zon", "item": f"{site_origin}/zon/"},
            {"name": f"Waktu Solat {state}", "item": canonical},
        ]
        json_ld = [
            {
                "@context": "https://schema.org",
                "@type": "CollectionPage",
                "name": title,
                "description": description,
                "inLanguage": "ms",
                "url": canonical,
                "mainEntity": {
                    "@type": "ItemList",
                    "name": f"Zon waktu solat {state}",
                    "itemListElement": [
                        {
                            "@type": "ListItem",
                            "position": i,
                            "name": row["primary"],
                            "url": f"{site_origin}/zon/{row['slug']}/",
                        }
                        for i, row in enumerate(rows, start=1)
                    ],
                },
            },
            {
                "@context": "https://schema.org",
                "@type": "BreadcrumbList",
                "itemListElement": [
                    {
                        "@type": "ListItem",
                        "position": i,
                        "name": crumb["name"],
                        "item": crumb["item"],
                    }
                    for i, crumb in enumerate(crumbs, start=1)
                ],
            },
        ]
        html = render_state_index(
            state=state,
            rows=rows,
            title=title,
            description=description,
            canonical=canonical,
            json_ld=json_ld,
            date_label=f"{now.day} {MONTH_NAMES[now.month - 1]} {now.year}",
            site_origin=site_origin,
        )
        return self.serve_content_page(html)

    def zone_notes(
        self,
        location: str,
        times: dict,
        zone_code: str | None = None,
        town: dict | None = None,
    ) -> str:
        """Prose under the prayer table, plus links to the zone's town pages.

        Restates the times in words (the table alone gives a crawler very little
        text) and names the alternate spellings people type instead of the
        JAKIM ones: zuhur, ashar, isya, suboh. A town page (``town``) leads with
        the town name; every page of a zone links to its other places, which is
        the crawl path from the zone page to its town pages.
        """
        code = town["zone"] if town else (zone_code or "")
        if town:
            lead = (
                f"<b>Waktu solat {escape(town['name'])} hari ini</b> "
                f"(zon {escape(code)} · {escape(location)}): "
            )
        else:
            lead = f"<b>Waktu solat {escape(location)} hari ini:</b> "

        towns = [t for t in towns_for_zone(code) if not town or t["slug"] != town["slug"]]
        links = ""
        if towns:
            prefix = f"/zon/{ZONE_TO_SLUG.get(code, code)}/"
            items = " · ".join(
                f'<a href="{prefix}{t["slug"]}/">{escape(t["name"])}</a>' for t in towns
            )
            links = (
                "<br>Bandar dan daerah lain dalam zon ini: "
                f"{items}."
            )

        return (
            '<div class="sol-notes">'
            f"{lead}"
            f"Imsak {times['imsak']}, Subuh {times['fajr']}, "
            f"Syuruk {times['syuruk']}, Zohor {times['dhuhr']}, "
            f"Asar {times['asr']}, Maghrib {times['maghrib']}, "
            f"Isyak {times['isyak']}. "
            "Ejaan lain yang turut digunakan: <b>zuhur</b> bagi Zohor, "
            "<b>ashar</b> bagi Asar, <b>isya</b> bagi Isyak dan "
            "<b>suboh</b> bagi Subuh. "
            'Lihat <a href="/panduan/">kaedah pengiraan</a> untuk cara waktu '
            "ini dikira."
            f"{links}"
            "</div>"
        )

    def serve_zone_index(self, site_origin: str):
        """The /zon/ index: every JAKIM zone, grouped by state."""
        groups = []
        for state, zones in ZONES.items():
            items = []
            for zone_name, data in zones.items():
                code = data["zone"]
                location = (
                    zone_name.split(" - ", 1)[1] if " - " in zone_name else zone_name
                )
                items.append(
                    {
                        "primary": zone_primary(code, zone_name),
                        "location": location,
                        "slug": ZONE_TO_SLUG.get(code, code),
                    }
                )
            groups.append(
                {
                    "state": state,
                    "slug": STATE_TO_SLUG.get(state),
                    "zones": items,
                }
            )
        return self.serve_content_page(render_zone_index(groups, site_origin))

    def render_zone_selector(self, message: str = ""):
        """Render page showing all available zones."""
        zones = get_all_zones_flat()
        options = ""
        for z in zones:
            slug = ZONE_TO_SLUG.get(z["zone"], z["zone"])
            options += (
                f'        <option value="{escape(slug)}">'
                f"{escape(z['state'])} - {escape(z['zone_name'])}</option>\n"
            )

        html = f"""<!DOCTYPE html>
<html lang="ms">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Waktu Solat Malaysia - Pilih Zon</title>
  <meta name="description" content="Waktu solat untuk semua zon di Malaysia.">
  <!-- Google tag (gtag.js) -->
  <script async src="https://www.googletagmanager.com/gtag/js?id=G-4EM4VJY5X6"></script>
  <script>
    window.dataLayer = window.dataLayer || [];
    function gtag(){{dataLayer.push(arguments);}}
    gtag('js', new Date());

    gtag('config', 'G-4EM4VJY5X6');
  </script>
  <style>
    :root {{ --ink:#0d1117; --deep:#111820; --gold:#c9a84c; --text:#e8e0d0; --text-dim:rgba(232,224,208,0.55); --border:rgba(180,145,80,0.2); }}
    body {{ font-family: 'Segoe UI', sans-serif; background: var(--ink); color: var(--text); padding: 1rem; }}
    .container {{ max-width: 480px; margin: 0 auto; }}
    h1 {{ color: var(--gold); margin-bottom: 1rem; text-align: center; }}
    select {{ width: 100%; padding: 1rem; border-radius: 8px; background: var(--deep); color: var(--text); border: 1px solid var(--border); font-size: 1rem; }}
    .msg {{ color: #e63946; margin-bottom: 1rem; }}
  </style>
</head>
<body>
  <div class="container">
    <h1>🕌 Waktu Solat Malaysia</h1>
    <p class="msg">{escape(message)}</p>
    <select onchange="if(this.value) window.location.href='/zon/'+this.value">
      <option value="">Pilih Zon...</option>
{options}    </select>
  </div>
</body>
</html>"""
        return Response(html, headers={"Content-Type": "text/html; charset=utf-8"})

    def serve_sw_js(self):
        """Serve the service worker for offline caching.

        The SSR HTML bakes in the day's prayer times, so pages and the JSON API
        are network-first: a cached copy would show stale times and a countdown
        that has already run negative. The cache is kept purely as an offline
        fallback, matching the original PWA's ability to load offline. Static
        assets stay cache-first (they are versioned by CACHE_NAME).
        """
        sw_js = """const CACHE_NAME = 'waktu-solat-v7';
const APP_SHELL = [
  './',
  '/manifest.webmanifest',
  '/icons/icon.svg',
  '/icons/icon-maskable.svg'
];

self.addEventListener('install', event => {
  event.waitUntil(
    caches.open(CACHE_NAME).then(async cache => {
      await Promise.allSettled(APP_SHELL.map(asset => cache.add(asset)));
      await self.skipWaiting();
    })
  );
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys().then(keys =>
      Promise.all(keys.filter(key => key !== CACHE_NAME).map(key => caches.delete(key)))
    ).then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', event => {
  if (event.request.method !== 'GET') return;

  const isNavigation = event.request.mode === 'navigate';
  const isApi = new URL(event.request.url).pathname.startsWith('/api/');

  // Pages and API: try the network first so SSR times are always current.
  if (isNavigation || isApi) {
    event.respondWith(
      fetch(event.request).then(response => {
        if (response && response.status === 200 && response.type !== 'opaque') {
          const copy = response.clone();
          caches.open(CACHE_NAME).then(cache => cache.put(event.request, copy));
        }
        return response;
      }).catch(() =>
        caches.match(event.request).then(cached => {
          if (cached) return cached;
          return isNavigation ? caches.match('./') : Response.error();
        })
      )
    );
    return;
  }

  // Static assets: cache-first, filling the cache on first use.
  event.respondWith(
    caches.match(event.request).then(cached => {
      if (cached) return cached;

      return fetch(event.request).then(response => {
        if (!response || response.status !== 200 || response.type === 'opaque') {
          return response;
        }
        const copy = response.clone();
        caches.open(CACHE_NAME).then(cache => cache.put(event.request, copy));
        return response;
      });
    })
  );
});
"""
        return Response(
            sw_js,
            headers={
                "Content-Type": "application/javascript",
                "Cache-Control": "no-cache",
            },
        )

    def serve_manifest(self):
        """Serve the PWA manifest - identical to the original manifest.webmanifest."""
        manifest = {
            "name": "Waktu Solat Malaysia",
            "short_name": "Waktu Solat",
            "id": "./",
            "description": (
                "Kalkulator waktu solat Malaysia yang boleh dipasang pada telefon "
                "dan digunakan tanpa internet selepas lawatan pertama."
            ),
            "start_url": "./",
            "scope": "./",
            "display": "standalone",
            "background_color": "#0d1117",
            "theme_color": "#111820",
            "lang": "ms",
            "orientation": "portrait-primary",
            "icons": [
                {
                    "src": "icons/icon.svg",
                    "sizes": "any",
                    "type": "image/svg+xml",
                    "purpose": "any",
                },
                {
                    "src": "icons/icon-maskable.svg",
                    "sizes": "any",
                    "type": "image/svg+xml",
                    "purpose": "maskable",
                },
            ],
        }
        return Response(
            json.dumps(manifest, ensure_ascii=False),
            headers={"Content-Type": "application/manifest+json"},
        )

    def serve_kiblat(self, site_origin: str):
        """Serve the Qibla direction finder. Static markup; bearing is client-side."""
        return Response(
            render_kiblat(site_origin),
            headers={
                "Content-Type": "text/html; charset=utf-8",
                "Cache-Control": "public, max-age=3600",
            },
        )

    def serve_content_page(self, html: str):
        """Serve an article/index page. Content changes on deploy, not by time."""
        return Response(
            html,
            headers={
                "Content-Type": "text/html; charset=utf-8",
                "Cache-Control": "public, max-age=300",
            },
        )

    def serve_sitemap(self, site_origin: str):
        """List every indexable URL: root, zone index, states, zones, articles."""
        urls = [(f"{site_origin}/", None), (f"{site_origin}/zon/", None)]
        for state_slug in sorted(STATE_TO_SLUG.values()):
            urls.append((f"{site_origin}/zon/{state_slug}/", None))
        for code in sorted(ZONE_TO_SLUG):
            slug = ZONE_TO_SLUG[code]
            urls.append((f"{site_origin}/zon/{slug}/", None))
        # Zones without a slug are canonically served at their code URL.
        for zone in get_all_zones_flat():
            code = zone["zone"]
            if code not in ZONE_TO_SLUG:
                urls.append((f"{site_origin}/zon/{code}/", None))
        # Town pages, one level under their zone page.
        for code in sorted(TOWNS_BY_ZONE):
            slug = ZONE_TO_SLUG.get(code, code)
            for town in TOWNS_BY_ZONE[code]:
                urls.append((f"{site_origin}/zon/{slug}/{town['slug']}/", None))
        urls.append((f"{site_origin}/artikel/", None))
        for article in all_articles():
            urls.append(
                (f"{site_origin}/artikel/{article['SLUG']}/", str(article["DATE"]))
            )
        urls.append((f"{site_origin}/panduan/", None))
        for page in all_panduan():
            urls.append((f"{site_origin}/panduan/{page['SLUG']}/", None))
        urls.append((f"{site_origin}/kiblat/", None))
        return Response(
            render_sitemap(urls),
            headers={
                "Content-Type": "application/xml; charset=utf-8",
                "Cache-Control": "public, max-age=3600",
            },
        )

    def serve_robots(self, site_origin: str):
        """Allow crawling and point crawlers at the sitemap."""
        return Response(
            f"User-agent: *\nAllow: /\n\nSitemap: {site_origin}/sitemap.xml\n",
            headers={
                "Content-Type": "text/plain; charset=utf-8",
                "Cache-Control": "public, max-age=3600",
            },
        )


def _to_minutes(time_str: str):
    """Convert HH:MM string to minutes, or None if invalid."""
    if time_str == "--:--":
        return None
    parts = time_str.split(":")
    return int(parts[0]) * 60 + int(parts[1])
