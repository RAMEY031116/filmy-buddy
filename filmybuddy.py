# FilmyBuddy / ReelBuds — community log and curated world cinema watchlist
import streamlit as st
import gspread
import pandas as pd
import requests
from datetime import datetime
from pathlib import Path
import re
import hashlib
import html
import math
import random
import unicodedata

# --- Configuration ---
st.set_page_config(page_title="ReelBuds | FilmyBuddy", page_icon="🎬", layout="wide")
FRONTEND_DIR = Path(__file__).resolve().parent / "frontend"
custom_component = None
if (FRONTEND_DIR / "index.html").is_file() and getattr(st, "query_params", {}).get("basic") != "1":
    try:
        import streamlit.components.v1 as components
        custom_component = components.declare_component("reelbuds_app", path=str(FRONTEND_DIR))
    except (ImportError, RuntimeError):
        custom_component = None
if custom_component is None:
    st.title("ReelBuds")
    st.caption("Your next great film starts here.")

# --- TMDb API key ---
tmdb_api_key = st.secrets.get("tmdb_api_key")
omdb_api_key = st.secrets.get("omdb_api_key")  # Optional non-commercial rating provider, never sent to browser.
if not tmdb_api_key and custom_component is None:
    st.warning("TMDb API key not found. TMDb features will not work.")

# --- Google Sheets: retain Sheet1 as the community log, read the curated tab too ---
COMMUNITY_TAB = "Sheet1"
WATCHLIST_TAB = "World Cinema Watchlist"
COMMUNITY_LABEL = "Community log"
WATCHLIST_LABEL = "World Cinema Watchlist"
BASE_COLUMNS = ["user", "movie", "type", "status", "year", "language", "note", "timestamp"]
STREAM_COLUMNS = {
    "uk_stream": "UK streaming / subscription",
    "uk_free": "UK free / ads",
    "uk_rental": "UK rent or buy",
}
DISPLAY_COLUMNS = BASE_COLUMNS + list(STREAM_COLUMNS) + ["availability_source", "genre", "recommended_by", "reaction", "queue_order", "collection"]
GENRES = ["Action", "Adventure & Survival", "Animation", "Arthouse & Experimental",
          "Comedy & Satire", "Crime & Thriller", "Documentary", "Drama", "Fantasy & Folklore",
          "Historical & War", "Horror", "Mystery & Detective", "Romance", "Sci-Fi", "Western"]
STATUSES = ["Plan to Watch", "Watching", "Completed"]
PERSONAL_NAME = "Bipesh"

def title_key(title):
    """Match casing, accents, spacing and punctuation without relying on a displayed title."""
    value = unicodedata.normalize("NFKD", str(title or "").casefold())
    return "".join(ch for ch in value if ch.isalnum())

def known_titles(frame):
    return {title_key(value) for value in frame["movie"] if title_key(value)}

@st.cache_resource
def get_spreadsheet():
    return gspread.service_account_from_dict(st.secrets["gcp_service_account"]) \
                  .open_by_key(st.secrets["sheet_id"])

try:
    spreadsheet = get_spreadsheet()
    sheet = spreadsheet.worksheet(COMMUNITY_TAB)
except Exception as e:
    st.error(f"Error connecting to the community Google Sheet: {e}")
    st.stop()

def normalize_records(records, collection):
    """Normalize blank values and differing headers without changing source cells."""
    normalized = []
    for record in records:
        row = {str(key).strip(): str(value).strip() if value is not None else ""
               for key, value in record.items()}
        if not row.get("movie"):
            continue
        item = {key: row.get(key, "") for key in BASE_COLUMNS}
        year_match = re.search(r"\b\d{4}\b", item["year"])
        item["year"] = year_match.group(0) if year_match else ""
        item["language"] = item["language"].upper()
        if item["status"].casefold() in {"to watch", "plan to watch", "not watched"}:
            item["status"] = "Plan to Watch"
        elif item["status"].casefold() in {"completed", "watching"}:
            item["status"] = item["status"].capitalize()
        for dest, header in STREAM_COLUMNS.items():
            item[dest] = row.get(header, "")
        item["availability_source"] = next(
            (value for key, value in row.items()
             if key.casefold().startswith("availability source")), ""
        )
        item["genre"] = next((value for key, value in row.items() if key.casefold() == "genre"), "")
        item["recommended_by"] = next((value for key, value in row.items() if key.casefold() == "recommended by"), "")
        item["reaction"] = next((value for key, value in row.items() if key.casefold() == "reaction"), "")
        order = next((value for key, value in row.items() if key.casefold() == "queue order"), "")
        try:
            item["queue_order"] = int(order) if order else None
        except (ValueError, TypeError):
            item["queue_order"] = None
        item["collection"] = collection
        normalized.append(item)
    return pd.DataFrame(normalized, columns=DISPLAY_COLUMNS)

def read_data():
    """Return the two collections; a missing watchlist must not break the log."""
    errors = []
    frames = []
    for tab_name, collection in [
        (COMMUNITY_TAB, COMMUNITY_LABEL),
        (WATCHLIST_TAB, WATCHLIST_LABEL),
    ]:
        try:
            records = spreadsheet.worksheet(tab_name).get_all_records()
            frames.append(normalize_records(records, collection))
        except gspread.WorksheetNotFound:
            errors.append(f'Worksheet "{tab_name}" was not found in the connected spreadsheet.')
        except Exception as e:
            errors.append(f'Could not load "{tab_name}": {e}')
    if not frames:
        return pd.DataFrame(columns=DISPLAY_COLUMNS), errors
    combined = pd.concat(frames, ignore_index=True)
    return combined.sort_values("timestamp", ascending=False, kind="stable").reset_index(drop=True), errors

@st.cache_data(ttl=30)
def load_data():
    return read_data()

@st.cache_data(ttl=30)
def archived_title_keys():
    """Keep reversible, lower-priority titles out of discovery without displaying them in the library."""
    try:
        rows = spreadsheet.worksheet("Archived Recommendations").get_all_records()
        return {title_key(row.get("movie")) for row in rows if row.get("movie")}
    except gspread.WorksheetNotFound:
        return set()
    except Exception:
        # Do not break the existing watchlist if the optional archive is unavailable.
        return set()


if custom_component is None and st.button("Refresh movie lists", key="refresh_movie_lists"):
    load_data.clear()
    archived_title_keys.clear()
    st.session_state["rec_refresh"] = st.session_state.get("rec_refresh", 0) + 1

df, load_errors = load_data()
if custom_component is None:
    for error in load_errors:
        st.warning(error)

# --- Helper: TMDb Search with Strict Year & Language ---
@st.cache_data(ttl=86400)
def get_tmdb_data(title, media_type, year=None, language=None):
    if not tmdb_api_key:
        return None
    title = str(title).strip()
    year_str = str(year).strip() if year else None
    # Sheets may use language names, ISO codes, or a comma-separated list.
    raw_lang = str(language or "").split(",")[0].strip().lower()
    language_codes = {
        "korean": "ko", "south korean": "ko", "english": "en", "french": "fr",
        "japanese": "ja", "spanish": "es", "german": "de", "persian": "fa",
        "danish": "da", "cantonese": "cn", "italian": "it", "dutch": "nl",
        "russian": "ru", "swedish": "sv", "hungarian": "hu", "mandarin": "zh",
        "bengali": "bn", "malayalam": "ml", "tamil": "ta", "hindi": "hi",
        "romanian": "ro", "turkish": "tr", "irish": "ga",
        "indian/ tamil": "ta", "portuguese": "pt", "arabic": "ar",
    }
    lang_code = language_codes.get(raw_lang, raw_lang if re.fullmatch(r"[a-z]{2}", raw_lang) else None)
    
    # Endpoint selection
    url = "https://api.themoviedb.org/3/search/movie" if media_type in ["Movie","Documentary"] else "https://api.themoviedb.org/3/search/tv"
    
    params = {"api_key": tmdb_api_key, "query": title}
    if year_str and len(year_str) == 4:
        params["year" if media_type in ["Movie", "Documentary"] else "first_air_date_year"] = year_str
    
    try:
        response = requests.get(url, params=params, timeout=8)
        response.raise_for_status()
        results = response.json().get("results", [])
    except (requests.RequestException, ValueError):
        return None
    
    # Strict matching: year + language + poster
    for r in results:
        r_year = (r.get("release_date") or r.get("first_air_date") or "")[:4]
        r_lang = r.get("original_language","").upper()
        if year_str and r_year != year_str: continue
        if lang_code and r_lang != lang_code.upper(): continue
        if not r.get("poster_path"): continue
        r['normalized_title'] = r.get("title") or r.get("name")
        r['normalized_year'] = r_year
        r['normalized_type'] = r.get("media_type") or ("movie" if media_type in ["Movie", "Documentary"] else "tv")
        return r
    
    # A missing language match should not associate an unrelated release.
    for r in results:
        r_year = (r.get("release_date") or r.get("first_air_date") or "")[:4]
        if r.get("poster_path") and (not year_str or r_year == year_str):
            r["normalized_title"] = r.get("title") or r.get("name")
            r["normalized_year"] = r_year
            r["normalized_type"] = r.get("media_type") or ("movie" if media_type in ["Movie", "Documentary"] else "tv")
            return r
    return None

@st.cache_data(ttl=21600)
def get_tmdb_recommendations(tmdb_id, tmdb_media_type):
    """Fetch more than one recommendation page; fall back to similar titles for breadth."""
    if not tmdb_api_key or not tmdb_id or tmdb_media_type not in ("movie", "tv"):
        return []
    items = []
    for endpoint, pages in (("recommendations", 2), ("similar", 1)):
        for page in range(1, pages + 1):
            url = f"https://api.themoviedb.org/3/{tmdb_media_type}/{tmdb_id}/{endpoint}"
            try:
                response = requests.get(url, params={"api_key": tmdb_api_key, "page": page}, timeout=6)
                response.raise_for_status()
                data = response.json()
            except (requests.RequestException, ValueError):
                break
            for result in data.get("results", []):
                item = dict(result)
                item["media_type"] = item.get("media_type") or tmdb_media_type
                items.append(item)
            if page >= data.get("total_pages", 1):
                break
    return items


def personal_completed(frame):
    """Use the personal tracker first, then Bipesh's own historical community entries."""
    own = frame[frame["collection"] == WATCHLIST_LABEL]
    history = frame[(frame["collection"] == COMMUNITY_LABEL) &
                    (frame["user"].str.casefold() == PERSONAL_NAME.casefold())]
    # The watchlist is authoritative if a historical entry exists in both tabs.
    own_titles = known_titles(own)
    history = history[~history["movie"].map(title_key).isin(own_titles)]
    combined = pd.concat([own, history], ignore_index=True)
    combined = combined[combined["status"] == "Completed"].copy()
    combined["_key"] = combined["movie"].map(title_key)
    return (combined.sort_values("timestamp", ascending=False, kind="stable")
            .drop_duplicates("_key").drop(columns="_key"))


def choose_seeds(watched, nonce, limit=6):
    """Retain the latest completed film and rotate through varied watched languages."""
    records = watched.to_dict("records")
    # A watched title is not necessarily a liked title. Explicit positive taste wins.
    positives = [r for r in records if r.get("reaction") in ("Loved it", "Liked it") or
                 (r.get("reaction") != "Didn't enjoy" and PERSONAL_NAME.casefold() in
                  {n.strip().casefold() for n in r.get("recommended_by", "").split(",")})]
    if positives:
        records = positives
    else:
        records = [r for r in records if r.get("reaction") != "Didn't enjoy"
                   and "preference not rated" not in r.get("note", "").casefold()]
    if len(records) <= limit:
        return records
    first, others = records[0], records[1:]
    offset = (nonce * 3) % len(others)
    rotated = others[offset:] + others[:offset]
    selected = [first]
    langs = {first["language"].split(",")[0]}
    for record in rotated:
        lang = record["language"].split(",")[0]
        if lang not in langs and len(selected) < limit:
            selected.append(record)
            langs.add(lang)
    keys = {title_key(x["movie"]) for x in selected}
    for record in rotated:
        if len(selected) >= limit:
            break
        if title_key(record["movie"]) not in keys:
            selected.append(record)
            keys.add(title_key(record["movie"]))
    return selected


def recommendation_keys(item):
    return {title_key(item.get(field)) for field in
            ("title", "name", "original_title", "original_name") if item.get(field)}


def rank_recommendations(frame, nonce=0, count=8, genre_filter="All", language_filter="All", media_filter="All"):
    """Rank across watched seeds, reject all saved titles, and diversify displayed languages."""
    watched = personal_completed(frame)
    known = known_titles(frame) | archived_title_keys()
    seeds = choose_seeds(watched, nonce)
    candidates = {}
    for seed in seeds:
        matched = get_tmdb_data(seed["movie"], seed["type"], seed["year"], seed["language"])
        if not matched or not matched.get("id"):
            continue
        media_type = matched.get("normalized_type", "movie")
        results = get_tmdb_recommendations(matched["id"], media_type)
        seen_this_seed = set()
        for idx, result in enumerate(results):
            kind = result.get("media_type") or media_type
            tmdb_id = result.get("id")
            name = result.get("title") or result.get("name")
            keys = recommendation_keys(result)
            if (kind not in ("movie", "tv") or not tmdb_id or not name or
                    not keys or keys & known or result.get("adult")):
                continue
            genre = genre_for_tmdb(result)
            code = result.get("original_language") or ""
            language = LANGUAGE_NAMES.get(code, code.upper())
            if genre_filter != "All" and genre != genre_filter:
                continue
            if language_filter != "All" and language != language_filter:
                continue
            if media_filter == "Movies" and kind != "movie":
                continue
            if media_filter == "Series" and kind != "tv":
                continue
            if media_filter == "Documentaries" and genre != "Documentary":
                continue
            key = (kind, tmdb_id)
            if key in seen_this_seed:
                continue
            seen_this_seed.add(key)
            info = candidates.setdefault(key, {"item": dict(result, media_type=kind),
                                               "reasons": [], "affinity": 0.0})
            info["reasons"].append(seed["movie"])
            info["affinity"] += 1.0 / (1 + idx / 15)
    ranked = []
    for info in candidates.values():
        result = info["item"]
        votes = int(result.get("vote_count") or 0)
        rating = float(result.get("vote_average") or 0)
        # Bayesian quality estimate avoids promoting a film with one perfect vote.
        quality = (rating * votes + 6.5 * 50) / (votes + 50)
        score = info["affinity"] * 2.0 + quality / 3.0 + min(math.log1p(votes), 8) / 12.0
        ranked.append((score, info))
    ranked.sort(key=lambda x: (-x[0], str(x[1]["item"].get("id"))))
    # A refresh changes the mix even if the same seeds return identical API results.
    pool = ranked[:max(18, count * 2)]
    if nonce and pool:
        shift = (nonce * 3) % len(pool)
        pool = pool[shift:] + pool[:shift]
    ordered = [info for _, info in pool] + [info for _, info in ranked[len(pool):]]
    selected, deferred, language_counts, displayed = [], [], {}, set()
    for info in ordered:
        result = info["item"]
        lang = result.get("original_language") or "unknown"
        keys = recommendation_keys(result)
        if keys & displayed:
            continue
        if language_counts.get(lang, 0) >= 3:
            deferred.append(info)
            continue
        selected.append(info)
        displayed |= keys
        language_counts[lang] = language_counts.get(lang, 0) + 1
        if len(selected) >= count:
            break
    for info in deferred:
        if len(selected) >= count:
            break
        keys = recommendation_keys(info["item"])
        if not keys & displayed:
            selected.append(info)
            displayed |= keys
    return selected, [record["movie"] for record in seeds]


def genre_for_tmdb(item):
    ids = set(item.get("genre_ids") or [])
    for value, label in [
        (99, "Documentary"), (16, "Animation"), (27, "Horror"),
        (36, "Historical & War"), (10752, "Historical & War"), (10768, "Historical & War"),
        (9648, "Mystery & Detective"), (80, "Crime & Thriller"), (53, "Crime & Thriller"),
        (37, "Western"), (878, "Sci-Fi"), (10765, "Sci-Fi"),
        (14, "Fantasy & Folklore"), (12, "Adventure & Survival"),
        (28, "Action"), (10759, "Action"), (10749, "Romance"), (35, "Comedy & Satire")
    ]:
        if value in ids:
            return label
    return "Drama"


LANGUAGE_NAMES = {
    "en": "English", "hi": "Hindi", "ml": "Malayalam", "ta": "Tamil", "te": "Telugu",
    "kn": "Kannada", "bn": "Bengali", "ko": "Korean", "ja": "Japanese", "es": "Spanish",
    "fr": "French", "de": "German", "pt": "Portuguese", "it": "Italian", "zh": "Mandarin",
    "cn": "Cantonese", "fa": "Persian", "ar": "Arabic", "ru": "Russian", "tr": "Turkish",
    "da": "Danish", "sv": "Swedish", "no": "Norwegian", "pl": "Polish", "th": "Thai",
    "id": "Indonesian", "tl": "Tagalog", "vi": "Vietnamese", "nl": "Dutch", "el": "Greek",
}


def sheet_timestamp():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def stored_status(status):
    return "To Watch" if status == "Plan to Watch" else status


def merge_names(*values):
    names = {}
    for value in values:
        for name in re.split(r"[,;|]", str(value or "")):
            name = name.strip()
            if name:
                names.setdefault(name.casefold(), name)
    return ", ".join(names.values())


def same_title(a, b):
    return (title_key(a.get("movie")) == title_key(b.get("movie"))
            and bool(title_key(a.get("movie")))
            and (not a.get("year") or not b.get("year") or str(a["year"]) == str(b["year"])))


def friend_names(row):
    user = row.get("user", "") if row.get("collection") == COMMUNITY_LABEL else ""
    if user.casefold() == PERSONAL_NAME.casefold():
        user = ""
    return merge_names(row.get("recommended_by"), user)


def record_friend_recommendation(item):
    """Merge a friend's name into a canonical existing row; never change personal status."""
    for tab in (WATCHLIST_TAB, COMMUNITY_TAB):
        ws = spreadsheet.worksheet(tab)
        values = ws.get_all_values()
        headers = [v.strip().casefold() for v in values[0]]
        if "recommended by" not in headers:
            raise RuntimeError("The recommendation column has not been set up yet.")
        matches = []
        for i, cells in enumerate(values[1:], 2):
            row = dict(zip(headers, cells))
            if same_title(row, item):
                matches.append((i, row))
        if len(matches) > 1:
            exact = [(i, row) for i, row in matches if str(item.get("year")) == row.get("year")]
            if len(exact) != 1:
                raise ValueError("Multiple releases match this title. Enter the exact release year.")
            matches = exact
        if matches:
            i, row = matches[0]
            original = row.get("user", "") if tab == COMMUNITY_TAB else ""
            names = merge_names(row.get("recommended by"), original, item["user"])
            ws.batch_update([{"range": gspread.utils.rowcol_to_a1(i, headers.index("recommended by") + 1), "values": [[names]]}], value_input_option="RAW")
            return False
    ws = spreadsheet.worksheet(COMMUNITY_TAB)
    fields = dict(item, **{"recommended by": item["user"]})
    ws.append_row([fields.get(h.strip().casefold(), "") for h in ws.row_values(1)], value_input_option="RAW")
    return True


@st.cache_data(ttl=21600)
def watch_availability(tmdb_id, kind):
    if not tmdb_api_key or kind not in ("movie", "tv") or not tmdb_id:
        return {"error": "Streaming lookup is unavailable."}
    base = f"https://api.themoviedb.org/3/{kind}/{tmdb_id}"
    try:
        response = requests.get(base + "/watch/providers", params={"api_key": tmdb_api_key}, timeout=8)
        response.raise_for_status()
        data = response.json().get("results", {})
    except (requests.RequestException, ValueError):
        return {"error": "Could not load current streaming data. Try again."}
    regions = {}
    for code, details in data.items():
        groups = {}
        for key in ("flatrate", "free", "ads", "rent", "buy"):
            names = list(dict.fromkeys(p.get("provider_name", "") for p in details.get(key, []) if p.get("provider_name")))
            if names:
                groups[key] = names
        if groups:
            regions[code] = dict(groups, link=details.get("link", ""))
    countries = []
    try:
        response = requests.get(base, params={"api_key": tmdb_api_key}, timeout=8)
        response.raise_for_status()
        countries = [c.get("name") for c in response.json().get("production_countries", []) if c.get("name")]
    except (requests.RequestException, ValueError):
        pass
    return {"regions": regions, "countries": countries}


def append_personal(item, aliases=(), allow_community=False):
    """Read both tabs directly before saving; don't append if the title already exists."""
    fresh, errors = read_data()
    if errors:
        raise RuntimeError("Couldn't check both lists for duplicates. Refresh and try again.")
    keys = {title_key(item["movie"])} | {title_key(alias) for alias in aliases if alias}
    if allow_community:
        fresh = fresh[fresh["collection"] == WATCHLIST_LABEL]
    if known_titles(fresh) & keys:
        return False
    ws = spreadsheet.worksheet(WATCHLIST_TAB)
    headers = ws.row_values(1)
    fields = dict(item, status=stored_status(item["status"]))
    if not {"movie", "status", "genre"} <= {header.strip().casefold() for header in headers}:
        raise RuntimeError("The personal watchlist is missing its required columns.")
    row = [fields.get(header.strip().casefold(), "") for header in headers]
    ws.append_row(row, value_input_option="RAW")
    return True


def save_suggestion(info):
    rec = info["item"]
    kind = rec["media_type"]
    genre = genre_for_tmdb(rec)
    movie = rec.get("title") or rec.get("name")
    year = (rec.get("release_date") or rec.get("first_air_date") or "")[:4]
    code = rec.get("original_language", "")
    item = {"user": PERSONAL_NAME, "movie": movie,
            "type": "Show" if kind == "tv" else ("Documentary" if genre == "Documentary" else "Movie"),
            "status": "Plan to Watch", "year": int(year) if year.isdigit() else "",
            "language": LANGUAGE_NAMES.get(code, code.upper()),
            "note": "Recommended from watched history: " + ", ".join(info["reasons"][:3]),
            "timestamp": sheet_timestamp(), "genre": genre, "recommended by": "ReelBuds · TMDB"}
    return append_personal(item, aliases=(rec.get("original_title"), rec.get("original_name")))


REACTIONS = ["", "Loved it", "Liked it", "Didn't enjoy"]


def update_personal_preference(row, action, value):
    """Store taste, endorsements, and queue order separately from watch status."""
    ws = spreadsheet.worksheet(WATCHLIST_TAB)
    values = ws.get_all_values()
    headers = [h.strip().casefold() for h in values[0]]
    matches = [(i, dict(zip(headers, cells))) for i, cells in enumerate(values[1:], 2)
               if same_title(dict(zip(headers, cells)), row)]
    if len(matches) != 1:
        raise ValueError("Could not locate exactly one title. Refresh and try again.")
    i, current = matches[0]
    if action == "reaction":
        if value not in REACTIONS or current.get("status") != "Completed":
            raise ValueError("Choose a reaction for a completed title.")
        col, result = "reaction", value
    elif action == "endorse":
        if current.get("status") != "Completed" or not isinstance(value, bool):
            raise ValueError("Only completed titles can be recommended.")
        names = [n.strip() for n in current.get("recommended by", "").split(",") if n.strip()]
        names = [n for n in names if n.casefold() != PERSONAL_NAME.casefold()]
        if value:
            names.append(PERSONAL_NAME)
        col, result = "recommended by", ", ".join(names)
    elif action == "queue_order":
        if current.get("status") not in ("To Watch", "Plan to Watch") or value not in ("top", "later"):
            raise ValueError("Only unwatched titles can be reordered.")
        col, result = "queue order", ""
        if value == "top":
            orders = []
            for cells in values[1:]:
                item = dict(zip(headers, cells))
                if item.get("status") not in ("To Watch", "Plan to Watch"):
                    continue
                try:
                    orders.append(int(item.get(col, "")))
                except (ValueError, TypeError):
                    pass
            result = min([0] + orders) - 1
    else:
        raise ValueError("Unknown preference.")
    if col not in headers:
        raise RuntimeError("The watchlist preference column is missing.")
    target = gspread.utils.rowcol_to_a1(i, headers.index(col) + 1)
    ws.batch_update([{"range": target, "values": [[result]]}], value_input_option="RAW")


def change_personal_status(movie, year, new_status):
    """Look up the live row by title/year, so Sheets sorts never target the wrong film."""
    if new_status not in STATUSES:
        raise ValueError("Choose a valid watch status.")
    ws = spreadsheet.worksheet(WATCHLIST_TAB)
    rows = ws.get_all_values()
    if not rows:
        raise RuntimeError("The watchlist is empty.")
    columns = {value.strip().casefold(): idx for idx, value in enumerate(rows[0])}
    def cell(row, name):
        idx = columns[name]
        return row[idx].strip() if idx < len(row) else ""
    matches = [(i, row) for i, row in enumerate(rows[1:], 2)
               if title_key(cell(row, "movie")) == title_key(movie)
               and (not year or cell(row, "year") == str(year))]
    if len(matches) != 1:
        raise RuntimeError("The movie could not be uniquely located. Refresh your lists first.")
    number, row = matches[0]
    status_col = gspread.utils.rowcol_to_a1(number, columns["status"] + 1)
    date_col = gspread.utils.rowcol_to_a1(number, columns["timestamp"] + 1)
    if cell(row, "status").casefold() == stored_status(new_status).casefold():
        return
    updates = [{"range": status_col, "values": [[stored_status(new_status)]]},
               {"range": date_col, "values": [[sheet_timestamp()]]}]
    if new_status != "Plan to Watch" and "queue order" in columns:
        updates.append({"range": gspread.utils.rowcol_to_a1(number, columns["queue order"] + 1), "values": [[""]]})
    ws.batch_update(updates, value_input_option="RAW")


def flash_and_refresh(message):
    load_data.clear()
    st.session_state["flash"] = message
    st.rerun()


def merged_library(frame):
    personal = frame[frame["collection"] == WATCHLIST_LABEL]
    other = frame[frame["collection"] != WATCHLIST_LABEL]
    personal_keys = known_titles(personal)
    other = other[~other["movie"].map(title_key).isin(personal_keys)]
    return pd.concat([personal, other], ignore_index=True)


def tmdb_image_url(path, size="w1280"):
    """Use only a verified TMDb image-path shape when rendering HTML backgrounds."""
    if isinstance(path, str) and re.fullmatch(r"/[A-Za-z0-9._-]+\.(?:jpg|jpeg|png|webp)", path, re.I):
        return f"https://image.tmdb.org/t/p/{size}{path}"
    return ""


def recommendation_title(info):
    return info["item"].get("title") or info["item"].get("name") or "Untitled"


def featured_selection(recommendations, limit=4):
    """Feature films with backdrops when available; keep the remaining choices separate."""
    if not recommendations:
        return [], []
    with_backdrop = [x for x in recommendations if tmdb_image_url(x["item"].get("backdrop_path"))]
    without_backdrop = [x for x in recommendations if not tmdb_image_url(x["item"].get("backdrop_path"))]
    ordered = with_backdrop + without_backdrop
    return ordered[:limit], ordered[limit:]


def hero_markup(info, position, total):
    """Escaped cinematic spotlight built from TMDb metadata, without UI actions in HTML."""
    rec = info["item"]
    title = html.escape(recommendation_title(info))
    backdrop = tmdb_image_url(rec.get("backdrop_path"))
    poster = tmdb_image_url(rec.get("poster_path"), "w780")
    art = backdrop or poster
    art_class = " spotlight-poster" if art and not backdrop else ""
    style = f' style="--spotlight-art: url({art})"' if art else ""
    year = (rec.get("release_date") or rec.get("first_air_date") or "")[:4]
    code = rec.get("original_language") or ""
    language = LANGUAGE_NAMES.get(code, code.upper())
    metadata = [year, language, genre_for_tmdb(rec), "Series" if rec.get("media_type") == "tv" else "Film"]
    if rec.get("vote_count"):
        metadata.append(f"TMDB ★ {float(rec.get('vote_average') or 0):.1f}/10")
    meta = "".join(f'<span>{html.escape(value)}</span>' for value in metadata if value)
    overview = str(rec.get("overview") or "")
    if len(overview) > 350:
        overview = overview[:347].rsplit(" ", 1)[0] + "…"
    if not overview:
        overview = "A new discovery based on your completed films."
    reasons = ", ".join(str(x) for x in info.get("reasons", [])[:3])
    reason = f'<p class="spotlight-reason">Because you watched {html.escape(reasons)}</p>' if reasons else ""
    return (f'<section class="spotlight{art_class}"{style} aria-label="Featured recommendation {position} of {total}">'
            '<div class="spotlight-copy"><span class="spotlight-eyebrow">NEW TO YOU</span>'
            f'<h2>{title}</h2><div class="spotlight-meta">{meta}</div>'
            f'<p class="spotlight-overview">{html.escape(overview)}</p>{reason}'
            '</div></section>')


def shift_featured(delta, total):
    if total:
        st.session_state["spotlight_index"] = (st.session_state.get("spotlight_index", 0) + delta) % total


def refresh_discovery():
    load_data.clear()
    archived_title_keys.clear()
    st.session_state["rec_refresh"] = st.session_state.get("rec_refresh", 0) + 1
    st.session_state["spotlight_index"] = 0


def add_from_discovery(info):
    title = recommendation_title(info)
    try:
        if save_suggestion(info):
            flash_and_refresh(f"Added {title} to your To Watch list.")
        else:
            flash_and_refresh(f"{title} is already on a list; no duplicate was added.")
    except Exception as exc:
        st.error(f"Could not add {title}: {exc}")


def set_status_from_card(row, status):
    try:
        change_personal_status(row["movie"], row["year"], status)
        flash_and_refresh(f"Updated {row['movie']} to {status}.")
    except Exception as exc:
        st.error(f"Couldn't update status: {exc}")


def pick_from_queue(frame, turn):
    """Pick an unwatched title from the current filtered personal queue, never the community."""
    queue = frame[(frame["collection"] == WATCHLIST_LABEL) & (frame["status"] == "Plan to Watch")]
    if queue.empty:
        return None
    # Stable pseudo-random order; subsequent clicks move through distinct choices.
    order = sorted(queue.to_dict("records"), key=lambda row: hashlib.sha256(
        f"{row['movie']}|{row['year']}".encode()).hexdigest())
    return order[turn % len(order)]


def ui_records(frame):
    """Public display data plus stable IDs for the component; do not send service secrets."""
    records = []
    used = set()
    source = frame.to_dict("records")
    for row in source:
        row = dict(row, queue_order=int(row["queue_order"]) if pd.notna(row["queue_order"]) else None, recommended_by=merge_names(*(friend_names(other) for other in source if same_title(row, other))))
        base = hashlib.sha256(f"{row['collection']}|{row['movie']}|{row['year']}|{row['user']}".encode()).hexdigest()[:20]
        key = base
        suffix = 1
        while key in used:
            suffix += 1
            key = f"{base}_{suffix}"
        used.add(key)
        records.append(dict(row, id=key))
    return records


def ui_recommendations(items):
    result = []
    for info in items:
        rec = info["item"]
        code = rec.get("original_language") or ""
        result.append({"id": f"{rec['media_type']}_{rec['id']}", "title": recommendation_title(info),
                       "year": (rec.get("release_date") or rec.get("first_air_date") or "")[:4],
                       "language": LANGUAGE_NAMES.get(code, code.upper()), "genre": genre_for_tmdb(rec),
                       "type": "Series" if rec["media_type"] == "tv" else "Movie",
                       "rating": round(float(rec.get("vote_average") or 0), 1) if rec.get("vote_count") else None,
                       "poster": tmdb_image_url(rec.get("poster_path"), "w342"),
                       "backdrop": tmdb_image_url(rec.get("backdrop_path")),
                       "overview": str(rec.get("overview") or ""), "reasons": info["reasons"][:3], "recommended_by": "ReelBuds · TMDB"})
    return result


SHUFFLE_MOODS = {
    "Anything": set(),
    "Dark & intense": {"Crime & Thriller", "Horror", "Mystery & Detective", "Action"},
    "Feel-good": {"Comedy & Satire", "Romance", "Animation"},
    "Mind-bending": {"Sci-Fi", "Mystery & Detective", "Arthouse & Experimental", "Fantasy & Folklore"},
    "Emotional": {"Drama", "Romance"},
    "Adventure": {"Adventure & Survival", "Action", "Fantasy & Folklore", "Historical & War"},
}


def has_friend_recommendation(row):
    return any(name.strip().casefold() not in ("", PERSONAL_NAME.casefold(), "reelbuds · tmdb")
               for name in row.get("recommended_by", "").split(","))


@st.cache_data(ttl=21600)
def external_ratings(tmdb_id, kind):
    """Use TMDB's exact external identifier, then the configured OMDb API.
    No scraped values or fabricated ratings. OMDb is a separate non-commercial provider.
    """
    empty = {"imdb_rating": None, "rt_rating": None, "imdb_id": "", "rt_url": ""}
    if not omdb_api_key or not tmdb_api_key or kind not in ("movie", "tv") or not tmdb_id:
        return empty
    try:
        response = requests.get(f"https://api.themoviedb.org/3/{kind}/{tmdb_id}/external_ids",
                                params={"api_key": tmdb_api_key}, timeout=5)
        response.raise_for_status()
        imdb_id = str(response.json().get("imdb_id") or "")
        if not re.fullmatch(r"tt[0-9]{7,12}", imdb_id):
            return empty
        empty["imdb_id"] = imdb_id
        response = requests.get("https://www.omdbapi.com/",
                                params={"apikey": omdb_api_key, "i": imdb_id, "r": "json"}, timeout=5)
        response.raise_for_status()
        data = response.json()
        if data.get("Response") != "True" or data.get("imdbID") != imdb_id:
            return empty
        value = data.get("imdbRating")
        if value and re.fullmatch(r"\d+(?:\.\d+)?", str(value)) and 0 < float(value) <= 10:
            empty["imdb_rating"] = round(float(value), 1)
        for item in data.get("Ratings") or []:
            if item.get("Source") == "Rotten Tomatoes":
                value = str(item.get("Value") or "")
                if re.fullmatch(r"\d{1,3}%", value) and 0 <= int(value[:-1]) <= 100:
                    empty["rt_rating"] = int(value[:-1])
                break
        url = str(data.get("tomatoURL") or "")
        if re.fullmatch(r"https://www\.rottentomatoes\.com/(?:m|tv)/[a-zA-Z0-9_/-]+", url):
            empty["rt_url"] = url
    except (requests.RequestException, ValueError, TypeError, AttributeError):
        pass
    return empty


@st.cache_data(ttl=86400)
def title_runtime(tmdb_id, kind):
    if not tmdb_api_key or not tmdb_id or kind not in ("movie", "tv"):
        return None
    try:
        response = requests.get(f"https://api.themoviedb.org/3/{kind}/{tmdb_id}",
                                params={"api_key": tmdb_api_key}, timeout=5)
        response.raise_for_status()
        data = response.json()
        if kind == "movie":
            return data.get("runtime") or None
        runtimes = data.get("episode_run_time") or []
        return max(runtimes) if runtimes else None
    except (requests.RequestException, ValueError):
        return None


def shuffle_pick(rows, recommendations, mood, source, minutes, last_ids, nonce):
    if mood not in SHUFFLE_MOODS or source not in ("My watchlist", "Friends", "New discoveries", "Everything") or minutes not in (0, 90, 120):
        raise ValueError("Choose valid shuffle filters.")
    genres = SHUFFLE_MOODS[mood]
    personal = [r for r in rows if r["collection"] == WATCHLIST_LABEL]
    candidates = []
    for row in personal:
        if row["status"] != "Plan to Watch":
            continue
        if source in ("My watchlist", "Everything") or (source == "Friends" and has_friend_recommendation(row)):
            candidates.append((row, None))
    if source in ("Friends", "Everything"):
        for row in rows:
            if row["collection"] == COMMUNITY_LABEL and has_friend_recommendation(row) and not any(same_title(row, p) for p in personal) and not any(same_title(row, r) for r, rec in candidates if r):
                candidates.append((row, None))
    if source in ("New discoveries", "Everything"):
        candidates.extend((None, info["item"]) for info in recommendations)
    options = []
    for row, rec in candidates:
        genre = row["genre"] if row else genre_for_tmdb(rec)
        if genres and genre not in genres:
            continue
        key = row["id"] if row else f"{rec['media_type']}_{rec['id']}"
        options.append((key, row, rec))
    fresh = [item for item in options if item[0] not in last_ids]
    options = fresh or options
    random.Random(nonce).shuffle(options)
    if not options:
        return {"error": "No unwatched titles match these filters. Try another mood or source."}
    # Limit live lookups to preserve responsiveness. Unknown durations never pass a time filter.
    for key, row, rec in options[:6] if minutes else options[:1]:
        runtime = None
        if minutes:
            if row:
                match = get_tmdb_data(row["movie"], row["type"], row["year"], row["language"])
                if not match or title_key(match.get("normalized_title")) != title_key(row["movie"]):
                    continue
                runtime = title_runtime(match["id"], match["normalized_type"])
            else:
                runtime = title_runtime(rec["id"], rec["media_type"])
            if not runtime or runtime > minutes:
                continue
        return {"id": key, "kind": "record" if row else "recommendation", "runtime": runtime,
                "mood": mood, "source": source}
    return {"error": "No verified runtime matched in this sample. Shuffle again or try Any length."}


def process_ui_event(event, rows, recommendations, state):
    """Validate component actions on the server. A repeated component value is never written twice."""
    if not isinstance(event, dict) or not isinstance(event.get("nonce"), str):
        return False
    nonce = event["nonce"]
    if not nonce or len(nonce) > 100 or nonce == state.get("custom_ack") or nonce in state.get("custom_seen_nonces", []):
        return False
    state["custom_seen_nonces"] = (state.get("custom_seen_nonces", []) + [nonce])[-60:]
    state["custom_ack"] = nonce
    state["custom_message"] = ""
    state["custom_error"] = False
    action = event.get("action")
    lookup = {row["id"]: row for row in rows}
    try:
        if action == "refresh":
            load_data.clear()
            archived_title_keys.clear()
            state["rec_refresh"] = state.get("rec_refresh", 0) + 1
            state["custom_message"] = "Recommendations refreshed."
        elif action == "discover_filter":
            genre, language, kind = event.get("genre"), event.get("language"), event.get("kind")
            if genre not in ["All"] + GENRES or language not in ["All"] + list(LANGUAGE_NAMES.values()) or kind not in ["All", "Movies", "Series", "Documentaries"]:
                raise ValueError("Invalid discovery filters.")
            state["custom_filters"] = {"genre": genre, "language": language, "kind": kind}
        elif action == "add":
            rec_lookup = {f"{x['item']['media_type']}_{x['item']['id']}": x for x in recommendations}
            info = rec_lookup.get(event.get("id"))
            if not info:
                raise ValueError("This recommendation changed. Refresh and try again.")
            if save_suggestion(info):
                state["custom_message"] = f"Added {recommendation_title(info)} to To Watch."
            else:
                state["custom_message"] = "Already on your list — no duplicate was added."
            load_data.clear()
        elif action == "add_friend":
            row = lookup.get(event.get("id"))
            if not row or row["collection"] != COMMUNITY_LABEL:
                raise ValueError("Invalid community recommendation.")
            item = dict(row, user=PERSONAL_NAME, status="Plan to Watch", timestamp=sheet_timestamp(),
                        **{"recommended by": row.get("recommended_by", "")})
            added = append_personal(item, allow_community=True)
            state["custom_message"] = f"Added {row['movie']} to your list." if added else "Already on your watchlist."
            load_data.clear()
        elif action == "shuffle":
            result = shuffle_pick(rows, recommendations, event.get("mood"), event.get("source"),
                                  event.get("minutes"), state.get("shuffle_recent", []), nonce)
            state["custom_shuffle"] = result
            if result.get("id"):
                state["shuffle_recent"] = (state.get("shuffle_recent", []) + [result["id"]])[-5:]
        elif action == "availability":
            key = event.get("id")
            row = lookup.get(key)
            rec = next((x["item"] for x in recommendations if f"{x['item']['media_type']}_{x['item']['id']}" == key), None)
            if row:
                rec = get_tmdb_data(row["movie"], row["type"], row["year"], row["language"])
                if rec and title_key(rec.get("normalized_title")) != title_key(row["movie"]) and title_key(rec.get("original_title") or rec.get("original_name")) != title_key(row["movie"]):
                    rec = None
            if not row and not rec:
                raise ValueError("This title is no longer available. Reopen its details.")
            result = watch_availability(rec.get("id"), rec.get("normalized_type") or rec.get("media_type")) if rec else {"error": "No reliable TMDB match. Check the title and release year."}
            state["custom_availability"] = dict(state.get("custom_availability", {}), **{key: result})
        elif action in ("reaction", "endorse", "queue_order"):
            row = lookup.get(event.get("id"))
            if not row or row["collection"] != WATCHLIST_LABEL:
                raise ValueError("Choose a title in your personal watchlist.")
            update_personal_preference(row, action, event.get("value"))
            load_data.clear()
            state["custom_message"] = (f"Updated your taste for {row['movie']}." if action == "reaction" else
                                       f"Recommendation updated for {row['movie']}." if action == "endorse" else
                                       f"Watch order updated for {row['movie']}.")
        elif action == "status":
            row = lookup.get(event.get("id"))
            status = event.get("status")
            if not row or row["collection"] != WATCHLIST_LABEL or status not in STATUSES:
                raise ValueError("Invalid personal watchlist entry or status.")
            change_personal_status(row["movie"], row["year"], status)
            load_data.clear()
            state["custom_message"] = f"{row['movie']} updated to {stored_status(status)}."
        elif action == "enrich":
            ids = event.get("ids")
            if not isinstance(ids, list) or len(ids) > 10 or any(not isinstance(x, str) for x in ids):
                raise ValueError("Invalid artwork request.")
            metadata = dict(state.get("custom_metadata", {}))
            if len(metadata) > 900:
                metadata = {}
            rec_lookup = {f"{x['item']['media_type']}_{x['item']['id']}": x["item"] for x in recommendations}
            for key in ids:
                row = lookup.get(key)
                rec = rec_lookup.get(key)
                previous = metadata.get(key, {})
                if (not row and not rec) or (key in metadata and "rating" in previous and (not omdb_api_key or previous.get("ratings_checked"))):
                    continue
                match = get_tmdb_data(row["movie"], row["type"], row["year"], row["language"]) if row else rec
                details = {"poster": tmdb_image_url(match.get("poster_path"), "w342") if match else "",
                           "overview": str(match.get("overview") or "") if match else "",
                           "rating": round(float(match.get("vote_average") or 0), 1) if match and match.get("vote_count") else None}
                if omdb_api_key:
                    # Do not attach ratings from loosely matched remakes or similarly named titles.
                    exact = bool(match and (not row or (title_key(match.get("normalized_title")) == title_key(row["movie"])
                                 or title_key(match.get("original_title") or match.get("original_name")) == title_key(row["movie"]))))
                    if exact:
                        details.update(external_ratings(match.get("id"), match.get("normalized_type") or match.get("media_type")))
                    details["ratings_checked"] = True
                metadata[key] = dict(previous, **details)
            state["custom_metadata"] = metadata
        elif action == "manual_add":
            fields = event.get("fields")
            if not isinstance(fields, dict):
                raise ValueError("Invalid title form.")
            movie = str(fields.get("movie") or "").strip()[:200]
            person = str(fields.get("user") or PERSONAL_NAME).strip()[:80]
            year = str(fields.get("year") or "").strip()
            status, genre, kind = fields.get("status"), fields.get("genre"), fields.get("type")
            if not movie or not person or (year and not re.fullmatch(r"\d{4}", year)) or status not in STATUSES or genre not in GENRES or kind not in ["Movie", "Show", "Documentary", "Anime", "Other"]:
                raise ValueError("Enter a title, a valid year (or leave it blank), type, genre and status.")
            item = dict(user=person, movie=movie, type=kind, status=status, year=int(year) if year else "",
                        language=str(fields.get("language") or "").strip()[:100],
                        note=str(fields.get("note") or "").strip()[:2000], timestamp=sheet_timestamp(), genre=genre)
            if fields.get("collection") == COMMUNITY_LABEL or person.casefold() != PERSONAL_NAME.casefold():
                added = record_friend_recommendation(item)
                state["custom_message"] = f"Recommended {movie}." if added else f"Added {person}'s recommendation to {movie} — no duplicate."
                load_data.clear()
                return True
            elif fields.get("collection") == WATCHLIST_LABEL:
                if not append_personal(item, allow_community=True):
                    raise ValueError("That title is already on a list; change its status instead.")
            else:
                raise ValueError("Choose a valid collection.")
            load_data.clear()
            state["custom_message"] = f"Added {movie}."
        else:
            raise ValueError("Unknown action.")
    except Exception as exc:
        state["custom_error"] = True
        state["custom_message"] = str(exc)[:250]
    return True


def render_custom_frontend():
    state = st.session_state
    filters = state.get("custom_filters", {"genre": "All", "language": "All", "kind": "All"})
    records = ui_records(df)
    suggestions = []
    problem = ""
    if load_errors:
        problem = "Could not load both lists. Recommendations are paused to prevent duplicates."
    elif not tmdb_api_key:
        problem = "Connect the existing TMDb API key to enable new recommendations."
    elif not choose_seeds(personal_completed(df), 0):
        problem = "Mark a completed title as Loved it or Liked it to get personal recommendations."
    else:
        suggestions, _ = rank_recommendations(df, state.get("rec_refresh", 0), count=10,
                                              genre_filter=filters["genre"], language_filter=filters["language"],
                                              media_filter=filters["kind"])
        if not suggestions:
            problem = "No new titles match these filters. Try another genre or refresh."
    hero, more = featured_selection(suggestions)
    payload = {"records": records, "featured": ui_recommendations(hero), "more": ui_recommendations(more),
               "metadata": state.get("custom_metadata", {}), "availability": state.get("custom_availability", {}), "shuffle": state.get("custom_shuffle", {}), "genres": GENRES,
               "languages": sorted(set(LANGUAGE_NAMES.values())), "filters": filters,
               "problem": problem, "load_errors": load_errors, "api_enabled": bool(tmdb_api_key), "ratings_enabled": bool(omdb_api_key),
               "ack": state.get("custom_ack", ""), "message": state.get("custom_message", ""),
               "error": state.get("custom_error", False), "refresh": state.get("rec_refresh", 0)}
    # The iframe is the entire application, not another stack of Streamlit controls.
    st.markdown("<style>.block-container,[data-testid='stMainBlockContainer']{padding:0!important;max-width:none!important;} [data-testid='stHeader']{display:none;} [data-testid='stAppViewContainer']{background:#10141b;} iframe{display:block;border:0!important;} [data-testid='stVerticalBlock']{gap:0!important;}</style>", unsafe_allow_html=True)
    event = custom_component(payload=payload, key="reelbuds_frontend", default=None)
    if process_ui_event(event, records, suggestions, state):
        st.rerun()


if custom_component is not None:
    render_custom_frontend()
    st.stop()


# --- Dashboard styling: an original cinema-inspired palette ---
st.markdown("""
<style>
.stApp {background: #10141b; color: #f2f4f7;}
[data-testid="stHeader"] {background: #10141b;}
.block-container {max-width: 1400px; padding-top: 2rem; padding-bottom: 3rem;}
h1, h2, h3 {color: #f2f4f7; letter-spacing: -0.025em;}
[data-testid="stMetric"] {background: #1b2330; border: 1px solid #2c3949;
  padding: 18px 20px; border-radius: 12px;}
[data-testid="stMetricLabel"] {color: #adb9c8;}
[data-testid="stMetricValue"] {color: #f3cf83;}
[data-testid="stVerticalBlockBorderWrapper"] {background: #151c26;
  border-radius: 14px; border-color: #293545 !important;}
[data-testid="stImage"] img {border-radius: 9px; box-shadow: 0 8px 24px #05080b66;}
.stButton > button, .stFormSubmitButton > button {border-radius: 9px;
  border: 1px solid #526779; background: #1e2b38; color: #f3f5f7; font-weight: 600;}
.stButton > button[kind="primary"], .stFormSubmitButton > button[kind="primary"] {
  background: #f0c477; color: #18202a; border-color: #f0c477;}
.stButton > button:hover, .stFormSubmitButton > button:hover {border-color: #f0c477; color: #f0c477;}
[data-testid="stCaptionContainer"], [data-testid="stCaptionContainer"] p {color: #b3bfcd;}
[data-baseweb="select"] > div, [data-baseweb="input"] > div, textarea {
  background: #192330 !important; border-color: #3c4c60 !important; color: #edf3f8 !important;}
[data-baseweb="select"] span, input {color: #edf3f8 !important;}
[data-testid="stMarkdownContainer"] a {color: #f3cf83;}
hr {border-color: #2b3747;}
.spotlight {position: relative; display: flex; align-items: flex-end; min-height: 420px;
  padding: clamp(24px, 5vw, 58px); border-radius: 20px; overflow: hidden;
  border: 1px solid #344152; margin: 3px 0 12px;
  background-color: #202c3b; --spotlight-art: none;
  background-image: linear-gradient(90deg, rgba(10,15,22,.98) 0%, rgba(10,15,22,.90) 35%,
    rgba(10,15,22,.42) 65%, rgba(10,15,22,.08) 100%),
    linear-gradient(0deg, rgba(10,15,22,.88), transparent 55%), var(--spotlight-art);
  background-size: cover; background-position: center, center, center 36%;}
.spotlight.spotlight-poster {background-repeat: no-repeat; background-size: cover, cover, auto 100%;
  background-position: center, center, right 8% center;}
.spotlight-copy {max-width: 640px; width: 66%; position: relative; z-index: 1;}
.spotlight-eyebrow {display: inline-block; font-size: .74rem; font-weight: 800;
  letter-spacing: .14em; color: #f0c477; margin-bottom: .65rem;}
.spotlight .spotlight-copy h2 {font-size: clamp(2.15rem, 5vw, 4.2rem); line-height: 1.04;
  color: #fff; margin: 0 0 14px; font-weight: 800; overflow-wrap: anywhere;}
.spotlight-meta {display: flex; flex-wrap: wrap; gap: 8px 10px; color: #e2eaf2; font-size: .9rem;}
.spotlight-meta span {padding: 3px 9px; background: #1a2634bb; border-radius: 20px;
  border: 1px solid #ffffff22;}
.spotlight .spotlight-overview {font-size: 1.05rem; color: #f4f5f6; max-width: 590px;
  margin: 16px 0 10px; line-height: 1.55;}
.spotlight .spotlight-reason {color: #f0c477; font-size: .88rem; font-weight: 600; margin: 0;}
@media (max-width: 700px) {
  .spotlight {min-height: 440px; padding: 22px;
    background-image: linear-gradient(0deg, #0a0f16 5%, #0a0f16ee 37%, #0a0f1633 83%), var(--spotlight-art);
    background-size: cover; background-position: center, center top;}
  .spotlight.spotlight-poster {background-size: cover, auto 74%; background-position: center, center top;}
  .spotlight-copy {width: 100%; max-width: none;}
  .spotlight .spotlight-overview {font-size: .94rem; line-height: 1.45;}
}
</style>
""", unsafe_allow_html=True)

watchlist = df[df["collection"] == WATCHLIST_LABEL].copy()
community = df[df["collection"] == COMMUNITY_LABEL].copy()
if "flash" in st.session_state:
    st.success(st.session_state.pop("flash"))

# --- Discovery takes the lead: cinematic spotlight and more unseen choices ---
heading, refresh_col = st.columns([3, 1])
with heading:
    st.subheader("Discover something new")
    st.caption("Hand-picked from your completed films. Nothing already on your lists.")
with refresh_col:
    st.button("Refresh recommendations", key="refresh_recommendations",
              on_click=refresh_discovery, use_container_width=True)
with st.expander("Fine-tune discovery", expanded=False):
    mood_cols = st.columns(3)
    with mood_cols[0]:
        discover_genre = st.selectbox("Discovery genre", ["All"] + GENRES, key="discover_genre")
    with mood_cols[1]:
        discover_language = st.selectbox("Discovery language", ["All"] + sorted(set(LANGUAGE_NAMES.values())),
                                         key="discover_language")
    with mood_cols[2]:
        discover_type = st.selectbox("Discovery type", ["All", "Movies", "Series", "Documentaries"],
                                     key="discover_type")
if "rec_refresh" not in st.session_state:
    st.session_state["rec_refresh"] = 0
if load_errors:
    st.warning("Recommendations are paused until both lists can be loaded, to prevent duplicate suggestions.")
elif not tmdb_api_key:
    st.info("Connect the existing TMDb API key to enable personalized discovery.")
elif personal_completed(df).empty:
    st.info("Mark a movie as completed to start receiving personalized recommendations.")
else:
    with st.spinner("Finding new films from your watched history…"):
        recommendations, seeds_used = rank_recommendations(
            df, st.session_state["rec_refresh"], count=8, genre_filter=discover_genre,
            language_filter=discover_language, media_filter=discover_type)
    if not recommendations:
        st.info("No new matching suggestions were returned. Try another genre or language, or refresh recommendations.")
    else:
        featured, more = featured_selection(recommendations)
        signature = tuple((x["item"].get("media_type"), x["item"].get("id")) for x in featured)
        if st.session_state.get("spotlight_signature") != signature:
            st.session_state["spotlight_signature"] = signature
            st.session_state["spotlight_index"] = 0
        index = st.session_state.get("spotlight_index", 0) % len(featured)
        hero = featured[index]
        hero_key = f"{hero['item']['media_type']}_{hero['item']['id']}"
        st.markdown(hero_markup(hero, index + 1, len(featured)), unsafe_allow_html=True)
        previous, counter, next_col, add_col = st.columns([1, 1.2, 1, 2.6])
        with previous:
            st.button("← Previous", key="spotlight_prev", disabled=len(featured) <= 1,
                      on_click=shift_featured, args=(-1, len(featured)), use_container_width=True)
        with counter:
            dots = " ".join("●" if i == index else "○" for i in range(len(featured)))
            st.markdown(f"**{index + 1} / {len(featured)}** &nbsp; {dots}")
        with next_col:
            st.button("Next →", key="spotlight_next", disabled=len(featured) <= 1,
                      on_click=shift_featured, args=(1, len(featured)), use_container_width=True)
        with add_col:
            if st.button("＋ Add to To Watch", key=f"spotlight_add_{hero_key}", type="primary",
                         use_container_width=True):
                add_from_discovery(hero)

        if more:
            st.subheader("More to discover")
            rec_cols = st.columns(min(4, len(more)))
            for index, info in enumerate(more):
                rec = info["item"]
                title = recommendation_title(info)
                year = (rec.get("release_date") or rec.get("first_air_date") or "")[:4]
                language_code = rec.get("original_language") or ""
                language = LANGUAGE_NAMES.get(language_code, language_code.upper())
                key = f"{rec['media_type']}_{rec['id']}"
                with rec_cols[index % len(rec_cols)]:
                    with st.container(border=True):
                        poster = tmdb_image_url(rec.get("poster_path"), "w342")
                        if poster:
                            st.image(poster, width=180)
                        st.markdown(f"**{title}**")
                        st.caption(" · ".join(x for x in [year, language, genre_for_tmdb(rec)] if x))
                        if rec.get("vote_count"):
                            st.caption(f"TMDB ★ {float(rec.get('vote_average') or 0):.1f}/10")
                        st.caption("Because you watched " + ", ".join(info["reasons"][:2]))
                        overview = rec.get("overview") or ""
                        if overview:
                            st.write(overview[:130] + ("…" if len(overview) > 130 else ""))
                        if st.button("＋ Add to To Watch", key=f"recommend_{key}", use_container_width=True):
                            add_from_discovery(info)

# --- Personal library summary and controls ---
st.subheader("My film library")
totals = st.columns(4)
totals[0].metric("My collection", len(watchlist))
totals[1].metric("To watch", int((watchlist["status"] == "Plan to Watch").sum()))
totals[2].metric("Watching", int((watchlist["status"] == "Watching").sum()))
totals[3].metric("Completed", int((watchlist["status"] == "Completed").sum()))
if len(watchlist):
    complete = int((watchlist["status"] == "Completed").sum())
    st.progress(complete / len(watchlist), text=f"{complete} of {len(watchlist)} titles completed")

# --- Manual additions are still available, without changing the original community log ---
with st.expander("Add a title manually", expanded=False):
    with st.form("add_movie"):
        col1, col2, col3 = st.columns(3)
        with col1:
            destination = st.selectbox("Add to", [WATCHLIST_LABEL, COMMUNITY_LABEL])
            user = st.text_input("Your name", value=PERSONAL_NAME, key="form_user")
            movie = st.text_input("Title", key="form_movie")
        with col2:
            type_ = st.selectbox("Media type", ["Movie", "Show", "Documentary", "Anime", "Other"], key="form_type")
            status = st.selectbox("Watch status", STATUSES, key="form_status")
            genre = st.selectbox("Primary genre", GENRES, index=GENRES.index("Drama"), key="form_genre")
        with col3:
            year = st.text_input("Release year", key="form_year")
            language = st.text_input("Language", key="form_lang")
        note = st.text_area("Notes", key="form_note")
        submitted = st.form_submit_button("Add to list", type="primary")
        if submitted:
            clean_year = year.strip()
            if not (user.strip() and movie.strip()):
                st.warning("Please fill your name and title.")
            elif clean_year and not re.fullmatch(r"\d{4}", clean_year):
                st.warning("Enter a four-digit year or leave it blank.")
            else:
                item = dict(user=user.strip(), movie=movie.strip(), type=type_, status=status,
                            year=int(clean_year) if clean_year else "", language=language.strip(),
                            note=note.strip(), timestamp=sheet_timestamp(), genre=genre)
                try:
                    if destination == WATCHLIST_LABEL:
                        if append_personal(item):
                            flash_and_refresh(f"Added {movie.strip()} to your watchlist.")
                        else:
                            st.info("That title is already in one of your lists. Change its status instead.")
                    else:
                        record_friend_recommendation(item)
                        flash_and_refresh(f"Added {movie.strip()} to the community log.")
                except Exception as exc:
                    st.error(f"Couldn't add that title: {exc}")

collections = [WATCHLIST_LABEL, COMMUNITY_LABEL, "All"] if not watchlist.empty else [COMMUNITY_LABEL, WATCHLIST_LABEL, "All"]
collection_filter = st.selectbox("Collection", collections, key="collection_filter")
selected = merged_library(df) if collection_filter == "All" else df[df["collection"] == collection_filter]

# The default view opens the queue, with completed and watching titles one click away.
status_options = STATUSES + ["All"] + sorted(s for s in selected["status"].unique() if s and s not in STATUSES)
status_counts = selected["status"].value_counts().to_dict()
def status_tab_label(value):
    if value == "All":
        return f"All ({len(selected)})"
    return f"{'To Watch' if value == 'Plan to Watch' else value} ({status_counts.get(value, 0)})"
status_filter = st.radio("Watch status", status_options,
                         index=0 if collection_filter == WATCHLIST_LABEL else status_options.index("All"),
                         format_func=status_tab_label, horizontal=True,
                         key=f"library_status_{collection_filter}")

search = st.text_input("Search titles or people", placeholder="Search your collection…")
filters = st.columns(3)
with filters[0]:
    type_filter = st.selectbox("Type", ["All"] + sorted(t for t in selected["type"].unique() if t))
with filters[1]:
    genre_filter = st.selectbox("Genre", ["All"] + sorted(g for g in selected["genre"].unique() if g))
with filters[2]:
    language_filter = st.selectbox("Language", ["All"] + sorted({lang.strip() for cell in selected["language"]
                                                                 for lang in cell.split(",") if lang.strip()}))

df_display = selected.copy()
if type_filter != "All":
    df_display = df_display[df_display["type"] == type_filter]
if status_filter != "All":
    df_display = df_display[df_display["status"] == status_filter]
if genre_filter != "All":
    df_display = df_display[df_display["genre"] == genre_filter]
if language_filter != "All":
    df_display = df_display[df_display["language"].map(lambda x: language_filter in [s.strip() for s in x.split(",")])]
if search:
    df_display = df_display[df_display["movie"].str.contains(search, case=False, na=False, regex=False) |
                            df_display["user"].str.contains(search, case=False, na=False, regex=False)]
sort_label = st.selectbox("Sort by", ["Recently updated", "Title A–Z", "Newest release", "Oldest release"])
if sort_label == "Title A–Z":
    df_display = df_display.sort_values("movie", key=lambda c: c.str.casefold(), kind="stable")
elif sort_label in ("Newest release", "Oldest release"):
    df_display = df_display.sort_values("year", ascending=sort_label == "Oldest release", kind="stable")

# This is explicitly a choice from the saved queue, not a new discovery.
if status_filter == "Plan to Watch" and collection_filter != COMMUNITY_LABEL and not df_display.empty:
    if st.button("🎲 Pick a film for tonight", key="tonight_pick", type="primary"):
        st.session_state["tonight_turn"] = st.session_state.get("tonight_turn", -1) + 1
    if "tonight_turn" in st.session_state:
        tonight = pick_from_queue(df_display, st.session_state["tonight_turn"])
        if tonight:
            with st.container(border=True):
                st.caption("TONIGHT'S PICK · FROM YOUR TO WATCH LIST")
                pic, details = st.columns([1, 3])
                movie_details = get_tmdb_data(tonight["movie"], tonight["type"], tonight["year"], tonight["language"])
                with pic:
                    poster = tmdb_image_url(movie_details.get("poster_path"), "w342") if movie_details else ""
                    if poster:
                        st.image(poster, width=150)
                with details:
                    st.subheader(tonight["movie"])
                    st.caption(" · ".join(x for x in [tonight["year"], tonight["language"], tonight["genre"]] if x))
                    if tonight["note"]:
                        st.write(tonight["note"])
                    if tonight["availability_source"].startswith("https://"):
                        st.link_button("Check UK availability", tonight["availability_source"])
                    if st.button("Start watching this", key="tonight_start"):
                        set_status_from_card(tonight, "Watching")

if df_display.empty:
    st.info("No media items match these filters.")
else:
    page_size = 12
    num_pages = (len(df_display) + page_size - 1) // page_size
    page = st.selectbox("Page", list(range(1, num_pages + 1)),
                        format_func=lambda p: f"{p} of {num_pages}") if num_pages > 1 else 1
    first = (page - 1) * page_size
    page_rows = df_display.iloc[first:first + page_size]
    st.caption(f"Showing {first + 1}–{first + len(page_rows)} of {len(df_display)} titles")
    cols = st.columns(4)
    for i, (row_index, row) in enumerate(page_rows.iterrows()):
        tmdb_data = get_tmdb_data(row["movie"], row["type"], row["year"], row["language"])
        poster_url = f"https://image.tmdb.org/t/p/w342{tmdb_data['poster_path']}" if tmdb_data and tmdb_data.get("poster_path") else None
        key = hashlib.sha256(f"{row['collection']}|{row['movie']}|{row['year']}|{row_index}".encode()).hexdigest()[:16]
        with cols[i % 4]:
            with st.container(border=True):
                if poster_url:
                    st.image(poster_url, width=160)
                st.markdown(f"**{row['movie']}**")
                st.caption(" · ".join(x for x in [row["year"], row["language"], row["genre"]] if x))
                if tmdb_data and tmdb_data.get("vote_count"):
                    st.caption(f"TMDB ★ {float(tmdb_data.get('vote_average') or 0):.1f}/10")
                st.markdown(f"**{row['status'] or 'Not set'}** · {row['type']}")
                if row["note"]:
                    st.write(row["note"])
                if row["collection"] == WATCHLIST_LABEL:
                    if row["status"] != "Completed":
                        if st.button("✓ Mark completed", key=f"complete_{key}", use_container_width=True):
                            set_status_from_card(row, "Completed")
                    if row["status"] == "Plan to Watch":
                        if st.button("Start watching", key=f"watching_{key}", use_container_width=True):
                            set_status_from_card(row, "Watching")
                    if row["uk_stream"]:
                        st.caption(f"UK subscription: {row['uk_stream']}")
                    if row["uk_free"]:
                        st.caption(f"UK free: {row['uk_free']}")
                    if row["uk_rental"]:
                        st.caption(f"UK rent/buy: {row['uk_rental']}")
                    if row["availability_source"].startswith("https://"):
                        st.link_button("Check UK availability", row["availability_source"])
                    with st.expander("Change watch status"):
                        current = row["status"] if row["status"] in STATUSES else STATUSES[0]
                        new_status = st.selectbox("Status", STATUSES, index=STATUSES.index(current),
                                                  key=f"status_{key}")
                        if st.button("Save status", key=f"status_save_{key}", disabled=new_status == current):
                            try:
                                change_personal_status(row["movie"], row["year"], new_status)
                                flash_and_refresh(f"Updated {row['movie']} to {new_status}.")
                            except Exception as exc:
                                st.error(f"Couldn't update status: {exc}")
                elif row["user"]:
                    st.caption(f"Added by {row['user']}")

st.caption("ReelBuds · Discover, track and enjoy world cinema. UK availability links are snapshots, not live listings.")
