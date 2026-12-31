# FilmyBuddy / ReelBuds — community log and curated world cinema watchlist
import streamlit as st
import gspread
import pandas as pd
import requests
from datetime import datetime
import re
import hashlib
import math
import unicodedata

# --- Configuration ---
st.set_page_config(page_title="ReelBuds | FilmyBuddy", page_icon="🎬", layout="wide")
st.title("ReelBuds")
st.markdown("Discover films from your watched history and manage your personal watchlist.")

# --- TMDb API key ---
tmdb_api_key = st.secrets.get("tmdb_api_key")
if not tmdb_api_key:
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
DISPLAY_COLUMNS = BASE_COLUMNS + list(STREAM_COLUMNS) + ["availability_source", "genre", "collection"]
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

if st.button("Refresh movie lists", key="refresh_movie_lists"):
    load_data.clear()
    st.session_state["rec_refresh"] = st.session_state.get("rec_refresh", 0) + 1

df, load_errors = load_data()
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


def rank_recommendations(frame, nonce=0, count=8):
    """Rank across watched seeds, reject all saved titles, and diversify displayed languages."""
    watched = personal_completed(frame)
    known = known_titles(frame)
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


def append_personal(item, aliases=()):
    """Read both tabs directly before saving; don't append if the title already exists."""
    fresh, errors = read_data()
    if errors:
        raise RuntimeError("Couldn't check both lists for duplicates. Refresh and try again.")
    keys = {title_key(item["movie"])} | {title_key(alias) for alias in aliases if alias}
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
            "timestamp": sheet_timestamp(), "genre": genre}
    return append_personal(item, aliases=(rec.get("original_title"), rec.get("original_name")))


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
    ws.batch_update([{"range": status_col, "values": [[stored_status(new_status)]]},
                     {"range": date_col, "values": [[sheet_timestamp()]]}],
                    value_input_option="RAW")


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
</style>
""", unsafe_allow_html=True)

watchlist = df[df["collection"] == WATCHLIST_LABEL].copy()
community = df[df["collection"] == COMMUNITY_LABEL].copy()
if "flash" in st.session_state:
    st.success(st.session_state.pop("flash"))

totals = st.columns(4)
totals[0].metric("My collection", len(watchlist))
totals[1].metric("Completed", int((watchlist["status"] == "Completed").sum()))
totals[2].metric("Watching", int((watchlist["status"] == "Watching").sum()))
totals[3].metric("To watch", int((watchlist["status"] == "Plan to Watch").sum()))
if len(watchlist):
    complete = int((watchlist["status"] == "Completed").sum())
    st.progress(complete / len(watchlist), text=f"{complete} of {len(watchlist)} titles completed")

# --- Discovery: one-click additions are stored in the existing personal Google Sheet ---
st.subheader("Discover something new")
st.caption("Based on films you've completed. Titles already in either of your lists are excluded.")
refresh = st.button("Refresh recommendations", key="refresh_recommendations", type="primary")
if "rec_refresh" not in st.session_state:
    st.session_state["rec_refresh"] = 0
if refresh:
    st.session_state["rec_refresh"] += 1
if load_errors:
    st.warning("Recommendations are paused until both lists can be loaded, to prevent duplicate suggestions.")
elif not tmdb_api_key:
    st.info("Connect the existing TMDb API key to enable personalized discovery.")
elif personal_completed(df).empty:
    st.info("Mark a movie as completed to start receiving personalized recommendations.")
else:
    with st.spinner("Finding new films from your watched history…"):
        recommendations, seeds_used = rank_recommendations(df, st.session_state["rec_refresh"])
    if seeds_used:
        st.caption("Inspired by: " + " · ".join(seeds_used))
    if not recommendations:
        st.info("No new matching suggestions were returned. Refresh recommendations or try again later.")
    else:
        rec_cols = st.columns(4)
        for index, info in enumerate(recommendations):
            rec = info["item"]
            title = rec.get("title") or rec.get("name")
            year = (rec.get("release_date") or rec.get("first_air_date") or "")[:4]
            language = LANGUAGE_NAMES.get(rec.get("original_language", ""), rec.get("original_language", "").upper())
            key = f"{rec['media_type']}_{rec['id']}"
            with rec_cols[index % 4]:
                with st.container(border=True):
                    if rec.get("poster_path"):
                        st.image(f"https://image.tmdb.org/t/p/w342{rec['poster_path']}", width=160)
                    st.markdown(f"**{title}**")
                    st.caption(" · ".join(x for x in [year, language, genre_for_tmdb(rec)] if x))
                    if rec.get("vote_count"):
                        st.caption(f"★ {float(rec.get('vote_average') or 0):.1f}/10 · TMDb")
                    st.caption("Because you watched " + ", ".join(info["reasons"][:2]))
                    overview = rec.get("overview") or ""
                    if overview:
                        st.write(overview[:170] + ("…" if len(overview) > 170 else ""))
                    if st.button("＋ Add to my list", key=f"recommend_{key}", use_container_width=True):
                        try:
                            if save_suggestion(info):
                                flash_and_refresh(f"Added {title} to your watchlist.")
                            else:
                                flash_and_refresh(f"{title} is already on a list; no duplicate was added.")
                        except Exception as exc:
                            st.error(f"Could not add {title}: {exc}")

# --- Personal library in one filterable page; community retained as a separate view ---
st.subheader("My film library")
collections = [WATCHLIST_LABEL, COMMUNITY_LABEL, "All"] if not watchlist.empty else [COMMUNITY_LABEL, WATCHLIST_LABEL, "All"]
collection_filter = st.selectbox("Collection", collections, key="collection_filter")
selected = merged_library(df) if collection_filter == "All" else df[df["collection"] == collection_filter]

search = st.text_input("Search titles or people", placeholder="Search your collection…")
filters = st.columns(4)
with filters[0]:
    type_filter = st.selectbox("Type", ["All"] + sorted(t for t in selected["type"].unique() if t))
with filters[1]:
    status_filter = st.selectbox("Watch status", ["All"] + [s for s in STATUSES if s in set(selected["status"])] +
                                 sorted(s for s in selected["status"].unique() if s and s not in STATUSES))
with filters[2]:
    genre_filter = st.selectbox("Genre", ["All"] + sorted(g for g in selected["genre"].unique() if g))
with filters[3]:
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
                    st.caption(f"★ {float(tmdb_data.get('vote_average') or 0):.1f}/10 · TMDb")
                st.markdown(f"**{row['status'] or 'Not set'}** · {row['type']}")
                if row["note"]:
                    st.write(row["note"])
                if row["collection"] == WATCHLIST_LABEL:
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
                        sheet.append_row([item[key] for key in BASE_COLUMNS], value_input_option="RAW")
                        flash_and_refresh(f"Added {movie.strip()} to the community log.")
                except Exception as exc:
                    st.error(f"Couldn't add that title: {exc}")

st.caption("ReelBuds · Discover, track and enjoy world cinema. UK availability links are snapshots, not live listings.")
