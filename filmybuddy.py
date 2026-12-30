# FilmyBuddy / ReelBuds — community log and curated world cinema watchlist
import streamlit as st
import gspread
import pandas as pd
import requests
from datetime import datetime
import re

# --- Configuration ---
st.set_page_config(page_title="ReelBuds 🎬", layout="wide")
st.title("ReelBuds 🎬")
st.markdown("Recommend your recent watched")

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
DISPLAY_COLUMNS = BASE_COLUMNS + list(STREAM_COLUMNS) + ["availability_source", "collection"]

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
        if item["status"].casefold() == "to watch":
            item["status"] = "Plan to Watch"
        for dest, header in STREAM_COLUMNS.items():
            item[dest] = row.get(header, "")
        item["availability_source"] = next(
            (value for key, value in row.items()
             if key.casefold().startswith("availability source")), ""
        )
        item["collection"] = collection
        normalized.append(item)
    return pd.DataFrame(normalized, columns=DISPLAY_COLUMNS)

@st.cache_data(ttl=60)
def load_data():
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

if st.button("Refresh movie lists", key="refresh_movie_lists"):
    load_data.clear()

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

def get_tmdb_recommendations(tmdb_id, tmdb_media_type, count=6):
    if not tmdb_api_key or not tmdb_id or tmdb_media_type not in ['movie', 'tv']:
        return []
    url = f"https://api.themoviedb.org/3/{tmdb_media_type}/{tmdb_id}/recommendations"
    try:
        response = requests.get(url, params={"api_key": tmdb_api_key}, timeout=8)
        response.raise_for_status()
        return response.json().get("results", [])[:count]
    except (requests.RequestException, ValueError):
        return []

# --- Add new media form ---
st.subheader("Add a new media item ➕")
with st.form("add_movie"):
    col1, col2, col3 = st.columns(3)
    with col1:
        user = st.text_input("Your Name", key="form_user")
        movie = st.text_input("Title", key="form_movie")
    with col2:
        type_ = st.selectbox("Type", ["Movie","Show","Documentary","Anime","Other"], key="form_type")
        status = st.selectbox("Status", ["Completed","Watching","Plan to Watch","Dropped"], key="form_status")
    with col3:
        year = st.text_input("Year (4 digits)", key="form_year")
        language = st.text_input("Language (e.g., KO, EN)", key="form_lang")
    note = st.text_area("Notes / Thoughts", key="form_note")
    submitted = st.form_submit_button("Add to List")

    if submitted:
        clean_year = re.sub(r'\D','', year.strip())
        if not (user and movie):
            st.warning("Please fill your name and title.")
        elif year.strip() and len(clean_year) != 4:
            st.error("Enter a valid 4-digit year or leave blank.")
        else:
            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            try:
                row_data = [user.strip(), movie.strip(), type_, status, clean_year, language.strip().upper(), note.strip(), timestamp]
                sheet.append_row(row_data)
                st.success(f"Added **{movie.strip()}** by {user.strip()}! Refreshing...")
                load_data.clear()
                st.session_state["collection_filter"] = COMMUNITY_LABEL
                st.rerun()
            except Exception as e:
                st.error(f"Error adding movie: {e}")

# --- Display media items ---
st.subheader("Your Media Items 📝")
watchlist = df[df["collection"] == WATCHLIST_LABEL]
community = df[df["collection"] == COMMUNITY_LABEL]
st.caption(
    f"{len(community)} community entries · {len(watchlist)} world cinema films · "
    f"{int((watchlist['status'] == 'Plan to Watch').sum())} world cinema films to watch"
)
collections = [WATCHLIST_LABEL, COMMUNITY_LABEL, "All"] if not watchlist.empty else [COMMUNITY_LABEL, WATCHLIST_LABEL, "All"]
collection_filter = st.selectbox("Collection", collections, key="collection_filter")
selected = df if collection_filter == "All" else df[df["collection"] == collection_filter]

col_search, col_filter = st.columns([3, 1])
with col_search:
    search = st.text_input("Search by Title or User:")
with col_filter:
    type_filter = st.selectbox("Filter by Type:", ["All"] + sorted(t for t in selected["type"].unique() if t))
    status_filter = st.selectbox("Filter by Status:", ["All"] + sorted(s for s in selected["status"].unique() if s))

df_display = selected.copy()
if type_filter != "All":
    df_display = df_display[df_display["type"] == type_filter]
if status_filter != "All":
    df_display = df_display[df_display["status"] == status_filter]
if search:
    df_display = df_display[
        df_display["movie"].str.contains(search, case=False, na=False, regex=False) |
        df_display["user"].str.contains(search, case=False, na=False, regex=False)
    ]

if df_display.empty:
    st.info("No media items found.")
else:
    # Limit poster lookups and make large lists quick to browse.
    page_size = 12
    num_pages = (len(df_display) + page_size - 1) // page_size
    page = st.selectbox("Page", list(range(1, num_pages + 1)), format_func=lambda p: f"{p} of {num_pages}") if num_pages > 1 else 1
    first = (page - 1) * page_size
    page_rows = df_display.iloc[first:first + page_size]
    st.caption(f"Showing {first + 1}–{first + len(page_rows)} of {len(df_display)} films")
    if collection_filter != COMMUNITY_LABEL:
        st.caption("UK streaming listings are a dated snapshot; use the availability link to check current services.")
    cols = st.columns(3)
    for i, (_, row) in enumerate(page_rows.iterrows()):
        tmdb_data = get_tmdb_data(row["movie"], row["type"], row.get("year"), row.get("language"))
        poster_url = f"https://image.tmdb.org/t/p/w200{tmdb_data['poster_path']}" if tmdb_data and tmdb_data.get("poster_path") else None
        rating_value = tmdb_data.get("vote_average") if tmdb_data else None
        rating_text = f"⭐ **{rating_value:.1f}/10**" if rating_value else "N/A"
        with cols[i % 3]:
            if poster_url:
                st.image(poster_url, width=150)
            st.markdown(f"**{row['movie']} ({row['year'] or 'N/A'})**")
            st.markdown(f"**Rating:** {rating_text}")
            st.markdown(f"**Type:** {row['type']} | **Status:** `{row['status'] or 'N/A'}`")
            if row["language"]:
                st.caption(row["language"])
            if row["user"]:
                st.markdown(f"**Added by:** {row['user']}")
            if row["note"]:
                st.markdown(f"*Notes:* {row['note']}")
            if row["collection"] == WATCHLIST_LABEL:
                if row["uk_stream"]:
                    st.markdown(f"**UK subscription:** {row['uk_stream']}")
                if row["uk_free"]:
                    st.markdown(f"**UK free:** {row['uk_free']}")
                if row["uk_rental"]:
                    st.markdown(f"**UK rent/buy:** {row['uk_rental']}")
                if row["availability_source"].startswith("https://"):
                    st.link_button("Check UK availability", row["availability_source"])
            st.markdown("---")

# --- TMDb Recommendations for last added ---
if tmdb_api_key and not community.empty:
    st.subheader("TMDb Recommendations 💡")
    last_movie = community.iloc[0]
    tmdb_data = get_tmdb_data(last_movie["movie"], last_movie["type"], last_movie.get("year"), last_movie.get("language"))
    if tmdb_data and tmdb_data.get("id"):
        recs = get_tmdb_recommendations(tmdb_data["id"], tmdb_data.get("normalized_type", "movie"), count=6)
        if recs:
            rec_cols = st.columns(3)
            for j, rec in enumerate(recs):
                rec_title = rec.get('title') or rec.get('name')
                rec_year = (rec.get('release_date') or rec.get('first_air_date') or "")[:4]
                rec_type = "Movie" if rec.get('media_type')=='movie' else "Show"
                poster = f"https://image.tmdb.org/t/p/w200{rec['poster_path']}" if rec.get("poster_path") else None
                with rec_cols[j % 3]:
                    if poster:
                        st.image(poster, width=150)
                    st.markdown(f"**{rec_title} ({rec_year})**")
                    st.markdown(f"<small>Type: {rec_type}</small>", unsafe_allow_html=True)
        else:
            st.info(f"No TMDb recommendations found for **{last_movie['movie']}**.")
    else:
        st.info(f"Could not find **{last_movie['movie']}** on TMDb. Recommendations unavailable.")


# Footer
st.write ("created by bipzilla")

